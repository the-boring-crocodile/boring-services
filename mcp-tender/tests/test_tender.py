import asyncio
import json
import logging
from pathlib import Path
from types import SimpleNamespace

import httpx2
import pytest
from mcp_types import JSONRPCRequest, JSONRPCResponse
from websockets.exceptions import ConnectionClosed

from boring_mcp_tender import agent, http
from boring_mcp_tender.config import ConfigError, HttpBackend, Stdio, read
from boring_mcp_tender.http import open_http
from boring_mcp_tender.status import Status, read_status
from boring_mcp_tender.wire import Inbox, QueueBudget


def fixture(tmp_path, config):
    path = tmp_path / "tender.json"
    token = tmp_path / "token"
    token.write_text("fake-token\n")
    token.chmod(0o600)
    path.write_text(json.dumps({"ferry_url": "ws://localhost/line", "token_file": token.name,
                                "backends": {"fixture": config}}))
    return path


def test_existing_http_configuration(tmp_path):
    config = read(fixture(tmp_path, {"url": "http://127.0.0.1:8080/mcp"}))
    assert config.backends["fixture"].headers == {}
    assert config.backends["fixture"].url == "http://127.0.0.1:8080/mcp"
    assert config.token not in repr(config)


def test_backend_credentials_stay_with_each_name(tmp_path):
    url = "http://localhost/mcp"
    path = fixture(tmp_path, {"url": url, "headers_file": "headers.json"})
    data = json.loads(path.read_text())
    data["backends"]["plain"] = {"url": url}
    path.write_text(json.dumps(data))
    headers = tmp_path / "headers.json"
    headers.write_text('{"Authorization":"Bearer fixture-secret"}', encoding="utf-8-sig")
    headers.chmod(0o600)
    config = read(path)
    assert config.backends["fixture"].headers == {"Authorization": "Bearer fixture-secret"}
    assert config.backends["plain"].headers == {}
    assert "fixture-secret" not in repr(config)


@pytest.mark.parametrize("payload", [
    b"bad-json", b"[]", b'{"Authorization":12}', b'{"Authorization":"a","authorization":"b"}',
    b'{"Host":"elsewhere"}', b'{"mCp-Name":"other"}', b'{"X-Key":"first\\nsecond"}',
])
def test_bad_header_file_is_refused(tmp_path, payload):
    path = fixture(tmp_path, {"url": "http://localhost/mcp", "headers_file": "headers.json"})
    headers = tmp_path / "headers.json"
    headers.write_bytes(payload)
    headers.chmod(0o600)
    with pytest.raises(ConfigError, match=r"backends\.fixture\.headers_file"):
        read(path)


def test_stdio_config_resolves_paths_relative_to_the_file(tmp_path):
    config = read(fixture(tmp_path, {"command": "./tools/server", "args": ["one argument"], "cwd": "work",
                                     "env": {"MY_TOKEN": "secrets/token"}}))
    backend = config.backends["fixture"]
    assert isinstance(backend, Stdio)
    assert Path(backend.command) == tmp_path / "tools/server"
    assert backend.args == ("one argument",) and backend.cwd == tmp_path / "work"
    assert backend.env_files == {"MY_TOKEN": tmp_path / "secrets/token"}


@pytest.mark.parametrize("spec", [
    {"url": "https://example.test/mcp"}, {"command": ["server"]}, {"command": "server", "args": "word"},
    {"command": "server", "env": {"S=BAD": "file"}}, {"command": "server", "env": {"SECRET": {"inline": "bad"}}},
    {"command": "server", "url": "http://127.0.0.1/mcp"}, {"command": "server", "cwd": "\u0000"},
])
def test_bad_backend_config_is_refused(tmp_path, spec):
    with pytest.raises(ConfigError):
        read(fixture(tmp_path, spec))


def test_status_distinguishes_connection_and_backend(tmp_path):
    path = tmp_path / "tender.json"
    status = Status(["fixture"], path)
    assert read_status(path) == {"state": "unavailable"}
    status.connection(True)
    assert read_status(path)["backends"] == {"fixture": "unchecked"}
    status.answered("fixture")
    assert read_status(path)["backends"] == {"fixture": "answered"}
    status.failed("fixture", stdio=True)
    assert status.cooling("fixture")
    assert read_status(path)["backends"] == {"fixture": "failed"}
    status.connection(False)
    assert read_status(path)["connected"] is False


@pytest.mark.parametrize(("elapsed", "logged"), [(0.25, False), (2.1, True)])
def test_tender_logs_only_slow_local_tool_replies(elapsed, logged, monkeypatch, caplog):
    ticks = iter([10.0, 10.0 + elapsed])
    monkeypatch.setattr(agent, "monotonic", lambda: next(ticks))
    caplog.set_level(logging.INFO, logger=agent.__name__)

    async def scenario():
        async def send(_message):
            pass

        line = agent._DeviceLine(SimpleNamespace(send=send), {}, Status(["fixture"]))
        transport = SimpleNamespace(send=send)
        inbox = Inbox(QueueBudget())
        request = JSONRPCRequest(jsonrpc="2.0", id=1, method="tools/call",
                                 params={"name": "test-tool", "arguments": {"fixture": "request-payload"}})
        inbox.put((request, None), 100)
        inbox.finish()
        relay = agent._Relay("fixture", inbox)
        await relay.forward(transport)
        await line._return(2, relay, transport, JSONRPCResponse(jsonrpc="2.0", id=1,
                                                               result={"fixture": "response-payload"}))

    asyncio.run(scenario())
    expected = "Local backend fixture took 2.10 s to answer a tool call"
    assert (expected in caplog.messages) is logged
    assert "request-payload" not in caplog.text and "response-payload" not in caplog.text


def test_http_session_keeps_its_own_cookie(monkeypatch, caplog):
    client = httpx2.AsyncClient
    requests = []

    async def handler(request):
        port = request.url.port
        cookie = request.headers.get("Cookie")
        requests.append((port, cookie))
        return httpx2.Response(200, headers={"Set-Cookie": f"preference=fixture-{port}; Path=/"})

    monkeypatch.setattr(httpx2, "AsyncClient",
                        lambda **kw: client(**kw, transport=httpx2.MockTransport(handler)))

    async def scenario():
        async with (open_http(HttpBackend("http://localhost:8201/mcp")) as (first, _),
                    open_http(HttpBackend("http://localhost:8202/mcp")) as (second, _)):
            for session in (first, second, first, second):
                async with session._request("GET", session._headers()) as response:
                    assert response.status_code == 200
        assert first.client.is_closed and second.client.is_closed

    asyncio.run(scenario())
    assert requests == [(8201, None), (8202, None),
                        (8201, "preference=fixture-8201"), (8202, "preference=fixture-8202")]
    assert "preference=fixture" not in caplog.text


@pytest.mark.parametrize(("deadline", "redirect_delay", "paths", "status"), [
    (100.0, 0, [], "refused"),
    (101.0, 0.25, ["/mcp", "/canonical"], "ok"),
    (101.0, 1.25, ["/mcp"], "failed"),
])
def test_local_dispatch_deadline(monkeypatch, deadline, redirect_delay, paths, status):
    now = 100.0
    sent = []
    replies = []
    monkeypatch.setattr(http, "monotonic", lambda: now)

    async def handler(request):
        nonlocal now
        sent.append((request.url.path, int(request.headers["pond-budget-ms"])))
        if request.url.path == "/mcp":
            now += redirect_delay
            return httpx2.Response(307, headers={"Location": "/canonical"})
        return httpx2.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {"content": []}})

    async def collect(response):
        replies.append(response.result)

    async def scenario():
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as client:
            session = http.HttpSession(client, HttpBackend("http://localhost/mcp"), None, SimpleNamespace(send=collect))
            read = JSONRPCRequest(jsonrpc="2.0", id=1, method="tools/call", params={"name": "read"})
            assert await session._reply(read, session._headers(read), deadline)

    asyncio.run(scenario())
    assert [path for path, _ in sent] == paths
    assert len(replies) == 1
    if status == "ok":
        assert replies == [{"content": []}]
        assert [budget for _, budget in sent] == [1000, 750]
    else:
        outcome = replies[0]["structuredContent"]
        assert replies[0]["isError"] and outcome["status"] == status
        if status == "refused":
            assert outcome["code"] == "not_admitted"
        else:
            assert outcome["code"] == "timeout" and outcome["effects"] == "unknown"


def test_closed_line_does_not_put_a_healthy_stdio_backend_in_cooldown(monkeypatch):
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def open_backend(backend, name):
        async def messages():
            yield JSONRPCResponse(jsonrpc="2.0", id=1, result={})
        yield SimpleNamespace(), messages()

    async def send(_message):
        raise ConnectionClosed(None, None)

    async def scenario():
        status = Status(["fixture"])
        backend = Stdio("fixture", (), Path("."), {})
        line = agent._DeviceLine(SimpleNamespace(send=send), {"fixture": backend}, status)
        relay = agent._Relay("fixture", Inbox(QueueBudget()))
        relay.pending[1] = ("ping", 0.0)
        line.streams[2] = relay
        await line._relay(2, relay, backend)
        assert not status.cooling("fixture")
        assert status.backends["fixture"] == "answered" and not line.streams

    monkeypatch.setattr(agent, "open_backend", open_backend)
    asyncio.run(scenario())
