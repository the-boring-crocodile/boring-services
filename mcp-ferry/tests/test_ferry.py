"""The ferry end to end: Crocodile tokens in front (the kit's fake control plane),
a real MCP server over HTTP behind it (uvicorn on a loopback port)."""
import asyncio
import json
import logging
import signal
import socket
import subprocess
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
import uvicorn
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from boring_service_kit.testing import OWN_URL, Service, mcp_headers, mcp_meta
from boring_mcp_ferry import ferry
from boring_mcp_ferry.config import ConfigError, read
from boring_mcp_ferry.server import prepare, quiet_http_logs
from boring_service_kit.outcomes import Failed, Refused


def load_backend(url):
    from boring_mcp_ferry.config import Backend
    return Backend(name="x", service=Path("x.json"), url=url, headers={}, timeout_seconds=None,
                   allow=None, deny=frozenset())


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def backend_server():
    server = MCPServer("fixture-backend", instructions="Fixture backend: look reads, switch changes.")

    @server.tool(annotations=ToolAnnotations(read_only_hint=True))
    def look(where: str) -> str:
        """Read something."""
        return f"seen {where}"

    @server.tool(annotations=ToolAnnotations(read_only_hint=False))
    def switch(on: bool) -> str:
        """Change something."""
        return f"switched {'on' if on else 'off'}"

    @server.tool(annotations=ToolAnnotations(read_only_hint=True))
    def secret_tool() -> str:
        """Filtered out by the ferry."""
        return "never"

    @server.tool(annotations=ToolAnnotations(read_only_hint=True))
    async def slow(seconds: float) -> str:
        """Takes its time."""
        await asyncio.sleep(seconds)
        return "late"

    @server.tool(annotations=ToolAnnotations(read_only_hint=True))
    def broken() -> str:
        """Fails on its own terms."""
        raise ToolError("the backend's own error")
    return server


@asynccontextmanager
async def backend(port):
    app = backend_server().streamable_http_app()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", lifespan="on"))
    server.capture_signals = lambda: __import__("contextlib").nullcontext()  # the test owns the signals
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.02)
    try:
        yield f"http://127.0.0.1:{port}/mcp"
    finally:
        server.should_exit = True
        await task


def write_config(tmp_path, service, backend_url, tools=None, name="fixture", own_url=OWN_URL,
                 timeout_seconds=None):
    (tmp_path / "secret").write_text("fixture-only")
    (tmp_path / f"{name}-url").write_text(backend_url + "\n")
    spec = {"url": own_url, "mode": "crocodile",
            "crocodile": {"url": service.cp.url, "client_id": "fixture", "secret_file": "secret"}}
    (tmp_path / f"{name}.json").write_text(json.dumps(spec))
    backend_spec = {"service": f"{name}.json", "upstream": {"url_file": f"{name}-url"}}
    if timeout_seconds is not None:
        backend_spec["upstream"]["timeout_seconds"] = timeout_seconds
    if tools is not None:
        backend_spec["tools"] = tools
    (tmp_path / "config.json").write_text(json.dumps({"backends": {name: backend_spec}}))
    return tmp_path / "config.json"


@asynccontextmanager
async def ferry_with(tmp_path, backend_url, tools=None, timeout_seconds=None):
    service = Service()
    path = write_config(tmp_path, service, backend_url, tools, timeout_seconds=timeout_seconds)
    (front,), upstreams, _ = prepare(path, tmp_path / "state", True)
    service.app = front.app
    async with service:
        yield service, front
    for upstream in upstreams:
        await upstream.close()


def test_tools_pass_through_with_roles_and_filter(tmp_path):
    async def scenario():
        async with backend(free_port()) as url, ferry_with(tmp_path, url, {"deny": ["secret_tool"]}) as (svc, _):
            listed = await svc.client.post("/mcp", headers=mcp_headers("tools/list", token="meadow"),
                                           json={"jsonrpc": "2.0", "id": 1, "method": "tools/list",
                                                 "params": {"_meta": mcp_meta()}})
            names = {t["name"] for t in listed.json()["result"]["tools"]}
            assert names == {"look", "switch", "slow", "broken"}  # secret_tool filtered
            assert await svc.result("look", {"where": "garden"}, "meadow") == (False, "seen garden")
            error, refused = await svc.result("switch", {"on": True}, "meadow")  # reader, write tool
            assert error and refused["code"] == "forbidden"
            assert await svc.result("switch", {"on": True}, "pond") == (False, "switched on")
            error, refused = await svc.result("secret_tool", {}, "pond")
            assert error and refused["code"] == "not_found"
            error, refused = await svc.result("nope", {}, "pond")
            assert error and refused["code"] == "not_found"
            error, text = await svc.result("broken", {}, "pond")  # the backend's own error, unchanged
            assert error and "the backend's own error" in text
            assert (await svc.call("look", {"where": "x"}, None)).status_code == 401
            assert (await svc.call("look", {"where": "x"}, "other-service")).status_code == 401
        log = (tmp_path / "state" / "fixture-calls.jsonl").read_text()
        assert '"tool":"look"' in log.replace(" ", "") and "garden" not in log  # names, no values
    asyncio.run(scenario())


def test_allow_list_offers_only_named_tools(tmp_path):
    async def scenario():
        async with backend(free_port()) as url, ferry_with(tmp_path, url, {"allow": ["look"]}) as (svc, _):
            assert await svc.result("look", {"where": "a"}, "pond") == (False, "seen a")
            error, refused = await svc.result("switch", {"on": False}, "pond")
            assert error and refused["code"] == "not_found"
    asyncio.run(scenario())


@pytest.mark.parametrize("timeout_seconds", [None, 0.45])
def test_backend_call_uses_its_configured_timeout_and_crocodile_cap(tmp_path, monkeypatch, timeout_seconds):
    monkeypatch.setattr(ferry, "HTTP_TIMEOUT_SECONDS", 0.25)

    async def scenario():
        async with backend(free_port()) as url, ferry_with(
                tmp_path, url, timeout_seconds=timeout_seconds) as (svc, front):
            carried = front.server.carried
            assert await svc.result("look", {"where": "warm"}, "pond") == (False, "seen warm")
            reads = []

            async def read_timeout(request):
                reads.append(request.extensions["timeout"]["read"])

            carried.upstream.http.event_hooks["request"].append(read_timeout)
            error, result = await svc.result("slow", {"seconds": 0.65}, "pond")
            expected = front.config.call_limit if timeout_seconds is None else timeout_seconds
            assert reads and set(reads) == {expected}
            if timeout_seconds is None:
                assert (error, result) == (False, "late")
            else:
                assert error and result["status"] == "failed" and result["code"] == "timeout"
                assert "did not answer within 0.45 s" in result["message"]

    asyncio.run(scenario())


def test_listing_and_health_still_have_separate_caps(tmp_path, monkeypatch):
    monkeypatch.setattr(ferry, "FETCH_CAP_SECONDS", 0.05)
    # 0.3 s: the health request must reach the transport before its cap ends it; with 0.05 s a busy
    # Windows test box sometimes cut it before the hook saw it (rc14 services suite, 2026-11-07)
    monkeypatch.setattr(ferry, "HEALTH_SECONDS", 0.3)
    monkeypatch.setattr(ferry, "HTTP_TIMEOUT_SECONDS", 0.4)

    async def scenario():
        async with ferry_with(tmp_path, "http://127.0.0.1:1/mcp") as (_, front):
            # A plain MCP frontend has no Crocodile call budget; keep its separate
            # listing/health caps exercised independently of the Crocodile fixture.
            carried = ferry.Carried(front.server.carried.backend, front.server.carried.upstream, call_limit=None)
            upstream = carried.upstream
            reads = []

            async def hang(request):
                reads.append(request.extensions["timeout"]["read"])
                await asyncio.Event().wait()

            upstream.http.event_hooks["request"].append(hang)
            with pytest.raises(Refused, match="did not list its tools within 0.05 s") as failure:
                await asyncio.wait_for(carried._capped_refresh(), timeout=1)
            assert failure.value.code == "timeout"
            assert not await asyncio.wait_for(upstream.healthy(), timeout=1)
            assert reads == [0.4, 0.4]

    asyncio.run(scenario())


def test_tool_connection_refusal_still_fails_fast(tmp_path):
    async def scenario():
        port = free_port()
        url = f"http://127.0.0.1:{port}/mcp"
        async with ferry_with(tmp_path, url) as (svc, _):
            async with backend(port):
                assert await svc.result("look", {"where": "warm"}, "pond") == (False, "seen warm")
            error, refused = await asyncio.wait_for(svc.result("look", {"where": "gone"}, "pond"), timeout=10)  # Windows needs ~2 s to report a refused connection
            assert error and refused["status"] == "refused" and refused["code"] == "unavailable"
            assert "accepts no connection" in refused["message"]

    asyncio.run(scenario())


def test_timeout_is_a_failure_that_may_have_run(tmp_path):
    async def scenario():
        async with backend(free_port()) as url, ferry_with(tmp_path, url) as (svc, front):
            await svc.result("look", {"where": "warm"}, "pond")  # tool list fetched
            front.server.carried.timeout = 0.3
            error, failed = await svc.result("slow", {"seconds": 2}, "pond")
            assert error and failed["status"] == "failed" and failed["code"] == "timeout"
            assert "may have run" in failed["message"]
    asyncio.run(scenario())


def test_one_deadline_covers_the_tool_list_and_the_call(tmp_path):
    async def scenario():
        async with backend(free_port()) as url, ferry_with(tmp_path, url) as (svc, front):
            front.server.carried.timeout = 0.8
            real = front.server.carried.upstream.tools

            async def slow_list():
                await asyncio.sleep(0.5)
                return await real()
            front.server.carried.upstream.tools = slow_list
            front.server.carried.fetched = -1e9  # stale: this call must fetch the list first
            started = time.monotonic()
            error, failed = await svc.result("slow", {"seconds": 0.6}, "pond")  # 0.5 + 0.6 > 0.8
            assert error and failed["code"] == "timeout"
            assert time.monotonic() - started < 1.05  # one 0.8 s deadline, not two
    asyncio.run(scenario())


def test_short_incoming_budget_caps_ferry_and_direct_http(tmp_path):
    async def scenario():
        async with backend(free_port()) as url, ferry_with(tmp_path, url, timeout_seconds=30) as (svc, front):
            carried = front.server.carried
            assert await svc.result("look", {"where": "warm"}) == (False, "seen warm")
            budgets = []

            async def collect(request):
                if request.headers.get("mcp-method") == "tools/call":
                    budgets.append(int(request.headers["pond-budget-ms"]))

            carried.upstream.http.event_hooks["request"].append(collect)
            body = {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                    "params": {"name": "slow", "arguments": {"seconds": 2}, "_meta": mcp_meta("pond")}}
            headers = {**mcp_headers("tools/call"), "Authorization": "Bearer pond",
                       "Mcp-Name": "slow", "pond-budget-ms": "400"}
            started = time.monotonic()
            response = await svc.client.post("/mcp", headers=headers, json=body)
            assert time.monotonic() - started < 1
            assert budgets and 0 < budgets[0] < 400
            detail = json.loads(response.json()["result"]["content"][0]["text"])
            assert detail["code"] == "timeout" and detail["effects"] == "unknown"
    asyncio.run(scenario())


def test_a_call_fetches_the_tool_list_once(tmp_path):
    async def scenario():
        async with backend(free_port()) as url, ferry_with(tmp_path, url) as (svc, front):
            real = front.server.carried.upstream.tools
            fetched = []

            async def counted():
                fetched.append(1)
                return await real()
            front.server.carried.upstream.tools = counted
            front.server.carried.fetched = -1e9  # stale: the SDK's own tools/list and the call share one fetch
            assert await svc.result("look", {"where": "garden"}, "pond") == (False, "seen garden")
            assert len(fetched) == 1
    asyncio.run(scenario())


def test_concurrent_calls_on_a_stale_list_share_one_fetch(tmp_path):
    async def scenario():
        async with backend(free_port()) as url, ferry_with(tmp_path, url) as (svc, front):
            real, fetched = front.server.carried.upstream.tools, []

            async def counted():
                fetched.append(1)
                await asyncio.sleep(0.2)
                return await real()
            front.server.carried.upstream.tools = counted
            front.server.carried.fetched = -1e9
            answers = await asyncio.gather(*(svc.result("look", {"where": str(i)}, "pond") for i in range(8)))
            assert answers == [(False, f"seen {i}") for i in range(8)]
            assert len(fetched) == 1
    asyncio.run(scenario())


def test_protocol_errors_do_not_echo_the_backend_url():
    backend_ = load_backend("http://homeassistant:8086/s3cret-path")
    upstream = ferry.Upstream(backend_)
    text = upstream.redact("Redirect to http://homeassistant:8086/s3cret-path/ not followed; /s3cret-path")
    assert "s3cret" not in text and text.count("<backend URL>") == 2
    asyncio.run(upstream.close())


def test_a_hung_tool_list_does_not_wedge_later_calls(tmp_path):
    async def scenario():
        async with backend(free_port()) as url, ferry_with(tmp_path, url) as (svc, front):
            front.server.carried.timeout = 0.5
            real, hang = front.server.carried.upstream.tools, [True]

            async def sometimes_hung():
                if hang[0]:
                    await asyncio.Event().wait()  # never answers, never fails
                return await real()
            front.server.carried.upstream.tools = sometimes_hung
            front.server.carried.fetched = -1e9
            error, refused = await svc.result("look", {"where": "x"}, "pond")
            assert error and refused["status"] == "refused"
            hang[0] = False  # the backend recovers
            await asyncio.sleep(0.6)  # the hung fetch has met its own cap by now
            assert await svc.result("look", {"where": "y"}, "pond") == (False, "seen y")
    asyncio.run(scenario())


def test_a_tool_list_that_fails_is_a_refusal_nothing_sent(tmp_path):
    async def scenario():
        async with backend(free_port()) as url, ferry_with(tmp_path, url) as (svc, front):
            async def broken():
                raise Failed("connection", "lost", effects="unknown")
            front.server.carried.upstream.tools = broken
            error, refused = await svc.result("look", {"where": "x"}, "pond")
            assert error and refused["status"] == "refused" and refused["code"] == "unavailable"
            assert "nothing was sent" in refused["message"]
    asyncio.run(scenario())


def test_unknown_names_do_not_fetch_a_fresh_list_again(tmp_path):
    async def scenario():
        async with backend(free_port()) as url, ferry_with(tmp_path, url) as (svc, front):
            real, fetched = front.server.carried.upstream.tools, []

            async def counting():
                fetched.append(1)
                return await real()
            front.server.carried.upstream.tools = counting
            await svc.result("look", {"where": "x"}, "pond")
            front.server.carried.fetched -= 5  # older than the SDK's own listing would once have reused
            for arguments in ({}, {"a": 1}, {"b": 2}):  # with arguments the SDK lists the tools first
                error, refused = await svc.result("nope", arguments, "pond")
                assert error and refused["code"] == "not_found"
            assert len(fetched) == 1
    asyncio.run(scenario())


def test_backend_urls_stay_out_of_the_logs(tmp_path, caplog):
    async def scenario():
        async with backend(free_port()) as url, ferry_with(tmp_path, url) as (svc, _):
            await svc.result("look", {"where": "x"}, "pond")
            return url
    levels = {n: logging.getLogger(n).level for n in ("httpx2", "httpcore2", "httpx", "httpcore")}
    try:
        with caplog.at_level(logging.INFO):
            url = asyncio.run(scenario())
            assert url in caplog.text  # the HTTP client logs request URLs at INFO ...
        caplog.clear()
        quiet_http_logs()  # ... which the ferry's process turns off
        with caplog.at_level(logging.INFO):
            url = asyncio.run(scenario())
        assert url.rsplit("/", 1)[0] not in caplog.text
    finally:
        for name, level in levels.items():
            logging.getLogger(name).setLevel(level)


def test_front_ends_wire_the_named_registration(tmp_path, caplog):
    async def scenario():
        async with ferry_with(tmp_path, f"http://127.0.0.1:{free_port()}/mcp") as (_, front):
            with caplog.at_level(logging.INFO, logger="boring_mcp_ferry"):
                await front.config.watchdog.register()
    asyncio.run(scenario())
    assert "MCP registration of fixture: not registered" in caplog.text  # the fake ack is malformed


def test_backend_down_is_unavailable_and_nothing_sent(tmp_path):
    async def scenario():
        async with ferry_with(tmp_path, f"http://127.0.0.1:{free_port()}/mcp") as (svc, front):
            error, refused = await svc.result("look", {"where": "x"}, "pond")
            assert error and refused["status"] == "refused" and refused["code"] == "unavailable"
            assert not await front.server.carried.upstream.healthy()
    asyncio.run(scenario())


def discover_request(svc):
    return svc.client.post("/mcp", headers=mcp_headers("server/discover"),
                           json={"jsonrpc": "2.0", "id": 1, "method": "server/discover",
                                 "params": {"_meta": mcp_meta("pond")}})


def test_heartbeat_only_while_the_backend_answers(tmp_path):
    async def scenario():
        port = free_port()
        async with backend(port) as url:
            async with ferry_with(tmp_path, url) as (svc, _):
                assert (await discover_request(svc)).status_code == 200
        async with ferry_with(tmp_path / "down", f"http://127.0.0.1:{port}/mcp") as (svc, _):
            response = await discover_request(svc)
            assert response.status_code == 503 and "not reachable" in response.text
    (tmp_path / "down").mkdir()
    asyncio.run(scenario())


def test_registration_attempts_name_the_backend(tmp_path, caplog):
    class Dog:
        async def register(self):
            return {"ping_interval_seconds": 3, "sources": ["pond"]}
    dog = Dog()
    ferry.labelled(dog, "homeassistant")
    with caplog.at_level(logging.INFO, logger="boring_mcp_ferry"):
        asyncio.run(dog.register())
    assert "MCP registration of homeassistant: registered" in caplog.text


@pytest.mark.parametrize("config, message", [
    ({}, "at least one backend"),
    ({"backends": {"Bad_Name": {"service": "s.json", "upstream": {"url": "http://x/mcp"}}}}, "lowercase"),
    ({"backends": {"a": {"service": "s.json", "upstream": {"url": "http://x/mcp", "url_file": "f"}}}}, "exactly one"),
    ({"backends": {"a": {"service": "s.json", "upstream": {"url": "http://u:p@x/mcp"}}}}, "without credentials"),
    ({"backends": {"a": {"service": "s.json", "upstream": {"url": "http://x/mcp"}, "tools": {"allow": [], "deny": []}}}},
     "exactly one of allow or deny"),
    ({"backends": {"a": {"service": "s.json", "upstream": {"url": "http://x/mcp"}, "extra": 1}}}, "upstream, optional service"),
    ({"backends": {"a": {"service": "s.json", "upstream": {"url": "http://x/mcp", "timeout_seconds": 0}}}}, "positive"),
])
def test_bad_configuration_is_refused(tmp_path, config, message):
    path = tmp_path / "config.json"
    path.write_text(json.dumps(config))
    with pytest.raises(ConfigError, match=message):
        read(path)


def test_headers_file_rejects_transport_headers(tmp_path):
    (tmp_path / "h.json").write_text(json.dumps({"Host": "evil"}))
    (tmp_path / "config.json").write_text(json.dumps({"backends": {"a": {
        "service": "s.json", "upstream": {"url": "http://x/mcp", "headers_file": "h.json"}}}}))
    with pytest.raises(ConfigError, match="transport headers"):
        read(tmp_path / "config.json")
    (tmp_path / "h.json").write_text(json.dumps({"X-Api-Key": "k"}))
    assert read(tmp_path / "config.json").backends[0].headers == {"X-Api-Key": "k"}


@pytest.mark.parametrize("bind", ["0.0.0.0", "0", "::", "[::]", "::0", "0:0:0:0:0:0:0:0", " "])
def test_front_ends_must_not_listen_on_every_address(tmp_path, bind):
    service = Service()
    try:
        path = write_config(tmp_path, service, "http://127.0.0.1:1/mcp", own_url="https://ferry.example.test/x/mcp")
        spec = json.loads((tmp_path / "fixture.json").read_text())
        (tmp_path / "fixture.json").write_text(json.dumps({**spec, "bind": bind, "behind_proxy": True, "port": 18520}))
        with pytest.raises(ConfigError, match="not every address"):
            prepare(path, None, False)
    finally:
        service.cp.close()


def test_two_backends_cannot_share_a_service_identity(tmp_path):
    service = Service()
    try:
        write_config(tmp_path, service, "http://127.0.0.1:1/mcp")
        spec = json.loads((tmp_path / "fixture.json").read_text())
        (tmp_path / "second.json").write_text(json.dumps({**spec, "url": "http://127.0.0.1:18598/mcp"}))
        (tmp_path / "config.json").write_text(json.dumps({"backends": {
            "fixture": {"service": "fixture.json", "upstream": {"url": "http://127.0.0.1:1/mcp"}},
            "second": {"service": "second.json", "upstream": {"url": "http://127.0.0.1:2/mcp"}}}}))
        with pytest.raises(ConfigError, match="same client_id"):
            prepare(tmp_path / "config.json", None, False)
    finally:
        service.cp.close()


def test_a_backend_front_end_may_take_access_keys(tmp_path):
    """Every front end is a kit front end: a backend's own takes what a gateway takes."""
    (tmp_path / "keys.json").write_text("{}")
    (tmp_path / "s.json").write_text(json.dumps({"url": "http://127.0.0.1:18600/mcp", "mode": "keys", "keys": {"file": "keys.json"}}))
    (tmp_path / "config.json").write_text(json.dumps({"backends": {"a": {
        "service": "s.json", "upstream": {"url": "http://x/mcp"}}}}))
    fronts, upstreams, dial_in = prepare(tmp_path / "config.json", None, False)
    assert [f.name for f in fronts] == ["a"] and len(upstreams) == 1 and dial_in is None


def test_sigterm_stops_every_front_end(tmp_path):
    service = Service()
    try:
        backends = {}
        ports = [free_port(), free_port()]
        (tmp_path / "secret").write_text("fixture-only")
        for name, port in zip(("one", "two"), ports):
            (tmp_path / f"{name}.json").write_text(json.dumps({
                "url": f"http://127.0.0.1:{port}/mcp",
                "mode": "crocodile", "crocodile": {"url": service.cp.url,
                          "client_id": f"fixture-{name}", "secret_file": "secret"}}))
            backends[name] = {"service": f"{name}.json", "upstream": {"url": f"http://127.0.0.1:{free_port()}/mcp"}}
        (tmp_path / "config.json").write_text(json.dumps({"backends": backends}))
        process = subprocess.Popen([sys.executable, "-m", "boring_mcp_ferry.server", "http", "--config",
                                    str(tmp_path / "config.json"), "--no-call-log"],
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        deadline = time.monotonic() + 20
        for port in ports:
            while True:
                try:
                    socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
                    break
                except OSError:
                    assert process.poll() is None, process.stdout.read()
                    assert time.monotonic() < deadline, "front ends did not start"
                    time.sleep(0.1)
        process.send_signal(signal.SIGTERM)
        try:
            process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            process.kill()
            pytest.fail("SIGTERM did not stop the ferry: " + process.stdout.read())
        for port in ports:
            with pytest.raises(OSError):
                socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
    finally:
        service.cp.close()


# --- a gateway: several backends behind four tools (DECISIONS S18) ----------------------------------

@asynccontextmanager
async def gateway_with(tmp_path, backend_url):
    service = Service()
    write_config(tmp_path, service, backend_url, name="gateway")
    (tmp_path / "guide.md").write_text("# Fixture guide\nLook before you switch.\n")
    (tmp_path / "config.json").write_text(json.dumps({
        "backends": {
            "fixture": {"upstream": {"url": backend_url}, "tools": {"deny": ["secret_tool"]},
                        "guide_file": "guide.md"},
            "down": {"upstream": {"url": f"http://127.0.0.1:{free_port()}/mcp"}}},
        "gateways": {"services": {"service": "gateway.json", "backends": ["fixture", "down"]}}}))
    (front,), upstreams, _ = prepare(tmp_path / "config.json", tmp_path / "state", True)
    service.app = front.app
    async with service:
        yield service, front
    for upstream in upstreams:
        await upstream.close()


def test_gateway_offers_four_tools_and_passes_calls_through(tmp_path):
    async def scenario():
        async with backend(free_port()) as url, gateway_with(tmp_path, url) as (svc, front):
            listed = await svc.client.post("/mcp", headers=mcp_headers("tools/list", token="meadow"),
                                           json={"jsonrpc": "2.0", "id": 1, "method": "tools/list",
                                                 "params": {"_meta": mcp_meta()}})
            tools = {t["name"]: t for t in listed.json()["result"]["tools"]}
            assert set(tools) == {"service_list", "service_describe", "service_read", "service_call"}
            assert len(json.dumps(list(tools.values()), ensure_ascii=False,
                                  separators=(",", ":"))) <= 2_159  # 1,459 + 700
            assert tools["service_read"]["annotations"]["readOnlyHint"] is True
            assert tools["service_call"]["annotations"]["readOnlyHint"] is False
            error, listing = await svc.result("service_list", {}, "meadow")
            assert not error and listing == {"services": [{"name": "fixture", "available": True},
                                                          {"name": "down", "available": False}]}
            error, described = await svc.result("service_describe", {"service": "fixture"}, "meadow")
            assert not error and described["service"] == "fixture"
            assert {t["name"]: t["read_only"] for t in described["tools"]} == {
                "look": True, "switch": False, "slow": True, "broken": True}  # secret_tool filtered
            assert described["instructions"] == "Fixture backend: look reads, switch changes."
            assert described["guide"].startswith("# Fixture guide")
            assert await svc.result("service_read", {"service": "fixture", "tool": "look",
                                                     "arguments": {"where": "garden"}}, "meadow") == (False, "seen garden")
            error, refused = await svc.result("service_read", {"service": "fixture", "tool": "switch",
                                                               "arguments": {"on": True}}, "pond")
            assert error and refused["code"] == "forbidden" and "service_call" in refused["message"]
            error, refused = await svc.result("service_call", {"service": "fixture", "tool": "switch",
                                                               "arguments": {"on": True}}, "meadow")
            assert error and refused["code"] == "forbidden"  # a reader cannot change through the gateway
            assert await svc.result("service_call", {"service": "fixture", "tool": "switch",
                                                     "arguments": {"on": True}}, "pond") == (False, "switched on")
            assert await svc.result("service_call", {"service": "fixture", "tool": "look",
                                                     "arguments": {"where": "x"}}, "meadow") == (False, "seen x")
            error, text = await svc.result("service_call", {"service": "fixture", "tool": "broken"}, "pond")
            assert error and "the backend's own error" in text  # its own error, unchanged
            for args, code in (({"service": "nope", "tool": "look"}, "not_found"),
                               ({"service": "fixture", "tool": "secret_tool"}, "not_found"),
                               ({"service": "fixture", "tool": "look", "extra": 1}, "invalid_request"),
                               ({"service": "fixture", "tool": "look", "arguments": "x"}, "invalid_request")):
                error, refused = await svc.result("service_call", args, "pond")
                assert error and refused["code"] == code, (args, refused)
            error, refused = await svc.result("service_describe", {"service": "down"}, "pond")
            assert error and refused["code"] == "unavailable"
        log = (tmp_path / "state" / "services-calls.jsonl").read_text()
        assert '"tool":"service_read"' in log.replace(" ", "") and "garden" not in log
    asyncio.run(scenario())


def test_gateway_configuration(tmp_path):
    base = {"upstream": {"url": "http://127.0.0.1:1/mcp"}}
    for config, message in (
            ({"backends": {"a": base}}, "neither a service of its own nor a gateway"),
            ({"backends": {"a": base}, "gateways": {"g": {"service": "g.json", "backends": ["b"]}}}, "no backend 'b'"),
            ({"backends": {"a": base}, "gateways": {"a": {"service": "g.json", "backends": ["a"]}}}, "not a backend"),
            ({"backends": {"a": base}, "gateways": {"g": {"service": "g.json", "backends": ["a", "a"]}}}, "each once")):
        (tmp_path / "config.json").write_text(json.dumps(config))
        with pytest.raises(ConfigError, match=message):
            read(tmp_path / "config.json")


def test_a_gateway_may_take_the_box_access_keys(tmp_path):
    """Copilot on a dev box: a loopback gateway with access keys only (no Crocodile)."""
    (tmp_path / "keys.json").write_text("{}")
    (tmp_path / "g.json").write_text(json.dumps({"url": "http://127.0.0.1:18600/mcp", "mode": "keys", "keys": {"file": "keys.json"}}))
    (tmp_path / "config.json").write_text(json.dumps({
        "backends": {"a": {"upstream": {"url": "http://127.0.0.1:1/mcp"}}},
        "gateways": {"g": {"service": "g.json", "backends": ["a"]}}}))
    fronts, upstreams, _ = prepare(tmp_path / "config.json", None, False)
    assert [f.name for f in fronts] == ["g"] and len(upstreams) == 1


def own_signin(tmp_path, name, port, pond=None):
    """A front end that signs its person in itself: Claude on the web, no Crocodile."""
    (tmp_path / "approval").write_text("fixture-approval-only-for-synthetic-tests")
    spec = {"url": f"http://127.0.0.1:{port}/mcp", "bind": "127.0.0.1", "port": port,
            "mode": "issuer", "issuer": {"database": f"{name}-issuer.db",
            "approval_secret_file": "approval", "subject": "robin", "role": "writer"}}
    if pond is not None:
        spec["pond"] = pond
    (tmp_path / f"{name}.json").write_text(json.dumps(spec))
    return f"{name}.json"


def signin_and_challenge(front, port):
    """The front end's own sign-in metadata, and its answer to a call without a token."""
    async def look():
        import httpx2
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=front.app),
                                      base_url=f"http://127.0.0.1:{port}") as client:
            metadata = await client.get("/.well-known/oauth-authorization-server")
            unsigned = await client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            return metadata, unsigned
    return asyncio.run(look())


@pytest.mark.parametrize("kind", ["backend", "gateway"])
def test_a_front_end_may_sign_its_person_in_itself(tmp_path, kind):
    """Without a Pond: a backend's own front end, or a gateway over several, with its own sign-in."""
    service = own_signin(tmp_path, "door", 18601)
    upstream = {"upstream": {"url": "http://127.0.0.1:1/mcp"}}
    config = ({"backends": {"a": {**upstream, "service": service}}} if kind == "backend" else
              {"backends": {"a": upstream, "b": upstream}, "gateways": {"g": {"service": service, "backends": ["a", "b"]}}})
    (tmp_path / "config.json").write_text(json.dumps(config))
    fronts, _, _ = prepare(tmp_path / "config.json", None, False)
    assert len(fronts) == 1 and fronts[0].config.issuer is not None and fronts[0].config.watchdog is None
    metadata, unsigned = signin_and_challenge(fronts[0], 18601)
    assert metadata.status_code == 200 and metadata.json()["issuer"].startswith("http://127.0.0.1:18601")
    assert unsigned.status_code == 401


@pytest.mark.parametrize("kind", ["backend", "gateway"])
def test_own_signin_and_pond_registration_exclude_each_other(tmp_path, kind):
    service = Service()
    try:
        write_config(tmp_path, service, "http://127.0.0.1:1/mcp")
        pond = {"url": service.cp.url, "client_id": "fixture", "secret_file": "secret"}
        door = own_signin(tmp_path, "door", 18601, pond=pond)
        config = json.loads((tmp_path / "config.json").read_text())
        if kind == "backend":
            config["backends"]["fixture"]["service"] = door
        else:
            config["gateways"] = {"g": {"service": door, "backends": ["fixture"]}}
        (tmp_path / "config.json").write_text(json.dumps(config))
        with pytest.raises(ConfigError, match="pond is replaced by mode=crocodile"):
            prepare(tmp_path / "config.json", None, False)
    finally:
        service.cp.close()


def test_a_front_end_without_a_pond_keeps_its_backend_state_to_itself(tmp_path):
    """The heartbeat answer (503 while the backend is down) comes before the token check: only a
    front end that registers with a Pond gives it."""
    async def scenario():
        door = own_signin(tmp_path, "door", 18601)
        (tmp_path / "config.json").write_text(json.dumps({"backends": {"one": {
            "service": door, "upstream": {"url": f"http://127.0.0.1:{free_port()}/mcp"}}}}))
        (front,), upstreams, _ = prepare(tmp_path / "config.json", None, False)
        try:
            async with Service(front.app, "http://127.0.0.1:18601/mcp") as svc:
                response = await discover_request(svc)
                assert response.status_code != 503 and "not reachable" not in response.text
        finally:
            for upstream in upstreams:
                await upstream.close()
    asyncio.run(scenario())


def test_a_pond_and_a_person_reach_one_backend_through_two_front_ends(tmp_path):
    """The backend's own front end in Crocodile mode, and a gateway with its own
    sign-in for a person's client carrying the same backend: both at once, one upstream."""
    service = Service()
    try:
        write_config(tmp_path, service, "http://127.0.0.1:1/mcp")
        config = json.loads((tmp_path / "config.json").read_text())
        config["gateways"] = {"tools": {"service": own_signin(tmp_path, "tools", 18601), "backends": ["fixture"]}}
        (tmp_path / "config.json").write_text(json.dumps(config))
        fronts, upstreams, _ = prepare(tmp_path / "config.json", None, False)
        assert [f.name for f in fronts] == ["fixture", "tools"] and len(upstreams) == 1
        pond_front, person = fronts
        assert pond_front.config.watchdog is not None and pond_front.config.issuer is None
        assert person.config.issuer is not None and person.config.watchdog is None
    finally:
        service.cp.close()
def test_a_missing_guide_leaves_the_guide_out_and_the_gateway_up(tmp_path, caplog):
    base = {"upstream": {"url": "http://127.0.0.1:1/mcp"}}
    (tmp_path / "config.json").write_text(json.dumps({"backends": {"a": {**base, "guide_file": "missing.md"}},
                                                      "gateways": {"g": {"service": "g.json", "backends": ["a"]}}}))
    ferry = read(tmp_path / "config.json")
    assert ferry.backends[0].guide is None and "guide_file cannot be read" in caplog.text


def test_no_path_with_a_trailing_slash_is_redirected(tmp_path):
    """Attack F-D1: behind a proxy Starlette's slash redirect would send callers to http:// and
    to whatever Host they named. Every front end answers any path ending in "/" (other than "/")
    with 404: the MCP path and the sign-in routes of a front end that is its own issuer alike,
    and a backend's HealthGate before it looks at the backend."""
    import asyncio as _asyncio
    from boring_mcp_ferry.ferry import ArrivalGate, HealthGate
    from boring_mcp_ferry.server import prepare

    port = free_port()
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"backends": {"fixture": {"service": own_signin(tmp_path, "door", port),
                                                         "upstream": {"url": "http://127.0.0.1:9/mcp"}}}}))
    fronts, upstreams, _ = prepare(path, None, False)

    async def answer(app, target, headers=()):
        sent = []

        async def receive():
            return {"type": "http.request", "body": b"{}", "more_body": False}

        async def send(message):
            sent.append(message)

        scope = {"type": "http", "method": "POST", "path": target, "raw_path": target.encode(),
                 "query_string": b"", "headers": [(b"host", b"evil.example"), *headers], "scheme": "http",
                 "server": ("127.0.0.1", port), "client": ("127.0.0.1", 1), "root_path": ""}
        await app(scope, receive, send)
        return sent[0]["status"], dict(sent[0]["headers"])

    class NotAsked:
        backend = None

        async def healthy(self):
            raise AssertionError("a slashed path must not reach the health check")

    async def scenario():
        for target in ("/mcp/", "/mcp//", "/authorize/", "/token/", "/approve/",
                       "/.well-known/oauth-authorization-server/"):
            status, headers = await answer(fronts[0].app, target)
            assert (target, status) == (target, 404) and b"location" not in headers
        seen = []

        async def inner(scope, receive, send):
            seen.append(scope["path"])
            await send({"type": "http.response.start", "status": 204, "headers": []})
            await send({"type": "http.response.body", "body": b""})

        for target in ("/mcp", "/", "/.well-known/oauth-protected-resource/mcp"):
            assert (await answer(ArrivalGate(inner), target))[0] == 204
        assert seen == ["/mcp", "/", "/.well-known/oauth-protected-resource/mcp"]
        from boring_service_kit.pond import MODERN_PROTOCOL_VERSIONS
        discover = [(b"mcp-method", b"server/discover"),
                    (b"mcp-protocol-version", sorted(MODERN_PROTOCOL_VERSIONS)[-1].encode())]
        assert (await answer(HealthGate(inner, NotAsked()), "/mcp/", discover))[0] == 404
        for upstream in upstreams:
            await upstream.close()

    _asyncio.run(scenario())
