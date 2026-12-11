"""Device dial-in over a real loopback WebSocket and MCP sessions."""
import asyncio
import hashlib
import json
import logging
import signal
import socket
import stat
import sys
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager, nullcontext, suppress

import anyio
import pytest
from mcp.types.jsonrpc import METHOD_NOT_FOUND, ErrorData, JSONRPCError, JSONRPCRequest, JSONRPCResponse
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

from boring_mcp_ferry import dial_in as dial_in_module, ferry, line as line_module, server
from boring_mcp_ferry.config import ConfigError, DialIn, dial_in_listener, read
from boring_mcp_ferry.dial_in import DialInEndpoint
from boring_mcp_ferry.line import MAX_FRAME, decode_frame, encode_frame, encode_message
from boring_mcp_ferry.server import main, prepare, validate
from boring_service_kit.outcomes import Failed, Refused
from test_ferry import free_port, own_signin
from mcp.client._memory import InMemoryTransport
from mcp.shared.message import SessionMessage
from mcp.types.jsonrpc import jsonrpc_message_adapter
from test_line import Device, backend_server

TOKEN = "fixture-only-not-a-credential"
DIGEST = hashlib.sha256(TOKEN.encode()).hexdigest()
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def configuration(tmp_path, *, port=18529, timeout=2, keep_warm=False):
    credential = tmp_path / "devices" / "anna.sha256"
    credential.parent.mkdir()
    credential.write_text(DIGEST + "\n")
    upstream = {"device": "anna"}
    if keep_warm:
        upstream["keep_warm"] = True
    if timeout is not None:
        upstream["timeout_seconds"] = timeout
    return tmp_path / "config.json", {
        "backends": {"fixture": {"service": own_signin(tmp_path, "door", free_port()),
                                  "upstream": upstream}},
        "dial_in": {"bind": "127.0.0.1", "port": port,
                    "devices": {"anna": {"credential_file": "devices/anna.sha256"}}},
    }


def test_device_upstream_config(tmp_path):
    path, data = configuration(tmp_path)
    path.write_text(json.dumps(data))
    validate(path)
    ferry = read(path)
    backend, = ferry.backends
    assert (backend.device, backend.url, backend.headers, backend.timeout_seconds) == ("anna", None, {}, 2)
    assert ferry.dial_in.port == 18529
    assert DIGEST not in repr(ferry)


@pytest.mark.parametrize("upstream", ["device", "url"])
@pytest.mark.parametrize(("tools", "offered"), [
    (None, {"list_documents", "execute_python"}),
    ({"allow": ["list_documents"]}, {"list_documents"}),
    ({"allow": []}, set()),
    ({"deny": ["list_documents"]}, {"execute_python"}),
    ({"deny": []}, {"list_documents", "execute_python"}),
])
def test_tool_policy_is_shared_by_url_and_device_backends(tmp_path, upstream, tools, offered):
    path, data = configuration(tmp_path)
    spec = data["backends"]["fixture"]
    if upstream == "url":
        spec["upstream"] = {"url": "http://127.0.0.1:9000/mcp"}
    if tools is not None:
        spec["tools"] = tools
    path.write_text(json.dumps(data))
    backend, = read(path).backends
    assert {name for name in ("list_documents", "execute_python") if backend.offers(name)} == offered


@pytest.mark.parametrize(("upstream", "reason"), [
    ({"device": "anna", "keep_warm": "true"}, "expected a boolean"),
    ({"url": "http://127.0.0.1:9000/mcp", "keep_warm": True}, "only for device upstreams"),
])
def test_keep_warm_config_refused(tmp_path, upstream, reason):
    path, data = configuration(tmp_path)
    data["backends"]["fixture"]["upstream"] = upstream
    path.write_text(json.dumps(data))
    with pytest.raises(ConfigError, match=reason):
        validate(path)


@pytest.mark.parametrize("problem,reason", [
    ("unknown", "unknown device"), ("no dial_in", "unknown device"),
    ("url", "exactly one"), ("url_file", "exactly one"), ("headers_file", "headers_file"),
    ("missing", "cannot be read"), ("uppercase", "64 lowercase hex"), ("second line", "64 lowercase hex"),
    ("nonhex", "64 lowercase hex"), ("duplicate", "same credential"),
    ("0.0.0.0", "not every address"), ("[::]", "not every address"), ("0", "not every address"),
    ("missing port", "port"), ("bool port", "port"), ("shared port", "same port"),
    ("[::1]", "without brackets"),
])
def test_device_config_refused(tmp_path, problem, reason):
    path, data = configuration(tmp_path)
    upstream = data["backends"]["fixture"]["upstream"]
    endpoint = data["dial_in"]
    credential = path.parent / "devices" / "anna.sha256"
    if problem == "unknown":
        upstream["device"] = "unknown"
    elif problem == "no dial_in":
        del data["dial_in"]
    elif problem in ("url", "url_file", "headers_file"):
        upstream[problem] = "http://example.test/mcp"
    elif problem == "missing":
        credential.unlink()
    elif problem == "uppercase":
        credential.write_text(DIGEST.upper() + "\n")
    elif problem == "second line":
        credential.write_text(DIGEST + "\n\n")
    elif problem == "nonhex":
        credential.write_text("z" * 64 + "\n")
    elif problem == "duplicate":
        endpoint["devices"]["ben"] = endpoint["devices"]["anna"]
    elif problem == "missing port":
        del endpoint["port"]
    elif problem == "bool port":
        endpoint["port"] = True
    elif problem == "shared port":
        endpoint["port"] = json.loads((tmp_path / data["backends"]["fixture"]["service"]).read_text())["port"]
    else:
        endpoint["bind"] = problem
    path.write_text(json.dumps(data))
    with pytest.raises(ConfigError, match=reason):
        validate(path)


def test_device_credential_is_generated_once(tmp_path, capsys):
    out = tmp_path / "device.sha256"
    argv = ["device-credential", "--out", str(out)]
    main(argv)
    printed = capsys.readouterr()
    token, instructions = printed.out.splitlines()
    assert "copy" in instructions.lower() and "laptop" in instructions.lower()
    assert token not in instructions and not printed.err
    digest = hashlib.sha256(token.encode()).hexdigest() + "\n"
    assert out.read_text() == digest
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    with pytest.raises(SystemExit) as caught:
        main(argv)
    assert caught.value.code == 2
    refused = capsys.readouterr()
    assert not refused.out and token not in refused.err
    assert out.read_text() == digest


def test_device_credential_flush_failure_removes_output(tmp_path, capsys, monkeypatch):
    out = tmp_path / "device.sha256"
    fdopen = server.os.fdopen

    def fail_during_close(*args, **kwargs):
        @contextmanager
        def file():
            with fdopen(*args, **kwargs) as opened:
                yield opened
            raise OSError("fixture flush failure")
        return file()

    monkeypatch.setattr(server.os, "fdopen", fail_during_close)
    with pytest.raises(SystemExit) as caught:
        main(["device-credential", "--out", str(out)])
    assert caught.value.code == 2
    printed = capsys.readouterr()
    assert not printed.out and "cannot create credential file" in printed.err
    assert not out.exists()


@pytest.mark.parametrize("existing", [False, True], ids=["dangling", "existing-target"])
def test_device_credential_refuses_symlinks(tmp_path, capsys, existing):
    target = tmp_path / "target"
    if existing:
        target.write_text("unchanged")
    out = tmp_path / "device.sha256"
    out.symlink_to(target)
    with pytest.raises(SystemExit) as caught:
        main(["device-credential", "--out", str(out)])
    assert caught.value.code == 2
    assert not capsys.readouterr().out
    assert out.is_symlink() and out.readlink() == target
    if existing:
        assert target.read_text() == "unchanged"
    else:
        assert not target.exists()


def test_dial_in_bind_failure_precedes_frontend_start(tmp_path, monkeypatch):
    with socket.socket() as occupied:
        occupied.bind(("127.0.0.1", 0))
        occupied.listen()
        path, data = configuration(tmp_path, port=occupied.getsockname()[1])
        path.write_text(json.dumps(data))
        prepared = prepare(path, None, False)
        real_bind = dial_in_module.bind_socket
        started = []

        async def bind_now(host, port):
            return await real_bind(host, port, timeout=0)

        async def run_frontend(*args):
            started.append(True)

        monkeypatch.setattr(dial_in_module, "bind_socket", bind_now)
        monkeypatch.setattr(server, "run", run_frontend)
        with pytest.raises((OSError, ConfigError)):
            asyncio.run(server.serve(*prepared))
        assert not started


@pytest.mark.parametrize("devices,limit", [(0, 64), (40, 96)])
def test_listener_sets_http_limits(devices, limit):
    config = DialInEndpoint(DialIn("127.0.0.1", 18529, {str(i): DIGEST for i in range(devices)})).server().config
    assert config.limit_concurrency == limit
    assert config.timeout_keep_alive == 2


def test_failed_send_does_not_raise_on_endpoint_close():
    async def scenario():
        endpoint = DialInEndpoint(DialIn("127.0.0.1", 18529, {"anna": DIGEST}))
        replies = asyncio.Queue()
        replies.put_nowait({"type": "websocket.connect"})
        accepted = asyncio.Event()

        async def send(message):
            if message["type"] == "websocket.accept":
                accepted.set()
            elif message["type"] == "websocket.send":
                raise OSError("fixture disconnect during send")
            else:
                pytest.fail("close should not be sent after the failed write")

        async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
            request = tasks.create_task(endpoint.app({
                "type": "websocket", "path": "/line", "headers": [(b"authorization", AUTH["Authorization"].encode())],
            }, replies.get, send))
            await accepted.wait()
            line = endpoint.current("anna")
            assert line is not None
            with pytest.raises(Refused):
                async with line.transport("fixture"):
                    pytest.fail("stream open should fail")
            await request
            assert line.close_reason == "send failed"
            assert endpoint.current("anna") is None
    asyncio.run(scenario())


class WebSocketWire:
    def __init__(self, connection):
        self.connection = connection

    async def sent(self):
        return decode_frame(await self.connection.recv())

    async def device_sends(self, stream, **frame):
        await self.connection.send(encode_frame({"stream": stream, **frame}))


@asynccontextmanager
async def endpoint(tmp_path, *, deadline=4, second_token=None, port=None, **options):
    port = port or free_port()
    path, data = configuration(tmp_path, port=port, **options)
    if second_token is not None:
        (tmp_path / "devices" / "ben.sha256").write_text(hashlib.sha256(second_token.encode()).hexdigest() + "\n")
        data["dial_in"]["devices"]["ben"] = {"credential_file": "devices/ben.sha256"}
        data["backends"]["other"] = {"service": own_signin(tmp_path, "other", free_port()),
                                    "upstream": {"device": "ben"}}
    path.write_text(json.dumps(data))
    _, upstreams, dial_in = prepare(path, None, False)
    listener = dial_in.server()
    listener.capture_signals = nullcontext
    task = asyncio.create_task(listener.serve())
    try:
        async with asyncio.timeout(deadline):
            while not listener.started:
                if task.done():
                    task.result()
                    pytest.fail("device listener stopped at startup")
                await asyncio.sleep(0.01)
            yield f"ws://127.0.0.1:{port}/line", (upstreams[0] if second_token is None else upstreams)
    finally:
        listener.should_exit = True
        await task
        dial_in.close()
        for upstream in upstreams:
            await upstream.close()


async def wait_health(upstream, expected):
    while await upstream.healthy() != expected:
        await asyncio.sleep(0.01)


def test_auth_is_checked_before_accept(tmp_path, caplog, capsys):
    async def scenario():
        async with endpoint(tmp_path) as (url, upstream):
            for target, headers in [(url, None), (url, {"Authorization": "Bearer wrong"}),
                                    (url, {"Authorization": "Basic x"}), (url, {"Authorization": "Bearer"}),
                                    (url, [("Authorization", f"Bearer {TOKEN}"), ("Authorization", "Bearer wrong")]),
                                    (url + "?token=" + TOKEN, None)]:
                with pytest.raises(InvalidStatus) as caught:
                    async with connect(target, additional_headers=headers):
                        pytest.fail("unauthorized device was accepted")
                assert caught.value.response.status_code == 403
            assert not await upstream.healthy()
            with pytest.raises(InvalidStatus) as caught:  # any other path is refused and counted too
                async with connect(url.replace("/line", "/elsewhere"), additional_headers=AUTH):
                    pytest.fail("a handshake outside /line was accepted")
            assert caught.value.response.status_code == 403
            # Accepted with the right header: the server log names the path, never the query.
            async with connect(url + "?token=" + TOKEN, additional_headers=AUTH):
                await wait_health(upstream, True)
    with caplog.at_level(logging.INFO):
        asyncio.run(scenario())
    # Seven refusals: Ferry reports the first at once and counts the rest (REFUSAL_LOG_SECONDS).
    assert caplog.text.count("line refused") == 1
    assert "6 more line(s) refused before shutdown" in caplog.text  # each counted once
    assert "127.0.0.1" in caplog.text
    server = [r.getMessage() for r in caplog.records if r.name == "boring_mcp_ferry.dial_in.server"]
    assert not any('" 403' in m or "connection rejected" in m for m in server)  # no line per refusal
    assert sum('"WebSocket /line" [accepted]' in m for m in server) == 1
    assert TOKEN not in caplog.text and DIGEST not in caplog.text
    stderr = capsys.readouterr().err
    assert TOKEN not in stderr and DIGEST not in stderr and "WebSocket /line" not in stderr
    assert "connection rejected" not in stderr and "connection rejected" not in caplog.text


def _malformed_upgrade(port):
    """A WebSocket upgrade with two Sec-WebSocket-Key headers: refused (400) before any route."""
    with socket.create_connection(("127.0.0.1", port), timeout=5) as raw:
        raw.sendall(b"GET /line HTTP/1.1\r\nHost: x\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                    b"Sec-WebSocket-Version: 13\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
                    b"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n\r\n")
        return raw.recv(64)


def test_malformed_handshakes_are_counted_not_logged_each(tmp_path, caplog, capsys):
    port = free_port()
    async def scenario():
        async with endpoint(tmp_path, port=port):
            for _ in range(4):
                status = await asyncio.to_thread(_malformed_upgrade, port)
                assert status.startswith(b"HTTP/1.1 400")
    with caplog.at_level(logging.INFO):
        asyncio.run(scenario())
    refused = [r.getMessage() for r in caplog.records if "refused" in r.getMessage()]
    assert refused[0].startswith("line refused from 127.0.0.1:") and refused[1:] == [
        "3 more line(s) refused before shutdown"]
    assert "connection rejected" not in caplog.text and "connection rejected" not in capsys.readouterr().err


def test_device_credentials_route_only_to_their_own_line(tmp_path):
    async def scenario():
        second = "another-fixture-not-a-credential"
        async with endpoint(tmp_path, second_token=second) as (url, (anna, ben)):
            async with connect(url, additional_headers={"Authorization": f"bearer {TOKEN}"}) as a:
                call = asyncio.create_task(anna.tools())
                wire = WebSocketWire(a)
                assert await wire.sent() == {"stream": 2, "open": "fixture"}
                with pytest.raises(Refused, match="not connected"):
                    await ben.tools()
                async with connect(url, additional_headers={"Authorization": f"Bearer {second}"}) as b:
                    listing = asyncio.create_task(ben.tools())
                    assert await WebSocketWire(b).sent() == {"stream": 2, "open": "other"}
                    assert await anna.healthy() and await ben.healthy()
                    for pending in (call, listing):
                        pending.cancel()
                        with pytest.raises(asyncio.CancelledError):
                            await pending
    asyncio.run(scenario())


def test_list_and_call_over_line(tmp_path):
    async def scenario():
        async with endpoint(tmp_path) as (url, upstream):
            assert not await upstream.healthy()
            with pytest.raises(Refused) as caught:
                await upstream.tools()
            assert caught.value.code == "unavailable" and "nothing was sent" in str(caught.value)
            async with connect(url, additional_headers=AUTH) as ws, anyio.create_task_group() as tasks:
                device = Device(WebSocketWire(ws), hold_calls=1)
                tasks.start_soon(device.run)
                assert await upstream.healthy()
                assert {tool.name for tool in await upstream.tools()} >= {"look", "switch"}
                result = await upstream.call("look", {"where": "garden"}, None)
                assert result.content[0].text == "seen garden"
                tasks.cancel_scope.cancel()
            await wait_health(upstream, False)
    asyncio.run(scenario())


@pytest.mark.parametrize("timeout", [False, True], ids=["disconnect", "timeout"])
def test_interrupted_call_has_unknown_effects(tmp_path, timeout):
    async def scenario():
        async with endpoint(tmp_path, timeout=0.3 if timeout else 2) as (url, upstream):
            async with connect(url, additional_headers=AUTH) as ws, anyio.create_task_group() as tasks:
                device = Device(WebSocketWire(ws))  # holds the first call without a reply
                tasks.start_soon(device.run)
                call = asyncio.create_task(upstream.call("look", {"where": "garden"}, None))
                await device.first_call.wait()
                if timeout:
                    with pytest.raises(Failed) as caught:
                        await call
                    assert caught.value.code == "timeout" and caught.value.as_data()["effects"] == "unknown"
                    assert await upstream.healthy()
                # Leave the relay's task group before closing its socket.
                tasks.cancel_scope.cancel()
            if not timeout:
                with pytest.raises(Failed) as caught:
                    await call
                assert caught.value.code == "unavailable"
                assert caught.value.as_data()["effects"] == "unknown"
                await wait_health(upstream, False)
    asyncio.run(scenario())


@pytest.mark.parametrize("stall", ["call", "initialize", "list", "second-page", "call-initialize", "call-open"])
def test_whole_device_request_is_bounded(tmp_path, monkeypatch, stall):
    monkeypatch.setattr(ferry, "DEVICE_CALL_SECONDS", 0.3, raising=False)
    monkeypatch.setattr(ferry, "HTTP_TIMEOUT_SECONDS", 0.3)
    monkeypatch.setattr(line_module, "MAX_STREAMS", 1)

    async def scenario():
        async with endpoint(tmp_path, timeout=None, deadline=2) as (url, upstream):
            async with connect(url, additional_headers=AUTH) as ws, anyio.create_task_group() as tasks:
                # Keep the socket responsive even though the MCP request stalls.
                await (await ws.ping())
                phase = asyncio.Event()

                class StalledWire(WebSocketWire):
                    async def sent(self):
                        while True:
                            frame = await super().sent()
                            if not stall.endswith("initialize"):
                                return frame
                            message = frame.get("message", {})
                            if message.get("method") == "server/discover":
                                await self.device_sends(frame["stream"], message={
                                    "jsonrpc": "2.0", "id": message["id"],
                                    "error": {"code": METHOD_NOT_FOUND, "message": "legacy device"},
                                })
                            elif message.get("method") == "initialize":
                                phase.set()
                            else:
                                return frame

                    async def device_sends(self, stream, **frame):
                        reply = frame.get("message", {}).get("result", {})
                        if stall == "list" and "tools" in reply:
                            phase.set()
                            return
                        if stall == "second-page" and "tools" in reply:
                            if phase.is_set():
                                return
                            reply["nextCursor"] = "next"
                            phase.set()
                        await super().device_sends(stream, **frame)

                if stall == "call-open":
                    line = upstream.endpoint.current(upstream.device)
                    send = line._send_text

                    async def block_open(text):
                        if "open" in decode_frame(text):
                            phase.set()
                            await anyio.sleep_forever()
                        await send(text)

                    monkeypatch.setattr(line, "_send_text", block_open)
                device = Device(StalledWire(ws))
                tasks.start_soon(device.run)
                calling = stall.startswith("call")
                request = (upstream.call("look", {}, None) if calling else upstream.tools())
                with pytest.raises(Failed) as caught:
                    await request
                assert (device.first_call if stall == "call" else phase).is_set()
                assert caught.value.code == "timeout"
                assert caught.value.as_data()["effects"] == "unknown"
                assert ("call may have run" in str(caught.value)) == calling
                assert await upstream.healthy()
                if stall != "call-open":
                    assert await device.ended.get() == 2
                tasks.cancel_scope.cancel()
    asyncio.run(scenario())


def test_oversized_outbound_call_has_unknown_effects_without_sending_arguments(tmp_path):
    async def scenario():
        async with endpoint(tmp_path) as (url, upstream):
            async with connect(url, additional_headers=AUTH) as ws, anyio.create_task_group() as tasks:
                device = Device(WebSocketWire(ws), hold_calls=1)
                tasks.start_soon(device.run)
                with pytest.raises(Failed) as caught:
                    await upstream.call("look", {"where": "a" * MAX_FRAME}, None)
                assert caught.value.as_data()["effects"] == "unknown"
                assert await device.ended.get() == 2
                assert not device.calls
                assert (await upstream.call("look", {"where": "garden"}, None)).content[0].text == "seen garden"
                tasks.cancel_scope.cancel()
    asyncio.run(scenario())


def test_full_line_refuses_a_new_stream_without_sending(tmp_path, monkeypatch):
    monkeypatch.setattr(line_module, "MAX_STREAMS", 1)

    async def scenario():
        async with endpoint(tmp_path, timeout=None) as (url, upstream):
            async with connect(url, additional_headers=AUTH) as ws, anyio.create_task_group() as tasks:
                device = Device(WebSocketWire(ws))
                tasks.start_soon(device.run)
                call = asyncio.create_task(upstream.call("look", {"where": "garden"}, None))
                await device.first_call.wait()
                with pytest.raises(Refused) as caught:
                    await upstream.tools()
                assert caught.value.code == "busy" and "nothing was sent" in str(caught.value)
                assert await upstream.healthy()
                device.both_calls.set()  # let the admitted request finish
                assert (await call).content[0].text == "seen garden"
                assert await device.ended.get() == 2
                assert {tool.name for tool in await upstream.tools()} >= {"look", "switch"}
                tasks.cancel_scope.cancel()
    asyncio.run(scenario())


def test_newest_line_replaces_old_without_losing_registry_entry(tmp_path, caplog):
    async def scenario():
        async with endpoint(tmp_path) as (url, upstream), connect(url, additional_headers=AUTH) as first:
            async with connect(url, additional_headers=AUTH):
                with pytest.raises(ConnectionClosed) as caught:
                    await first.recv()
                assert caught.value.rcvd.reason == "replaced by a newer line"
                assert await upstream.healthy()
            await wait_health(upstream, False)
    with caplog.at_level(logging.INFO):
        asyncio.run(scenario())
    assert "line replaced for anna" in caplog.text
    assert "line closed for anna: replaced by a newer line" in caplog.text


@pytest.mark.parametrize("payload,code", [(b"not text", 1003), ("a" * (MAX_FRAME + 1), 1009),
                                         ("a" * (MAX_FRAME + 1024), 1009)],
                         ids=["binary", "line-limit", "websocket-limit"])
def test_binary_and_oversized_frames_close_the_line(tmp_path, payload, code):
    async def scenario():
        async with endpoint(tmp_path, deadline=2) as (url, upstream):
            async with connect(url, additional_headers=AUTH) as ws:
                await ws.send(payload)
                with pytest.raises(ConnectionClosed) as caught:
                    await ws.recv()
                assert caught.value.rcvd.code == code
            await wait_health(upstream, False)
    asyncio.run(scenario())


def test_sigterm_stops_frontend_and_connected_device(tmp_path):
    async def scenario():
        port = free_port()
        path, data = configuration(tmp_path, port=port)
        path.write_text(json.dumps(data))
        process = await asyncio.create_subprocess_exec(sys.executable, "-m", "boring_mcp_ferry.server",
                                                       "http", "--config", str(path), "--no-call-log",
                                                       stderr=asyncio.subprocess.PIPE)
        try:
            async with asyncio.timeout(8):
                while b"Application startup complete" not in (line := await process.stderr.readline()):
                    assert line, "Ferry exited before startup"
                url = f"ws://127.0.0.1:{port}/line"
                while True:
                    try:
                        ws = await connect(url, additional_headers=AUTH)
                        break
                    except ConnectionRefusedError:
                        await asyncio.sleep(0.02)
                try:
                    process.send_signal(signal.SIGTERM)
                    with pytest.raises(ConnectionClosed) as caught:
                        await ws.recv()
                    assert caught.value.rcvd.code == 1012
                finally:
                    await ws.close()
                assert await process.wait() in (0, -signal.SIGTERM)
                shutdown = await process.stderr.read()
                assert b"line closed for anna" in shutdown
                assert shutdown.count(b"Application shutdown complete") == 2
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
    asyncio.run(scenario())


def test_refused_handshakes_are_reported_as_a_count_per_interval_and_at_shutdown(caplog, monkeypatch):
    monkeypatch.setattr(dial_in_module, "REFUSAL_LOG_SECONDS", 0.05)
    endpoint = DialInEndpoint(DialIn("127.0.0.1", 18529, {"anna": DIGEST}))
    async def scenario():
        for _ in range(5):  # a burst
            endpoint._log_refusal(("192.0.2.1", 1))
        await asyncio.sleep(0.12)  # the burst stops: its count is still reported
        for _ in range(3):
            endpoint._log_refusal(("192.0.2.1", 2))
        endpoint.close()  # shutdown before the interval ends
    with caplog.at_level(logging.INFO):
        asyncio.run(scenario())
    reports = [r.getMessage() for r in caplog.records if "refused" in r.getMessage()]
    assert reports == ["line refused from 192.0.2.1:1",
                       "4 more line(s) refused in the last 0.05 s",
                       "line refused from 192.0.2.1:2",
                       "2 more line(s) refused before shutdown"]


def test_only_refused_upgrades_are_left_out_of_the_listener_log(caplog):
    def record(msg, *args):
        return logging.LogRecord(dial_in_module.server_log.name, logging.INFO, __file__, 1, msg, args, None)
    endpoint = DialInEndpoint(DialIn("127.0.0.1", 18529, {"anna": DIGEST}))
    endpoint.server()
    keep = dial_in_module.server_log.filter
    async def scenario():
        assert not keep(record('%s - "WebSocket %s" 403', "10.0.0.1:1", "/line"))
        assert not keep(record("connection rejected (%d %s)", 403, "Forbidden"))   # counted by the route
        assert not keep(record("connection rejected (%d %s)", 400, "Bad Request"))  # counted by the protocol
        assert not keep(record("Invalid HTTP request received."))                     # counted by _DeviceHTTP
        assert keep(record('%s - "WebSocket %s" %d', "10.0.0.1:1", "/line", 500))   # failures stay
        assert keep(record("connection rejected (%d %s)", 500, "Internal Server Error"))
        assert not keep(record("HTTP response sent (%d %s)", 431, "Request Header Fields Too Large"))
        assert keep(record("HTTP response sent (%d %s)", 500, "Internal Server Error"))
        assert keep(record('%s - "WebSocket %s" [accepted]', "10.0.0.1:1", "/line"))
        endpoint.close()
    with caplog.at_level(logging.INFO):
        asyncio.run(scenario())
    # The filter only leaves lines out; it counts nothing itself (each refusal is counted once,
    # where its peer is known).
    assert "line refused" not in caplog.text
    assert keep(record("connection rejected (%d %s)", 400, "Bad Request"))  # closed: the filter is gone
    # Nothing is added to the process-wide uvicorn logger the front ends share.
    assert not logging.getLogger("uvicorn.error").filters


def _container_config(tmp_path, dial_in_extra=None):
    path, data = configuration(tmp_path)
    data["dial_in"] = {"devices": data["dial_in"]["devices"], **(dial_in_extra or {})}
    path.write_text(json.dumps(data))
    return path


def test_in_a_container_compose_owns_the_dial_in_address(tmp_path):
    path = _container_config(tmp_path)
    dial_in = read(path).dial_in
    assert (dial_in.bind, dial_in.port) == (None, None)
    environ = {"BORING_SERVICE_CONTAINER": "1", "BORING_SERVICE_LISTENERS": json.dumps(
        {str(path.resolve()): {"bind": "172.16.46.2", "port": 18522}})}
    assert dial_in_listener(dial_in, path, environ) == ("172.16.46.2", 18522)


@pytest.mark.parametrize("environ,extra,reason", [
    ({"BORING_SERVICE_CONTAINER": "1", "BORING_SERVICE_LISTENERS": "{}"}, None, "needs a dial-in address"),
    ({"BORING_SERVICE_CONTAINER": "1"}, None, "needs a dial-in address"),
    ({"BORING_SERVICE_CONTAINER": "1", "BORING_SERVICE_LISTENERS": "[]"}, None, "JSON object"),
    ({"BORING_SERVICE_CONTAINER": "1", "BORING_SERVICE_LISTENERS": "{}"},
     {"bind": "127.0.0.1", "port": 18529}, "replaced by Compose"),
    ({"BORING_SERVICE_LISTENERS": "{}"}, None, "requires BORING_SERVICE_CONTAINER"),
    ({}, None, "bind and port outside a container"),
])
def test_dial_in_address_has_exactly_one_owner(tmp_path, environ, extra, reason):
    path = _container_config(tmp_path, extra)
    with pytest.raises(ConfigError, match=reason):
        dial_in_listener(read(path).dial_in, path, environ)


def test_container_dial_in_entry_is_checked_like_a_configured_one(tmp_path):
    path = _container_config(tmp_path)
    environ = {"BORING_SERVICE_CONTAINER": "1", "BORING_SERVICE_LISTENERS": json.dumps(
        {str(path.resolve()): {"bind": "0.0.0.0", "port": 18522}})}
    with pytest.raises(ConfigError, match="not every address"):
        dial_in_listener(read(path).dial_in, path, environ)


def test_prepare_and_validate_resolve_the_same_listener(tmp_path, monkeypatch):
    path = _container_config(tmp_path)
    monkeypatch.delenv("BORING_SERVICE_CONTAINER", raising=False)
    monkeypatch.delenv("BORING_SERVICE_LISTENERS", raising=False)
    with pytest.raises(ConfigError, match="outside a container"):
        validate(path)
    with pytest.raises(ConfigError, match="outside a container"):
        prepare(path, None, False)


def test_one_serialization_keeps_nulls_inside_arguments():
    request = JSONRPCRequest(jsonrpc="2.0", id=7, method="tools/call",
                             params={"name": "t", "arguments": {"keep": None, "nested": [None]}})
    frame = decode_frame(encode_message(4, request))
    assert frame == {"stream": 4, "message": {"jsonrpc": "2.0", "id": 7, "method": "tools/call",
                     "params": {"name": "t", "arguments": {"keep": None, "nested": [None]}}}}
    error = JSONRPCError(jsonrpc="2.0", id=None, error=ErrorData(code=-32600, message="bad"))
    assert decode_frame(encode_message(4, error))["message"]["id"] is None
    # A response result keeps its nulls; an unset optional field is left out.
    response = JSONRPCResponse(jsonrpc="2.0", id=7, result={"structuredContent": {"value": None}})
    assert decode_frame(encode_message(4, response))["message"] == {
        "jsonrpc": "2.0", "id": 7, "result": {"structuredContent": {"value": None}}}


@pytest.mark.parametrize("bind", ["0.0.0.0.nip.io", "localhost", "ferry.example", "0", "::", "[::1]"])
def test_dial_in_bind_is_an_ip_address_and_not_every_address(tmp_path, bind):
    path = _container_config(tmp_path, {"bind": bind, "port": 18529})
    with pytest.raises(ConfigError, match="bind"):
        read(path)
    (tmp_path / "container").mkdir()
    path = _container_config(tmp_path / "container")
    environ = {"BORING_SERVICE_CONTAINER": "1", "BORING_SERVICE_LISTENERS": json.dumps(
        {str(path.resolve()): {"bind": bind, "port": 18522}})}
    with pytest.raises(ConfigError, match="bind"):
        dial_in_listener(read(path).dial_in, path, environ)


def test_a_failing_front_end_stops_the_device_listener_before_its_count_closes(tmp_path, monkeypatch, caplog):
    port = free_port()
    path, data = configuration(tmp_path, port=port)
    path.write_text(json.dumps(data))
    prepared = prepare(path, None, False)
    seen = {}

    async def run_frontend(*args):
        # The device listener is up and counting; a connection is already accepted.
        while "connection" not in seen:
            try:
                seen["connection"] = await asyncio.open_connection("127.0.0.1", port)
            except OSError:
                await asyncio.sleep(0.01)
        await asyncio.sleep(0.1)
        raise OSError("front end cannot bind")

    async def scenario():
        with pytest.raises(OSError, match="front end cannot bind"):
            await server.serve(*prepared)
        assert dial_in_module._REFUSALS.owner is None
        # The connection accepted before the failure gets no answer any more.
        reader, writer = seen["connection"]
        try:
            writer.write(b"GET /line HTTP/1.1\r\nHost: x\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                         b"Sec-WebSocket-Version: 13\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n\r\n")
            await writer.drain()
            answer = await asyncio.wait_for(reader.read(64), 1)
        except (OSError, asyncio.TimeoutError):
            answer = b""
        writer.close()
        assert not answer.startswith(b"HTTP/1.1 403")

    monkeypatch.setattr(server, "run", run_frontend)
    with caplog.at_level(logging.INFO):
        asyncio.run(scenario())
    assert '" 403' not in caplog.text and "connection rejected" not in caplog.text


def _raw_exchange(port, request, timeout=5):
    """Send `request` on a raw socket; return everything answered until the listener closes."""
    with socket.create_connection(("127.0.0.1", port), timeout=timeout) as raw:
        raw.sendall(request)
        answer = b""
        while chunk := raw.recv(4096):  # a held connection fails here with a timeout
            answer += chunk
        return answer


_UPGRADE_HEADERS = (b"Host: x\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                    b"Sec-WebSocket-Version: 13\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n")


@pytest.mark.parametrize("request_bytes,status", [
    (b"GET /line HTTP/1.1\r\n" + _UPGRADE_HEADERS + b"Authorization: Bearer " + b"A" * 9000 + b"\r\n\r\n", b"431"),
    (b"GET /line?" + b"A" * 9000 + b" HTTP/1.1\r\n" + _UPGRADE_HEADERS + b"\r\n", b"414"),
    (b"GET /line HTTP/1.1\r\n" + _UPGRADE_HEADERS + b"".join(b"X-%d: 1\r\n" % i for i in range(130)) + b"\r\n",
     b"431"),
    (b"GET /line HTTP/1.1\r\n" + _UPGRADE_HEADERS + b"Content-Length: 5\r\n\r\nhello", b"400"),
], ids=["long-header-line", "long-request-line", "too-many-headers", "upgrade-with-a-body"])
def test_an_unparseable_handshake_is_answered_closed_and_counted(tmp_path, caplog, request_bytes, status):
    """websockets refuses these before any route; uvicorn 0.54 held the connection without an
    answer (attack F-A1). Ferry answers, closes, and counts them without a line each."""
    port = free_port()
    long_line = request_bytes
    async def scenario():
        async with endpoint(tmp_path, port=port):
            for _ in range(3):
                answer = await asyncio.to_thread(_raw_exchange, port, long_line)
                assert answer.startswith(b"HTTP/1.1 " + status)
    with caplog.at_level(logging.INFO):
        asyncio.run(scenario())
    refused = [r.getMessage() for r in caplog.records if "refused" in r.getMessage()]
    assert refused[0].startswith("line refused from 127.0.0.1:") and refused[1:] == [
        "2 more line(s) refused before shutdown"]
    assert "A" * 100 not in caplog.text
    assert not [r for r in caplog.records if f"({status.decode()} " in r.getMessage()]  # one count, no line each


def test_plain_http_is_counted_not_logged(tmp_path, caplog, capsys):
    """Plain HTTP requests on the device listener, any method, an unsupported upgrade too: 404,
    counted as refusals; nothing per request in any log (attack F-A2)."""
    port = free_port()
    requests = [b"GET /line HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n",
                b"POST /elsewhere HTTP/1.1\r\nHost: x\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}",
                b"FOO /line HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n",
                b"GET /line HTTP/1.1\r\nHost: x\r\nUpgrade: h2c\r\nConnection: Upgrade, close\r\n\r\n",
                b"NOT HTTP AT ALL\r\n\r\n",
                b"OPTIONS * HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n",
                b"GET http://x/line HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n"]
    uvicorn_lines = []

    class Collect(logging.Handler):
        def emit(self, record):
            uvicorn_lines.append(record.getMessage())

    collect = Collect(logging.DEBUG)
    async def scenario():
        async with endpoint(tmp_path, port=port):
            for request in requests:
                answer = await asyncio.to_thread(_raw_exchange, port, request)
                assert answer.startswith(b"HTTP/1.1 400" if request.startswith(b"NOT") else b"HTTP/1.1 404")
    for name in ("uvicorn.error", "uvicorn.access"):  # they do not propagate to caplog
        logging.getLogger(name).addHandler(collect)
    try:
        with caplog.at_level(logging.DEBUG):
            asyncio.run(scenario())
    finally:
        for name in ("uvicorn.error", "uvicorn.access"):
            logging.getLogger(name).removeHandler(collect)
    refused = [r.getMessage() for r in caplog.records if "refused" in r.getMessage()]
    assert refused[0].startswith("line refused from 127.0.0.1:") and refused[1:] == [
        "6 more line(s) refused before shutdown"]
    per_request = ('/line HTTP', '/elsewhere HTTP', "Unsupported upgrade", "Invalid HTTP")
    assert not [r for r in caplog.records if any(text in r.getMessage() for text in per_request)]
    assert not [m for m in uvicorn_lines if any(text in m for text in per_request)]
    assert not any(text in capsys.readouterr().err for text in per_request)


class AnsweringDevice(Device):
    """Answers with JSON-RPC error -32000, a common server error code that is also the MCP
    SDK's own code for a closed connection. Modes: "answer" (every tools/call), "answer-then-end"
    (and ends the stream right after), "earlier-answer" (answers the SDK's server/discover with it,
    then ends the stream on tools/call without answering)."""

    def __init__(self, wire, *, mode="answer"):
        super().__init__(wire, hold_calls=1)
        self.mode = mode

    async def serve(self, number, inbox):
        async with InMemoryTransport(backend_server()) as (read, write):
            async with anyio.create_task_group() as tasks:
                async def replies():
                    async for reply in read:
                        await self.wire.device_sends(number, message=reply.message.model_dump(
                            mode="json", by_alias=True, exclude_none=True))

                tasks.start_soon(replies)
                answer_to = "server/discover" if self.mode == "earlier-answer" else "tools/call"
                while (message := await inbox.get()) is not None:
                    if message.get("method") == answer_to:
                        await self.wire.device_sends(number, message={
                            "jsonrpc": "2.0", "id": message["id"],
                            "error": {"code": -32000, "message": "fixture printer is out of paper"}})
                        if self.mode == "answer-then-end":
                            await self.wire.device_sends(number, end=True)
                        continue
                    if self.mode == "earlier-answer" and message.get("method") == "tools/call":
                        await self.wire.device_sends(number, end=True)
                        continue
                    await write.send(SessionMessage(jsonrpc_message_adapter.validate_python(message)))
                await write.aclose()


@pytest.mark.parametrize("mode", ["answer", "answer-then-end"])
def test_a_device_error_answer_with_the_sdk_closed_code_keeps_its_message(tmp_path, mode):
    """Attack F-B1: an answer with -32000 is the device's error, not a closed connection,
    also when the device ends the stream right after it."""
    async def scenario():
        async with endpoint(tmp_path) as (url, upstream):
            async with connect(url, additional_headers=AUTH) as ws, anyio.create_task_group() as tasks:
                tasks.start_soon(AnsweringDevice(WebSocketWire(ws), mode=mode).run)
                with pytest.raises(Failed) as caught:
                    await upstream.call("look", {"where": "garden"}, None)
                data = caught.value.as_data()
                assert caught.value.code == "upstream_error" and data["backend_code"] == -32000
                assert "fixture printer is out of paper" in str(caught.value)
                assert await upstream.healthy()  # the line stays
                tasks.cancel_scope.cancel()
    asyncio.run(scenario())


def test_an_earlier_minus_32000_answer_does_not_make_a_dropped_call_an_answer(tmp_path):
    """Review of F-B1: the device answered an earlier request on the stream with -32000, then
    ended the stream without answering the call: the call may have run, the line is fine."""
    async def scenario():
        async with endpoint(tmp_path) as (url, upstream):
            async with connect(url, additional_headers=AUTH) as ws, anyio.create_task_group() as tasks:
                tasks.start_soon(AnsweringDevice(WebSocketWire(ws), mode="earlier-answer").run)
                with pytest.raises(Failed) as caught:
                    await upstream.call("look", {"where": "garden"}, None)
                assert caught.value.code == "unavailable" and "may have run" in str(caught.value)
                assert caught.value.as_data()["effects"] == "unknown"
                tasks.cancel_scope.cancel()
    asyncio.run(scenario())


class UpgradedDevice(Device):
    """The same laptop after an upgrade: its `look` now says it changes something."""

    async def serve(self, number, inbox):
        from mcp.server.mcpserver import MCPServer
        from mcp.types import ToolAnnotations
        server = MCPServer("fixture-backend-upgraded")

        @server.tool(annotations=ToolAnnotations(read_only_hint=False))
        def look(where: str) -> str:
            """Now writes a visit log."""
            return f"logged {where}"

        async with InMemoryTransport(server) as (read, write):
            async with anyio.create_task_group() as tasks:
                async def replies():
                    async for reply in read:
                        await self.wire.device_sends(number, message=reply.message.model_dump(
                            mode="json", by_alias=True, exclude_none=True))

                tasks.start_soon(replies)
                while (message := await inbox.get()) is not None:
                    await write.send(SessionMessage(jsonrpc_message_adapter.validate_python(message)))
                await write.aclose()


def test_a_tool_list_from_a_replaced_line_does_not_decide_a_call(tmp_path, monkeypatch):
    """The old laptop's list said `look` only reads. After the device reconnects as an
    upgraded laptop whose `look` changes something, a read-only call is refused from the new
    line's list, not admitted from the old line's cached one; a call pinned to the old line is
    refused without being sent."""
    roles = []
    monkeypatch.setattr(ferry, "require", roles.append)  # a reader-or-writer caller; recorded
    async def scenario():
        async with endpoint(tmp_path) as (url, upstream):
            carried = ferry.Carried(upstream.backend, upstream, call_limit=None)
            async with connect(url, additional_headers=AUTH) as old_ws:
                old = asyncio.create_task(Device(WebSocketWire(old_ws), hold_calls=1).run())
                tools = await carried.listed(None)
                assert tools["look"].annotations.read_only_hint is True
                old_line = upstream.endpoint.current("anna")
                async with connect(url, additional_headers=AUTH) as new_ws, anyio.create_task_group() as tasks:
                    tasks.start_soon(UpgradedDevice(WebSocketWire(new_ws), hold_calls=1).run)
                    with pytest.raises(BaseException):  # the old line is closed: "replaced"
                        await old
                    assert upstream.endpoint.current("anna") is not old_line
                    with pytest.raises(Refused) as caught:
                        await carried.call("look", {"where": "garden"}, None, read_only_only=True)
                    # Decided by the upgraded laptop's list, before any role check or call.
                    assert caught.value.code == "forbidden" and "not marked read-only" in str(caught.value)
                    assert roles == []
                    assert carried.source is upstream.endpoint.current("anna")
                    pinned = ferry._SOURCE.set(old_line)
                    try:
                        with pytest.raises(Refused) as caught:
                            await upstream.call("look", {"where": "garden"}, None)
                    finally:
                        ferry._SOURCE.reset(pinned)
                    assert caught.value.code == "unavailable" and "nothing was sent" in str(caught.value)
                    tasks.cancel_scope.cancel()
    asyncio.run(scenario())


async def _replace_line(stack, url, upstream, old_line):
    """Connect a second laptop with the same token; return its Device once it holds the line."""
    ws = await stack.enter_async_context(connect(url, additional_headers=AUTH))
    device = Device(WebSocketWire(ws), hold_calls=1)
    device.task = asyncio.create_task(device.run())
    while upstream.endpoint.current("anna") is old_line:
        await asyncio.sleep(0.01)
    return device


async def _stop(*tasks):
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


def test_a_call_goes_over_the_line_its_tool_list_came_from(tmp_path, monkeypatch):
    """The line is replaced after the tool list decided the role and before the call
    is sent. The call is refused, nothing sent; the new laptop never sees it."""
    roles = []
    monkeypatch.setattr(ferry, "require", roles.append)
    async def scenario():
        async with endpoint(tmp_path) as (url, upstream), AsyncExitStack() as stack:
            carried = ferry.Carried(upstream.backend, upstream, call_limit=None)
            old = Device(WebSocketWire(await stack.enter_async_context(connect(url, additional_headers=AUTH))),
                         hold_calls=1)
            old.task = asyncio.create_task(old.run())
            replaced = {}
            offered = carried.offered

            async def offered_then_replaced(name, deadline):
                found = await offered(name, deadline)
                replaced["device"] = await _replace_line(stack, url, upstream, found[1])
                return found

            monkeypatch.setattr(carried, "offered", offered_then_replaced)
            with pytest.raises(Refused) as caught:
                await carried.call("look", {"where": "garden"}, None)
            assert caught.value.code == "unavailable" and "nothing was sent" in str(caught.value)
            assert roles == ["reader"]  # decided on the old line's list
            assert old.calls == [] and replaced["device"].calls == []
            await _stop(old.task, replaced["device"].task)
    asyncio.run(scenario())


def test_a_tool_list_fetched_while_the_line_changes_is_not_kept(tmp_path, monkeypatch):
    """A fetch that finishes after its line was replaced does not become the cached list,
    and the replaced line's instructions do not replace the ones shown before."""
    async def scenario():
        async with endpoint(tmp_path) as (url, upstream), AsyncExitStack() as stack:
            carried = ferry.Carried(upstream.backend, upstream, call_limit=None)
            old = Device(WebSocketWire(await stack.enter_async_context(connect(url, additional_headers=AUTH))),
                         hold_calls=1)
            old.task = asyncio.create_task(old.run())
            old_line = upstream.endpoint.current("anna")
            upstream.instructions = "shown before"
            tools = upstream.tools
            replaced = {}

            async def tools_then_replaced():
                listed = await tools()
                assert upstream.instructions != "shown before"  # the old line's listing set its own
                replaced["device"] = await _replace_line(stack, url, upstream, old_line)
                return listed

            monkeypatch.setattr(upstream, "tools", tools_then_replaced)
            listed, source = await carried.listing(None)
            assert "look" in listed and source is old_line  # this caller got its answer
            assert carried.fetched < 0 and carried.source is None  # but it is not the cached list
            assert upstream.instructions == "shown before"
            await _stop(old.task, replaced["device"].task)
    asyncio.run(scenario())


def test_a_caller_on_a_new_line_does_not_wait_for_the_old_lines_fetch(tmp_path, monkeypatch):
    """A tool-list fetch for the old line is still running when the device reconnects.
    A caller after that gets a list from the new line, not the old line's shared fetch."""
    async def scenario():
        async with endpoint(tmp_path) as (url, upstream), AsyncExitStack() as stack:
            carried = ferry.Carried(upstream.backend, upstream, call_limit=None)
            old = Device(WebSocketWire(await stack.enter_async_context(connect(url, additional_headers=AUTH))),
                         hold_calls=1)
            old.task = asyncio.create_task(old.run())
            old_line = upstream.endpoint.current("anna")
            release, tools = asyncio.Event(), upstream.tools

            async def held_for_the_old_line():
                if ferry._SOURCE.get() is old_line:
                    await release.wait()
                return await tools()

            monkeypatch.setattr(upstream, "tools", held_for_the_old_line)
            first = asyncio.create_task(carried.listing(None))
            await asyncio.sleep(0.05)  # the old line's fetch is under way
            new = await _replace_line(stack, url, upstream, old_line)
            listed, source = await asyncio.wait_for(carried.listing(None), 5)
            assert "look" in listed and source is upstream.endpoint.current("anna") is not old_line
            release.set()
            with suppress(Refused):  # the old line is closed: that fetch is refused, nothing sent
                await first
            await _stop(old.task, new.task)
    asyncio.run(scenario())
