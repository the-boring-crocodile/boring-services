"""Ferry and Tender talking to two protocol eras of real stdio processes."""
import asyncio
import json
import socket
import sys
from pathlib import Path

import pytest

from boring_mcp_ferry import ferry
from boring_service_kit.outcomes import Failed, Refused
from test_device import agent, config_file
from test_dial_in import endpoint, wait_health
from test_ferry import free_port

FIXTURE = Path(__file__).parent / "fixtures" / "tender_stdio.py"


def config(tmp_path, url, era):
    path = config_file(tmp_path, url, "http://127.0.0.1:9/mcp")
    cwd = tmp_path / "with spaces"
    cwd.mkdir()
    secret = tmp_path / "value"
    secret.write_text("file-backed fixture\n")
    secret.chmod(0o600)
    data = json.loads(path.read_text())
    data["backends"]["fixture"] = {"command": sys.executable, "args": [str(FIXTURE), era], "cwd": cwd.name,
                                   "env": {"FIXTURE_VALUE": secret.name}}
    path.write_text(json.dumps(data))
    return path


async def listening(port, yes):
    while True:
        with socket.socket() as sock:
            sock.settimeout(0.1)
            if (sock.connect_ex(("127.0.0.1", port)) == 0) == yes:
                return
        await asyncio.sleep(0.025)


@pytest.mark.parametrize("era", ["legacy", "modern"])
@pytest.mark.parametrize("keep_warm", [False, True])
def test_local_stdio_session_and_cancel(tmp_path, monkeypatch, era, keep_warm):
    async def scenario():
        roles = []
        monkeypatch.setattr(ferry, "require", roles.append)
        async with asyncio.timeout(20), endpoint(tmp_path, timeout=8, keep_warm=keep_warm) as (url, upstream):
            async with agent(config(tmp_path, url, era)):
                await wait_health(upstream, True)
                carried = ferry.Carried(upstream.backend, upstream, None)
                names, _ = await carried.listing(None)
                assert set(names) == {"probe", "execute_python"}
                assert names["probe"].annotations.read_only_hint is True
                assert names["execute_python"].annotations is None
                with pytest.raises(Refused) as denied:
                    await carried.call("execute_python", {}, None, read_only_only=True)
                assert denied.value.code == "forbidden"
                await carried.call("execute_python", {}, None)
                first, second = await asyncio.gather(
                    carried.call("probe", {"mode": "slow"}, None),
                    carried.call("probe", {}, None),
                )
                one, two = (json.loads(result.content[0].text) for result in (first, second))
                assert (one["pid"] == two["pid"]) is keep_warm
                assert (one["listings"] > 0) is keep_warm
                assert Path(one["cwd"]).name == "with spaces"
                assert one["fixture"] == "file-backed fixture" and roles == ["writer", "reader", "reader"]

                port = free_port()
                async with asyncio.TaskGroup() as tasks:
                    pending = tasks.create_task(carried.call("probe", {"mode": "wait", "port": port}, None))
                    await listening(port, True)
                    if keep_warm:
                        waiting = tasks.create_task(carried.call("probe", {}, None))
                        await asyncio.sleep(0)
                        waiting.cancel()
                        with pytest.raises(asyncio.CancelledError):
                            await waiting
                        assert not pending.done()
                    pending.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await pending
                    await listening(port, False)
                assert await upstream.healthy()
                subsequent = await carried.call("probe", {}, None)
                assert json.loads(subsequent.content[0].text)["pid"] != two["pid"]
    asyncio.run(scenario())


@pytest.mark.parametrize("keep_warm", [False, True])
def test_stdio_crash_leaves_line_up_and_next_call_starts_cleanly(tmp_path, keep_warm):
    async def scenario():
        async with asyncio.timeout(20), endpoint(tmp_path, timeout=8, keep_warm=keep_warm) as (url, upstream):
            async with agent(config(tmp_path, url, "modern")):
                await wait_health(upstream, True)
                line = upstream.source()
                with pytest.raises(Failed) as crashed:
                    await upstream.call("probe", {"mode": "crash"}, None)
                assert crashed.value.code == "unavailable"
                assert crashed.value.as_data()["effects"] == "unknown"
                await asyncio.sleep(1.1)
                result = await upstream.call("probe", {}, None)
                assert json.loads(result.content[0].text)["pid"] > 0
                assert upstream.source() is line
    asyncio.run(scenario())


@pytest.mark.parametrize("keep_warm", [False, True])
def test_stdio_process_tree_ends_on_connection_loss(tmp_path, keep_warm):
    async def scenario():
        async with asyncio.timeout(20), endpoint(tmp_path, timeout=8, keep_warm=keep_warm) as (url, upstream):
            async with agent(config(tmp_path, url, "modern"), min_delay=0.04, max_delay=0.06):
                await wait_health(upstream, True)
                line = upstream.source()
                port = free_port()

                async def interrupted():
                    with pytest.raises(Failed) as outcome:
                        await upstream.call("probe", {"mode": "wait", "port": port}, None)
                    assert outcome.value.code == "unavailable"

                async with asyncio.TaskGroup() as tasks:
                    tasks.create_task(interrupted())
                    await listening(port, True)
                    line.close("fixture disconnect")
                    await listening(port, False)
                while upstream.source() in (None, line):
                    await asyncio.sleep(0.025)
                answer = await upstream.call("probe", {}, None)
                assert json.loads(answer.content[0].text)["pid"] > 0
    asyncio.run(scenario())
