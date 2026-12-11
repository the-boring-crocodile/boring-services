"""Read-only tool listing cannot report unknown mutation effects."""
import asyncio
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from boring_mcp_ferry import ferry
from boring_service_kit.outcomes import Refused
from test_ferry import load_backend


@pytest.mark.parametrize("kind", ["tool-count", "page-count", "listing-timeout"])
def test_listing_refuses_known_no_call_outcomes(monkeypatch, kind):
    async def scenario():
        upstream = ferry.Upstream(load_backend("http://backend.invalid/mcp"))
        client = SimpleNamespace(instructions="", call_tool=AsyncMock())
        if kind == "tool-count":
            monkeypatch.setattr(ferry, "MAX_TOOLS", 1)
            client.list_tools = AsyncMock(return_value=SimpleNamespace(tools=[object(),object()], next_cursor=None))
            expected = "limit"
        elif kind == "page-count":
            monkeypatch.setattr(ferry, "MAX_TOOL_PAGES", 2)
            client.list_tools = AsyncMock(return_value=SimpleNamespace(tools=[], next_cursor="again"))
            expected = "limit"
        else:
            monkeypatch.setattr(ferry, "FETCH_CAP_SECONDS", 0.01)
            async def stalled(*args, **kwargs):
                await asyncio.Event().wait()
            client.list_tools = AsyncMock(side_effect=stalled)
            expected = "timeout"
        @asynccontextmanager
        async def connection():
            yield client
        monkeypatch.setattr(upstream, "_client", connection)
        carried = ferry.Carried(upstream.backend, upstream, call_limit=None)
        try:
            with pytest.raises(Refused) as direct:
                await carried._capped_refresh()
            assert direct.value.code == expected
            client.list_tools.reset_mock()
            with pytest.raises(Refused) as outcome:
                await carried.listed(None)
            assert outcome.value.code == expected
            assert outcome.value.as_data()["status"] == "refused"
            client.call_tool.assert_not_awaited()
            assert client.list_tools.await_count == (2 if kind == "page-count" else 1)
        finally:
            await upstream.close()
    asyncio.run(scenario())


def test_a_call_whose_time_runs_out_while_the_tool_list_loads_is_refused_timeout(monkeypatch):
    """The shared tool-list fetch has more time than this caller has left. The caller's
    wait ends first: refused `timeout` (nothing sent), not `unavailable`."""
    async def scenario():
        upstream = ferry.Upstream(load_backend("http://backend.invalid/mcp"))
        listing_started = asyncio.Event()

        async def slow(*args, **kwargs):
            listing_started.set()
            await asyncio.sleep(5)

        client = SimpleNamespace(instructions="", call_tool=AsyncMock(), list_tools=AsyncMock(side_effect=slow))

        @asynccontextmanager
        async def connection():
            yield client
        monkeypatch.setattr(upstream, "_client", connection)
        carried = ferry.Carried(upstream.backend, upstream, call_limit=10)
        try:
            deadline = time.monotonic() + 0.2
            with pytest.raises(Refused) as outcome:
                await carried.call("look", {}, deadline)
            assert listing_started.is_set()
            assert outcome.value.code == "timeout", outcome.value.as_data()
            assert outcome.value.as_data()["status"] == "refused"
            assert "nothing was sent" in str(outcome.value)
            client.call_tool.assert_not_awaited()
        finally:
            await upstream.close()
    asyncio.run(scenario())
