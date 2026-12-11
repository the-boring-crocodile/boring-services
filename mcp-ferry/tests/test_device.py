"""The laptop relay against Ferry and an MCP server, both on real loopback sockets."""
import asyncio
import json
import logging
import os
import signal
import subprocess
import sys
import time
from contextlib import asynccontextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest
import uvicorn
from mcp.server.mcpserver import Context
from mcp.shared.exceptions import MCPError
from mcp.types import SamplingMessage, TextContent
from mcp.types.jsonrpc import METHOD_NOT_FOUND
from starlette.requests import Request
from starlette.responses import JSONResponse, StreamingResponse
from websockets.asyncio.server import serve as websocket_server
from websockets.exceptions import ConnectionClosed

from boring_mcp_tender import agent as device
from boring_mcp_tender.config import ConfigError, TenderConfig, _loopback, _private, _url, read
from boring_mcp_ferry.line import (MAX_LATE_FRAMES, MAX_NOTIFICATION_FRAME, MAX_STREAMS, QUEUE_SIZE,
                                  decode_frame, encode_frame)
from boring_mcp_ferry.server import main
from boring_mcp_ferry.ferry import _CALL_DEADLINE
from boring_service_kit.outcomes import Failed, Refused
from test_dial_in import TOKEN, endpoint, wait_health
from test_ferry import backend_server, free_port


def config_file(tmp_path, ferry_url, backend_url, *, token=TOKEN):
    path = tmp_path / "device.json"
    token_file = tmp_path / "token"
    token_file.write_text(token + "\n")
    token_file.chmod(0o600)
    path.write_text(json.dumps({"ferry_url": ferry_url, "token_file": "token",
                                "backends": {"fixture": {"url": backend_url}}}))
    return path


@pytest.mark.parametrize("problem,reason", [("ferry_url", "wss"), ("mode", "permissions"),
                                            ("backend", "loopback"), ("extra", "ferry_url"),
                                            ("two lines", "one line")])
def test_device_cli_refuses_bad_config(tmp_path, capsys, problem, reason):
    path = config_file(tmp_path, "ws://127.0.0.1:1/line", "http://127.0.0.1:1/mcp")
    data = json.loads(path.read_text())
    if problem == "ferry_url":
        data["ferry_url"] = "ws://example.test/line"
    elif problem == "mode":
        (tmp_path / "token").chmod(0o640)
    elif problem == "backend":
        data["backends"]["fixture"]["url"] = "http://example.test/mcp"
    elif problem == "extra":
        data["extra"] = True
    else:
        with (tmp_path / "token").open("a") as file:
            file.write("another-line\n")
    path.write_text(json.dumps(data))
    with pytest.raises(SystemExit) as error:
        main(["device", "--config", str(path)])
    stderr = capsys.readouterr().err
    assert error.value.code == 2 and reason in stderr and TOKEN not in stderr


@pytest.mark.parametrize("host,expected", [
    ("::1", True), ("[::1]", False), ("localhost", True), ("127.0.0.2", True), ("example.test", False),
])
def test_loopback_host(host, expected):
    assert _loopback(host) is expected


@pytest.mark.parametrize("url,ferry,accepted", [
    ("http://[::1]/mcp", False, True),
    ("http://::1/mcp", False, False),
    ("http://LOCALHOST/mcp", False, True),
    ("https://127.0.0.2/mcp", False, True),
    ("http://user@localhost/mcp", False, False),
    ("http://localhost/mcp?", False, False),
    ("http://localhost/mcp#", False, False),
    ("http://localhost:0/mcp", False, False),
    ("ws://[::1]/line", True, True),
    ("ws://example.test/line", True, False),
    ("wss://EXAMPLE.test/line", True, True),
])
def test_device_url(url, ferry, accepted):
    if accepted:
        assert _url(url, "fixture", ferry=ferry) == url
    else:
        with pytest.raises(ConfigError, match="fixture:"):
            _url(url, "fixture", ferry=ferry)


def test_token_file_accepts_symlink_to_private_regular_file(tmp_path):
    path = config_file(tmp_path, "ws://localhost/line", "http://localhost/mcp")
    token = tmp_path / "token"
    token.rename(tmp_path / "private-token")
    token.symlink_to("private-token")
    assert read(path).token == TOKEN


def test_token_fifo_is_refused_without_blocking(tmp_path):
    path = config_file(tmp_path, "ws://localhost/line", "http://localhost/mcp")
    token = tmp_path / "token"
    token.unlink()
    os.mkfifo(token, 0o600)
    result = subprocess.run([sys.executable, "-m", "boring_mcp_ferry.server", "device", "--config", str(path)],
                            capture_output=True, timeout=5)
    assert result.returncode == 2
    assert b"private regular file" in result.stderr


@asynccontextmanager
async def local_server(port, *, legacy=False, noisy=False, authorization=None, budgets=None):
    fixture = backend_server()
    both = asyncio.Event()
    entered = 0

    @fixture.tool()
    async def together(who: str) -> str:
        nonlocal entered
        entered += 1
        if entered == 2:
            both.set()
        await both.wait()
        return f"saw {who}"

    @fixture.tool()
    async def sample(ctx: Context) -> str:
        try:
            await ctx.session.create_message(
                [SamplingMessage(role="user", content=TextContent(type="text", text="hello"))],
                max_tokens=1, related_request_id=ctx.request_context.request_id,
            )
        except MCPError as error:
            return f"sampling refused: {error.code}"
        return "sampling unexpectedly worked"

    mcp_app = fixture.streamable_http_app()

    async def app(scope, receive, send):
        if (scope["type"] == "http" and authorization is not None
                and Request(scope).headers.get("authorization") != authorization):
            await JSONResponse({}, status_code=401)(scope, receive, send)
            return
        method = Request(scope).headers.get("mcp-method") if scope["type"] == "http" else None
        if budgets is not None and method == "tools/call":
            budgets.append(Request(scope).headers.get("pond-budget-ms"))
        if noisy and method == "tools/call":
            msg = await Request(scope, receive).json()
            result = {"resultType": "complete", "structuredContent": {"result": "call succeeded"},
                      "content": [{"type": "text", "text": "call succeeded"}]}
            frames = [
                {"method": "notifications/tools/list_changed"},
                {"method": "notifications/message", "params": {"level": "info", "data": "x" * MAX_NOTIFICATION_FRAME}},
                {"method": "notifications/message", "params": {"level": "info", "data": "small"}},
                {"id": msg["id"], "result": result},
            ]
            response = StreamingResponse(iter(f"event: message\ndata: {json.dumps(dict(frame, jsonrpc='2.0'))}\n\n"
                                              for frame in frames), media_type="text/event-stream")
            await response(scope, receive, send)
        # Force the SDK's legacy session handshake for the sampling back-channel.
        elif legacy and method == "server/discover":
            msg = await Request(scope, receive).json()
            reply = JSONResponse({"jsonrpc": "2.0", "id": msg["id"],
                                  "error": {"code": METHOD_NOT_FOUND, "message": "Legacy server"}})
            await reply(scope, receive, send)
        else:
            await mcp_app(scope, receive, send)

    listener = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning",
                                            lifespan="on", timeout_graceful_shutdown=1))
    listener.capture_signals = nullcontext
    task = asyncio.create_task(listener.serve())
    try:
        async with asyncio.timeout(4):
            while not listener.started:
                if task.done():
                    task.result()
                    pytest.fail("local server stopped at startup")
                await asyncio.sleep(0.01)
        yield f"http://127.0.0.1:{port}/mcp"
    finally:
        listener.should_exit = True
        await task


@asynccontextmanager
async def agent(path, **options):
    stop = asyncio.Event()
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(device.run(read(path), stop, **options))
        try:
            yield
        finally:
            stop.set()


def test_lists_and_calls_on_two_independent_streams(tmp_path):
    async def scenario():
        async with local_server(free_port()) as local, endpoint(tmp_path) as (url, upstream):
            async with agent(config_file(tmp_path, url, local)):
                await wait_health(upstream, True)
                assert {tool.name for tool in await upstream.tools()} >= {"look", "together"}
                result = await upstream.call("look", {"where": "garden"}, None)
                assert result.content[0].text == "seen garden"
                first, second = await asyncio.gather(*(upstream.call("together", {"who": who}, None)
                                                       for who in ("one", "two")))
                assert [first.content[0].text, second.content[0].text] == ["saw one", "saw two"]
            await wait_health(upstream, False)
    asyncio.run(scenario())


def test_authenticated_local_backend_through_ferry(tmp_path):
    async def scenario():
        auth = "Bearer fixture-backend-key"
        async with local_server(free_port(), authorization=auth) as local, endpoint(tmp_path) as (url, upstream):
            path = config_file(tmp_path, url, local)
            config = json.loads(path.read_text())
            config["backends"]["fixture"]["headers_file"] = "headers.json"
            path.write_text(json.dumps(config))
            headers = tmp_path / "headers.json"
            headers.write_text(json.dumps({"Authorization": auth}), encoding="utf-8-sig")
            headers.chmod(0o600)
            async with agent(path):
                await wait_health(upstream, True)
                reply = await upstream.call("look", {"where": "garden"}, None)
                assert reply.content[0].text == "seen garden"
    asyncio.run(scenario())


@pytest.mark.parametrize("keep_warm", [False, True])
def test_device_carries_current_budget_to_local_http(tmp_path, keep_warm):
    async def scenario():
        budgets = []
        async with local_server(free_port(), budgets=budgets) as local, endpoint(tmp_path, keep_warm=keep_warm) as (url, upstream):
            async with agent(config_file(tmp_path, url, local)):
                await wait_health(upstream, True)
                await upstream.tools()
                for seconds in (0.4, None):
                    reset = _CALL_DEADLINE.set(None if seconds is None else time.monotonic() + seconds)
                    try:
                        result = await upstream.call("look", {"where": "garden"}, 30)
                        assert result.content[0].text == "seen garden"
                    finally:
                        _CALL_DEADLINE.reset(reset)
        assert len(budgets) == 2 and 0 < int(budgets[0]) < 400 and budgets[1] is None
    asyncio.run(scenario())


def test_unknown_backend_ends_only_its_stream(tmp_path):
    async def scenario():
        async with local_server(free_port()) as local, endpoint(tmp_path) as (url, upstream):
            path = config_file(tmp_path, url, local)
            data = json.loads(path.read_text())
            data["backends"] = {"a-different-backend": {"url": local}}
            path.write_text(json.dumps(data))
            async with agent(path):
                await wait_health(upstream, True)
                line = upstream.endpoint.current("anna")
                with pytest.raises((Refused, Failed)) as error:
                    await upstream.call("look", {"where": "garden"}, None)
                assert error.value.code == "unavailable"
                assert upstream.endpoint.current("anna") is line
    asyncio.run(scenario())


def test_server_unreachable_then_available_on_same_line(tmp_path):
    async def scenario():
        port = free_port()
        async with endpoint(tmp_path) as (url, upstream):
            async with agent(config_file(tmp_path, url, f"http://127.0.0.1:{port}/mcp")):
                await wait_health(upstream, True)
                line = upstream.endpoint.current("anna")
                with pytest.raises((Refused, Failed)) as error:
                    await upstream.call("look", {"where": "garden"}, None)
                assert error.value.code == "unavailable"
                async with local_server(port):
                    assert (await upstream.call("look", {"where": "garden"}, None)).content[0].text == "seen garden"
                assert upstream.endpoint.current("anna") is line
    asyncio.run(scenario())


def test_sampling_refused_locally(tmp_path):
    async def scenario():
        async with local_server(free_port(), legacy=True) as local, endpoint(tmp_path) as (url, upstream):
            async with agent(config_file(tmp_path, url, local)):
                await wait_health(upstream, True)
                result = await upstream.call("sample", {}, None)
                assert not result.is_error
                assert result.content[0].text == f"sampling refused: {METHOD_NOT_FOUND}"
                assert await upstream.healthy()
    asyncio.run(scenario())


def test_cancelled_requests_release_pending_slots():
    async def scenario():
        request_ids = [*range(QUEUE_SIZE), "last"]

        async def messages():
            for request_id in request_ids:
                for fields in ({"id": request_id, "method": "ping"},
                               {"method": "notifications/cancelled", "params": {"requestId": request_id}}):
                    yield device._take_budget(device._from_ferry(dict(fields, jsonrpc="2.0")))

        sent = []

        async def send(item):
            sent.append(item)

        relay = device._Relay("fixture", messages())
        await relay.forward(SimpleNamespace(send=send))
        assert not relay.pending
        assert [msg.params["requestId"] for msg in sent[1::2]] == request_ids
    asyncio.run(scenario())


def test_local_noisy_notifications_do_not_break_call(tmp_path, monkeypatch):
    notifications = []
    send = device._DeviceLine._send

    async def observe(self, text):
        message = decode_frame(text).get("message", {})
        if "method" in message:
            notifications.append(message)
        await send(self, text)

    monkeypatch.setattr(device._DeviceLine, "_send", observe)

    async def scenario():
        async with local_server(free_port(), noisy=True) as local, endpoint(tmp_path) as (url, upstream):
            async with agent(config_file(tmp_path, url, local)):
                await wait_health(upstream, True)
                result = await upstream.call("look", {"where": "garden"}, None)
                assert not result.is_error
                assert result.content[0].text == "call succeeded"
    asyncio.run(scenario())
    assert [msg["method"] for msg in notifications] == ["notifications/message"]
    assert notifications[0]["params"]["data"] == "small"


@asynccontextmanager
async def ferry_peer(tmp_path):
    connected = asyncio.get_running_loop().create_future()

    async def handle(ws):
        if not connected.done():
            connected.set_result(ws)
        await ws.wait_closed()

    async with websocket_server(handle, "127.0.0.1", 0) as listener:
        port = listener.sockets[0].getsockname()[1]
        path = config_file(tmp_path, f"ws://127.0.0.1:{port}/line", "http://127.0.0.1:1/mcp")
        async with asyncio.timeout(5), agent(path):
            yield await connected


def test_message_for_unopened_stream_closes_line(tmp_path):
    async def scenario():
        async with ferry_peer(tmp_path) as ws:
            await ws.send(encode_frame({"stream": 2, "message": {"jsonrpc": "2.0", "method": "ping", "id": 1}}))
            with pytest.raises(ConnectionClosed) as closed:
                await ws.recv()
            assert (closed.value.rcvd.code, closed.value.rcvd.reason) == (1008, "unopened stream")
    asyncio.run(scenario())


def test_stream_and_late_frame_limits(tmp_path):
    async def scenario():
        async with ferry_peer(tmp_path) as ws:
            for number in range(2, 2 * MAX_STREAMS + 1, 2):
                await ws.send(encode_frame({"stream": number, "open": "fixture"}))
            overflow = 2 * (MAX_STREAMS + 1)
            await ws.send(encode_frame({"stream": overflow, "open": "fixture"}))
            assert decode_frame(await ws.recv()) == {"stream": overflow, "end": True}
            late = encode_frame({"stream": overflow, "end": True})
            for _ in range(MAX_LATE_FRAMES):
                await ws.send(late)
            await ws.send(encode_frame({"stream": overflow + 2, "open": "fixture"}))
            assert decode_frame(await ws.recv()) == {"stream": overflow + 2, "end": True}
            await ws.send(late)
            with pytest.raises(ConnectionClosed) as closed:
                await ws.recv()
            assert (closed.value.rcvd.code, closed.value.rcvd.reason) == (1008, "too many late frames")
    asyncio.run(scenario())


def test_reconnect_after_unexpected_line_error(tmp_path, monkeypatch, caplog):
    attempts = 0
    reconnected = asyncio.Event()
    run_line = device._DeviceLine.run
    detail = "unexpected error detail that must not be logged"

    async def fail_once(self):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError(detail)
        reconnected.set()
        await run_line(self)

    monkeypatch.setattr(device._DeviceLine, "run", fail_once)

    async def scenario():
        async with local_server(free_port()) as local, endpoint(tmp_path) as (url, upstream):
            async with agent(config_file(tmp_path, url, local), min_delay=0.01):
                await reconnected.wait()
                await wait_health(upstream, True)
                result = await upstream.call("look", {"where": "garden"}, None)
                assert result.content[0].text == "seen garden"
    with caplog.at_level(logging.INFO, logger=device.__name__):
        asyncio.run(scenario())
    assert attempts == 2
    assert "disconnected: RuntimeError" in caplog.text and detail not in caplog.text


def test_reconnect_backoff_grows_caps_and_resets(monkeypatch):
    now = 0.0
    delays = []
    lifetimes = iter((0, 0, 0, 0, 60, None))

    @asynccontextmanager
    async def connect(*args, **kwargs):
        yield SimpleNamespace(close_code=1000)

    async def run_line(self):
        nonlocal now
        lifetime = next(lifetimes)
        if lifetime is None:
            raise asyncio.CancelledError
        now += lifetime

    async def sleep(delay):
        delays.append(delay)
        assert len(delays) <= 5

    clock = SimpleNamespace(time=lambda: now)
    monkeypatch.setattr(device, "asyncio", SimpleNamespace(get_running_loop=lambda: clock, sleep=sleep,
                                                         Lock=asyncio.Lock))
    monkeypatch.setattr(device, "random", SimpleNamespace(uniform=lambda low, high: high))
    monkeypatch.setattr(device, "_DirectConnect", connect)
    monkeypatch.setattr(device._DeviceLine, "run", run_line)
    config = TenderConfig("ws://localhost/line", TOKEN, {})
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(device._reconnect(config, 0.01, 0.04))
    assert delays == [0.01, 0.02, 0.04, 0.04, 0.01]


def test_second_shutdown_signal_forces_exit():
    # Simulate stalled cleanup, and send the second signal only after the first starts it.
    child = """
import asyncio
from boring_mcp_tender import agent as device

async def run(config, stop, **_):
    print('ready', flush=True)
    await stop.wait()
    print('stopping', flush=True)
    await asyncio.Future()

device.run = run
asyncio.run(device.serve(None))
"""

    async def scenario():
        process = await asyncio.create_subprocess_exec(sys.executable, "-c", child, stdout=asyncio.subprocess.PIPE)
        try:
            async with asyncio.timeout(5):
                assert await process.stdout.readline() == b"ready\n"
                process.send_signal(signal.SIGINT)
                assert await process.stdout.readline() == b"stopping\n"
                process.send_signal(signal.SIGTERM)
                async with asyncio.timeout(1):
                    assert await process.wait() == 128 + signal.SIGTERM
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
    asyncio.run(scenario())


def test_reconnect_after_ferry_restart(tmp_path):
    async def scenario():
        port = free_port()
        for name in ("before", "after"):
            (tmp_path / name).mkdir(mode=0o700)
        async with local_server(free_port()) as local:
            path = config_file(tmp_path, f"ws://127.0.0.1:{port}/line", local)
            async with asyncio.timeout(6), agent(path, min_delay=0.02, max_delay=0.06):
                async with endpoint(tmp_path / "before", port=port) as (_, before):
                    await wait_health(before, True)
                    assert (await before.call("look", {"where": "before"}, None)).content[0].text == "seen before"
                await wait_health(before, False)
                async with endpoint(tmp_path / "after", port=port) as (_, after):
                    await wait_health(after, True)
                    assert (await after.call("look", {"where": "after"}, None)).content[0].text == "seen after"
    asyncio.run(scenario())


def test_credential_refusal_retries_at_maximum(tmp_path, caplog):
    wrong = "wrong-fixture-token"

    def refusals():
        return [record for record in caplog.records if record.getMessage() == "credential refused"]

    async def scenario():
        async with endpoint(tmp_path) as (url, upstream):
            path = config_file(tmp_path, url, "http://127.0.0.1:1/mcp", token=wrong)
            async with agent(path, min_delay=0.002, max_delay=0.06):
                while len(refusals()) < 3:
                    await asyncio.sleep(0.002)
                assert not await upstream.healthy()
    with caplog.at_level(logging.DEBUG):
        asyncio.run(scenario())
    first, second, third, *_ = refusals()
    assert second.created - first.created >= 0.055 and third.created - second.created >= 0.055
    assert wrong not in caplog.text


def test_user_unit_runs_the_installed_device_command():
    from pathlib import Path
    import tomllib
    root = Path(__file__).resolve().parents[1]
    unit = (root / "deploy/device/boring-ferry-device.service").read_text()
    exec_start, = [line.split("=", 1)[1] for line in unit.splitlines() if line.startswith("ExecStart=")]
    program, command, option, config = exec_start.split()
    scripts = tomllib.loads((root / "pyproject.toml").read_text())["project"]["scripts"]
    assert Path(program).name in scripts
    assert (command, option) == ("device", "--config") and config.endswith("/device.json")


def test_windows_token_must_sit_in_the_own_profile(tmp_path, monkeypatch):
    home, elsewhere = tmp_path / "home", tmp_path / "shared"
    home.mkdir(), elsewhere.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    inside, outside = home / "token", elsewhere / "token"
    for path in (inside, outside):
        path.write_text("t\n")
        path.chmod(0o644)  # Windows always reports group/other bits; they say nothing there
    assert _private(inside, 0o100666, windows=True)
    assert not _private(outside, 0o100666, windows=True)
    assert not _private(inside, 0o100644, windows=False)  # POSIX keeps the mode rule
    assert _private(inside, 0o100600, windows=False)


def test_serve_falls_back_to_signal_signal_without_loop_signal_handlers(monkeypatch):
    import signal as signals
    started = []

    async def run(config, stop, **_):
        started.append(True)
        signals.raise_signal(signals.SIGINT)  # what Ctrl+C does on Windows
        await asyncio.wait_for(stop.wait(), 5)

    def unsupported(self, *args):
        raise NotImplementedError
    monkeypatch.setattr(device, "run", run)
    monkeypatch.setattr(asyncio.AbstractEventLoop, "add_signal_handler", unsupported)
    monkeypatch.setattr(type(asyncio.new_event_loop()), "add_signal_handler", unsupported)
    before = signals.getsignal(signals.SIGINT)
    asyncio.run(device.serve(None))
    assert started and signals.getsignal(signals.SIGINT) is before
