"""The device wire, with a real MCP Client and in-process backend behind it."""
import asyncio
import json
from contextlib import AsyncExitStack, asynccontextmanager

import anyio
import pytest
from mcp.client import Client
from mcp.client._memory import InMemoryTransport
from mcp.shared.exceptions import MCPError
from mcp.shared.message import SessionMessage
from mcp.types.jsonrpc import CONNECTION_CLOSED, JSONRPCRequest, jsonrpc_message_adapter

from boring_mcp_ferry import line as line_module
from boring_mcp_ferry.line import MAX_FRAME, MAX_STREAMS, QUEUE_SIZE, FrameError, Line, decode_frame, encode_frame
from boring_service_kit.outcomes import Refused
from test_ferry import backend_server


class Wire:
    def __init__(self):
        self.to_device = asyncio.Queue()
        self.to_ferry = asyncio.Queue()

    async def sent(self):
        return decode_frame(await self.to_device.get())

    async def device_sends(self, stream, **frame):
        await self.to_ferry.put(encode_frame({"stream": stream, **frame}))

    @asynccontextmanager
    async def connected(self, *, send=None, receive=None, **options):
        line = Line(send or self.to_device.put, receive or self.to_ferry.get, **options)
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(line.run)
            try:
                yield line
            finally:
                line.close("test finished")


class Device:
    """Just a test relay: one SDK in-memory server transport per wire stream."""

    def __init__(self, wire, *, hold_calls=2):
        self.wire = wire
        self.hold_calls = hold_calls
        self.calls = []
        self.first_call = asyncio.Event()
        self.both_calls = asyncio.Event()
        self.ended = asyncio.Queue()

    async def run(self):
        streams = {}
        async with anyio.create_task_group() as tasks:
            while True:
                frame = await self.wire.sent()
                number = frame["stream"]
                if "open" in frame:
                    assert frame["open"] == "fixture"
                    streams[number] = asyncio.Queue()
                    tasks.start_soon(self.serve, number, streams[number])
                elif "end" in frame:
                    await streams.pop(number).put(None)
                    await self.ended.put(number)
                else:
                    message = frame["message"]
                    if message.get("method") == "tools/call":
                        self.calls.append((number, message["id"]))
                        self.first_call.set()
                        if len(self.calls) >= self.hold_calls:
                            self.both_calls.set()
                    await streams[number].put(message)

    async def serve(self, number, inbox):
        async with InMemoryTransport(backend_server()) as (read, write):
            async with anyio.create_task_group() as tasks:
                async def replies():
                    async for reply in read:
                        assert isinstance(reply, SessionMessage)
                        await self.wire.device_sends(number, message=reply.message.model_dump(
                            mode="json", by_alias=True, exclude_none=True))

                tasks.start_soon(replies)
                while (message := await inbox.get()) is not None:
                    if message.get("method") == "tools/call":
                        await self.both_calls.wait()
                    await write.send(SessionMessage(jsonrpc_message_adapter.validate_python(message)))
                await write.aclose()


async def request(writer, request_id=7):
    await writer.send(SessionMessage(JSONRPCRequest(jsonrpc="2.0", id=request_id, method="tools/list")))


def response(request_id=7):
    return {"jsonrpc": "2.0", "id": request_id, "result": {}}


def notification(method="notifications/progress"):
    params = ({"level": "info", "data": "fixture log"} if method == "notifications/message"
              else {"progressToken": 7, "progress": 1})
    return {"jsonrpc": "2.0", "method": method, "params": params}


@pytest.mark.parametrize("mode", ["auto", "legacy"])
def test_sdk_lists_and_calls_on_independent_streams(mode):
    async def scenario():
        wire = Wire()
        device = Device(wire)
        async with asyncio.timeout(3), wire.connected() as line, anyio.create_task_group() as tasks:
            tasks.start_soon(device.run)

            async def call(where):
                async with Client(line.transport("fixture"), mode=mode, cache=None) as client:
                    listed = await client.list_tools()
                    assert {tool.name for tool in listed.tools} >= {"look", "switch"}
                    result = await client.call_tool("look", {"where": where})
                    assert not result.is_error
                    assert result.content[0].text == f"seen {where}"

            async with anyio.create_task_group() as callers:
                callers.start_soon(call, "garden")
                callers.start_soon(call, "shed")
            assert {await device.ended.get(), await device.ended.get()} == {2, 4}
            assert {number for number, _ in device.calls} == {2, 4}
            assert device.calls[0][1] == device.calls[1][1]  # the same ID on two simultaneous streams
            assert not line.closed
            tasks.cancel_scope.cancel()

    asyncio.run(scenario())


@pytest.mark.parametrize("bad,reason", [
    ({"stream": 2, "message": {**notification(), "id": 7}}, "device request"),
    ({"stream": 2, "message": response(8)}, "unexpected response id"),
    ({"stream": 2, "message": response("7")}, "unexpected response id"),
    ({"stream": 2, "message": notification("notifications/tools/list_changed")}, "device notification"),
    ({"stream": 2, "message": {**response(), "error": {"code": -32603, "message": "error"}}},
     "invalid JSON-RPC message"),
    ({"stream": 2, "message": response(True)}, "invalid JSON-RPC message"),
    ({"stream": 2, "message": {**response(), "jsonrpc": "1.0"}}, "invalid JSON-RPC message"),
    ({"stream": 2, "message": {**notification(), "params": None}}, "invalid JSON-RPC message"),
    ({"stream": 2, "message": {}}, "invalid JSON-RPC message"),
    ({"stream": 6, "message": response()}, "unopened stream"),
    ({"stream": 2, "open": "fixture"}, "device open"),
    ({"stream": 2, "end": 1}, "invalid frame"),
    ({"stream": 2, "end": True, "message": response()}, "invalid frame"),
    ({"stream": 2, "message": [response()]}, "invalid frame"),
    ('{"stream": 2, "end": true, "end": true}', "invalid JSON"),
    ('{"stream": 2, "message": {"result": NaN}}', "invalid JSON"),
    ("{", "invalid JSON"),
    (b'{"stream":2,"end":true}', "expected text frame"),
    ("é" * (MAX_FRAME // 2 + 1), "frame too large"),
])
def test_bad_device_frame_closes_line_and_all_streams(bad, reason):
    async def scenario():
        wire = Wire()
        async with asyncio.timeout(3), wire.connected() as line:
            async with line.transport("fixture") as (reader, writer), line.transport("fixture") as (other, _):
                await request(writer)
                await wire.to_ferry.put(json.dumps(bad) if isinstance(bad, dict) else bad)
                with pytest.raises(anyio.EndOfStream):
                    await reader.receive()
                with pytest.raises(anyio.EndOfStream):
                    await other.receive()
                assert line.closed and line.close_reason == reason
                with pytest.raises(anyio.ClosedResourceError):
                    await request(writer)
            with pytest.raises(Refused) as caught:
                async with line.transport("fixture"):
                    pytest.fail("closed line opened a stream")
            assert caught.value.code == "unavailable"
            assert wire.to_device.qsize() == 3  # two opens and the request, no ends after line close

    asyncio.run(scenario())


@pytest.mark.parametrize("method,params", [
    ("progress", {}),
    ("progress", {"progress_token": 7, "progress": 1}),
    ("progress", {"progressToken": True, "progress": 1}),
    ("progress", {"progressToken": 7}),
    ("progress", {"progressToken": 7, "progress": "1"}),
    ("progress", {"progressToken": 7, "progress": False}),
    ("progress", {"progressToken": 7, "progress": 1, "total": "2"}),
    ("progress", {"progressToken": 7, "progress": 1, "total": None}),
    ("progress", {"progressToken": 7, "progress": 1, "message": 2}),
    ("message", {"data": "fixture"}),
    ("message", {"level": "info"}),
    ("message", {"level": "trace", "data": "fixture"}),
])
def test_invalid_notification_params_close_line(method, params):
    async def scenario():
        wire = Wire()
        async with asyncio.timeout(3), wire.connected() as line:
            async with line.transport("fixture") as (reader, _), line.transport("other") as (other, _):
                await wire.device_sends(2, message={**notification(f"notifications/{method}"), "params": params})
                with pytest.raises(anyio.EndOfStream):
                    await reader.receive()
                with pytest.raises(anyio.EndOfStream):
                    await other.receive()
                assert line.close_reason == "invalid notification params"

    asyncio.run(scenario())


def test_notification_size_cap_counts_utf8_and_accepts_exact_limit():
    async def scenario():
        wire = Wire()
        msg = notification("notifications/message")
        msg["params"]["data"] = ""
        room = (64 << 10) - len(encode_frame({"stream": 2, "message": msg}))
        msg["params"]["data"] = "é" * (room // 2) + "x" * (room % 2)
        async with asyncio.timeout(3), wire.connected() as line, line.transport("fixture") as (reader, _):
            await wire.device_sends(2, message=msg)
            assert (await reader.receive()).message.params["data"] == msg["params"]["data"]
            msg["params"]["data"] += "x"
            await wire.device_sends(2, message=msg)
            with pytest.raises(anyio.EndOfStream):
                await reader.receive()
            assert line.close_reason == "notification frame too large"

    asyncio.run(scenario())


def test_late_frame_cap(monkeypatch):
    monkeypatch.setattr(line_module, "MAX_LATE_FRAMES", 2, raising=False)

    async def scenario():
        wire = Wire()
        async with asyncio.timeout(3), wire.connected() as line:
            async with line.transport("fixture") as (reader, _), line.transport("other") as (other, _):
                await wire.device_sends(2, end=True)
                for _ in range(2):
                    await wire.device_sends(2, end=True)
                await wire.device_sends(4, message=notification())
                assert (await other.receive()).message.method == "notifications/progress"
                assert not line.closed and line.late_frames == 2
                await wire.device_sends(2, end=True)
                with pytest.raises(anyio.EndOfStream):
                    await other.receive()
                with pytest.raises(anyio.EndOfStream):
                    await reader.receive()
                assert line.close_reason == "too many late frames"

    asyncio.run(scenario())


def test_response_id_is_consumed_once_and_errors_are_replies():
    async def scenario():
        wire = Wire()
        error = {"jsonrpc": "2.0", "id": "string-id", "error": {"code": -32603, "message": "fixture"}}
        async with asyncio.timeout(3), wire.connected() as line:
            async with line.transport("fixture") as (reader, writer), line.transport("other") as (other, _):
                await request(writer, "string-id")
                await wire.device_sends(2, message=error)
                assert (await reader.receive()).message.error.code == -32603
                await wire.device_sends(2, message=error)
                with pytest.raises(anyio.EndOfStream):
                    await reader.receive()
                with pytest.raises(anyio.EndOfStream):
                    await other.receive()
                assert line.closed and line.close_reason == "unexpected response id"

    asyncio.run(scenario())


def test_end_preserves_queued_reply_and_drops_late_frames():
    async def scenario():
        wire = Wire()
        async with asyncio.timeout(3), wire.connected() as line:
            async with line.transport("fixture") as (reader, writer), line.transport("other") as (other, _):
                await request(writer)
                await wire.device_sends(2, message=response())
                await wire.device_sends(2, end=True)
                await wire.device_sends(2, message=response())
                await wire.device_sends(2, end=True)
                await wire.device_sends(4, message=notification("notifications/message"))
                assert (await other.receive()).message.method == "notifications/message"
                assert (await reader.receive()).message.id == 7
                with pytest.raises(anyio.EndOfStream):
                    await reader.receive()
                assert not line.closed and line.late_frames == 2
            assert await wire.sent() == {"stream": 2, "open": "fixture"}
            assert await wire.sent() == {"stream": 4, "open": "other"}
            assert (await wire.sent())["message"]["id"] == 7
            assert await wire.sent() == {"stream": 4, "end": True}  # do not echo device end on 2
            async with line.transport("another"):
                assert await wire.sent() == {"stream": 6, "open": "another"}
            assert await wire.sent() == {"stream": 6, "end": True}

    asyncio.run(scenario())


def test_full_queue_ends_only_its_stream():
    async def scenario():
        wire = Wire()
        async with asyncio.timeout(3), wire.connected() as line:
            async with line.transport("fixture") as (reader, _), line.transport("other") as (other, writer):
                assert (await wire.sent())["stream"] == 2
                assert (await wire.sent())["stream"] == 4
                for _ in range(QUEUE_SIZE + 2):
                    await wire.device_sends(2, message=notification())
                assert await wire.sent() == {"stream": 2, "end": True}
                await request(writer)
                await wire.device_sends(4, message=response())
                assert (await other.receive()).message.id == 7
                drained = [item async for item in reader]
                assert len(drained) == QUEUE_SIZE
                assert all(item.message.method == "notifications/progress" for item in drained)
                assert not line.closed and line.overflows == 1 and line.late_frames == 1

    asyncio.run(scenario())


def test_byte_bound_ends_only_its_stream_and_receive_keeps_running(monkeypatch):
    msg = notification("notifications/message")
    msg["params"]["data"] = "é" * 200
    size = len(encode_frame({"stream": 2, "message": msg}).encode("utf-8"))
    monkeypatch.setattr(line_module, "MAX_STREAM_QUEUE_BYTES", 2 * size, raising=False)

    async def scenario():
        wire = Wire()
        ending, release_end = asyncio.Event(), asyncio.Event()

        async def send(text):
            if decode_frame(text) == {"stream": 2, "end": True}:
                ending.set()
                await release_end.wait()
            await wire.to_device.put(text)

        async with asyncio.timeout(3), wire.connected(send=send) as line:
            async with line.transport("fixture") as (reader, _), line.transport("other") as (other, writer):
                await wire.sent()
                await wire.sent()
                await request(writer)
                assert "message" in await wire.sent()
                try:
                    for _ in range(3):
                        await wire.device_sends(2, message=msg)
                    # A blocked end write cannot delay an already outstanding response.
                    await ending.wait()
                    await wire.device_sends(4, message=response())
                    assert (await other.receive()).message.id == 7
                    assert len([item async for item in reader]) == 2
                    assert not line.closed and line.overflows == 1
                finally:
                    release_end.set()
                assert await wire.sent() == {"stream": 2, "end": True}

    asyncio.run(scenario())


@pytest.mark.parametrize("release", ["none", "drain", "close"])
def test_line_byte_bound_counts_retired_queues_until_released(monkeypatch, release):
    msg = notification("notifications/message")
    msg["params"]["data"] = "é" * 200
    size = len(encode_frame({"stream": 2, "message": msg}).encode("utf-8"))
    monkeypatch.setattr(line_module, "MAX_LINE_QUEUE_BYTES", size, raising=False)

    async def scenario():
        wire = Wire()
        async with asyncio.timeout(3), wire.connected() as line:
            async with line.transport("fixture") as (reader, _), line.transport("other") as (other, _):
                await wire.device_sends(2, message=msg)
                await wire.device_sends(2, end=True)
                # A small frame on the retired stream synchronizes the inbound work
                # without moving its queued message out of the byte budget.
                await wire.device_sends(2, end=True)
                while not line.late_frames:
                    await anyio.sleep(0)
                if release == "drain":
                    assert (await reader.receive()).message.params == msg["params"]
                elif release == "close":
                    await reader.aclose()
                await wire.device_sends(4, message=msg)
                if release == "none":
                    with pytest.raises(anyio.EndOfStream):
                        await other.receive()
                    assert line.close_reason == "line queue byte limit exceeded"
                    assert (await reader.receive()).message.params == msg["params"]
                else:
                    assert (await other.receive()).message.params == msg["params"]
                    assert not line.closed

    asyncio.run(scenario())


def test_stream_capacity_refuses_before_send_and_frees_a_slot():
    async def scenario():
        wire = Wire()
        async with asyncio.timeout(3), wire.connected() as line, AsyncExitStack() as streams:
            for number in range(2, 2 * MAX_STREAMS + 1, 2):
                reader, _ = await streams.enter_async_context(line.transport("fixture"))
                assert await wire.sent() == {"stream": number, "open": "fixture"}
            with pytest.raises(Refused) as caught:
                async with line.transport("fixture"):
                    pytest.fail("opened beyond MAX_STREAMS")
            assert caught.value.code == "busy"
            assert wire.to_device.empty()
            await wire.device_sends(2 * MAX_STREAMS, end=True)
            with pytest.raises(anyio.EndOfStream):
                await reader.receive()  # the device's end freed the slot
            async with line.transport("fixture"):
                assert await wire.sent() == {"stream": 2 * (MAX_STREAMS + 1), "open": "fixture"}

    asyncio.run(scenario())


def test_capacity_counts_an_end_waiting_to_be_sent(monkeypatch):
    monkeypatch.setattr(line_module, "MAX_STREAMS", 2)

    async def scenario():
        wire = Wire()
        release_write = asyncio.Event()
        attempts, outcomes = asyncio.Queue(), asyncio.Queue()

        async def send(text):
            await wire.to_device.put(text)
            if "message" in decode_frame(text):
                await release_write.wait()

        line = Line(send, wire.to_ferry.get)

        async def open_candidate():
            attempts.put_nowait(None)
            try:
                async with line.transport("candidate"):
                    outcomes.put_nowait("open")
            except Refused as error:
                outcomes.put_nowait(error.code)

        async with asyncio.timeout(3), line.transport("fixture") as (reader, writer):
            assert (await wire.sent())["stream"] == 2
            async with anyio.create_task_group() as tasks:
                tasks.start_soon(request, writer)
                assert "message" in await wire.sent()  # hold the wire lock while scheduling opens
                tasks.start_soon(open_candidate)
                tasks.start_soon(open_candidate)
                await attempts.get()
                await attempts.get()
                tasks.start_soon(writer.aclose)
                with pytest.raises(anyio.EndOfStream):
                    await reader.receive()  # local end; the wire end is behind both queued opens
                release_write.set()
                assert {await outcomes.get(), await outcomes.get()} == {"open", "busy"}

    asyncio.run(scenario())


def test_close_wakes_blocked_wire_io_and_reader():
    async def scenario():
        reading, writing = asyncio.Event(), asyncio.Event()

        async def receive():
            reading.set()
            await anyio.sleep_forever()

        async def send(text):
            if "message" in decode_frame(text):
                writing.set()
                await anyio.sleep_forever()

        line = Line(send, receive)
        async with asyncio.timeout(3), line.transport("fixture") as (reader, writer):
            async with anyio.create_task_group() as tasks:
                async def blocked_write():
                    with pytest.raises(anyio.BrokenResourceError):
                        await request(writer)

                tasks.start_soon(line.run)
                tasks.start_soon(blocked_write)
                await reading.wait()
                await writing.wait()
                line.close("test shutdown")
                line.close("later reason")
                with pytest.raises(anyio.EndOfStream):
                    await reader.receive()
        assert line.close_reason == "test shutdown"

    asyncio.run(scenario())


@pytest.mark.parametrize("cancel", ["receiver", "writer"])
def test_cancelling_line_io_during_open_wakes_waiters(cancel):
    async def scenario():
        wire = Wire()
        writing = asyncio.Event()

        async def send(text):
            if decode_frame(text).get("open") == "stalled":
                writing.set()
                await anyio.sleep_forever()
            await wire.to_device.put(text)

        line = Line(send, wire.to_ferry.get)
        async with asyncio.timeout(3), line.transport("fixture") as (reader, _):
            run = asyncio.create_task(line.run())
            outcomes = set()
            try:
                async with anyio.create_task_group() as callers:
                    async def waiting_reader():
                        with pytest.raises(anyio.EndOfStream):
                            await reader.receive()
                        outcomes.add("EOF")

                    async def opening_caller(backend):
                        with pytest.raises(Refused) as caught:
                            async with line.transport(backend):
                                pytest.fail("closed line yielded a transport")
                        assert caught.value.code == "unavailable"
                        outcomes.add(backend)

                    callers.start_soon(waiting_reader)
                    callers.start_soon(opening_caller, "stalled")
                    await writing.wait()
                    writer_task = line._write_task
                    assert writer_task is not None
                    callers.start_soon(opening_caller, "waiting")
                    await anyio.wait_all_tasks_blocked()
                    if cancel == "receiver":
                        run.cancel()
                        with pytest.raises(asyncio.CancelledError):
                            await run
                    else:
                        writer_task.cancel()
                        await run
                        assert writer_task.cancelled()
                    assert line.closed
                    assert writer_task.done()
                    assert line._write_task is None and not line._ends
                assert outcomes == {"EOF", "stalled", "waiting"}
            finally:
                line.close("test finished")
                await asyncio.gather(run, return_exceptions=True)

    asyncio.run(scenario())


def test_background_end_failure_closes_line(monkeypatch):
    def fail_end(frame):
        if "end" in frame:
            raise RuntimeError("fixture end failure")
        return encode_frame(frame)

    monkeypatch.setattr(line_module, "encode_frame", fail_end)
    monkeypatch.setattr(line_module, "QUEUE_SIZE", 0)

    async def scenario():
        wire = Wire()
        async with asyncio.timeout(3), wire.connected() as line:
            async with line.transport("fixture"), line.transport("other") as (reader, _):
                await wire.device_sends(2, message=notification())  # overflow schedules a background end
                with pytest.raises(anyio.EndOfStream):
                    await reader.receive()
                assert line.close_reason == "end send failed"

    asyncio.run(scenario())


@pytest.mark.parametrize("cancel", ["scope", "task"])
def test_cancelling_an_in_flight_send_does_not_close_line(cancel):
    async def scenario():
        wire = Wire()
        entered, release = asyncio.Event(), asyncio.Event()
        scope = anyio.CancelScope()

        async def send(text):
            frame = decode_frame(text)
            if frame["stream"] == 2 and "message" in frame:
                entered.set()
                await release.wait()
            await wire.to_device.put(text)

        async def caller(writer):
            with scope:
                await request(writer)

        async with asyncio.timeout(3), wire.connected(send=send) as line:
            async with line.transport("fixture") as (reader, writer), line.transport("other") as (other, other_writer):
                await wire.sent()
                await wire.sent()
                task = asyncio.create_task(caller(writer))
                await entered.wait()
                if cancel == "scope":
                    scope.cancel()
                    await task
                else:
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await task
                assert not line.closed
                assert wire.to_device.empty()
                # Even after cancellation, the in-flight frame is not overtaken.
                async with anyio.create_task_group() as tasks:
                    tasks.start_soon(request, other_writer)
                    try:
                        await anyio.wait_all_tasks_blocked()
                        assert wire.to_device.empty()
                    finally:
                        release.set()
                    assert (await wire.sent())["stream"] == 2
                    assert (await wire.sent())["stream"] == 4
                await wire.device_sends(2, message=response())
                await wire.device_sends(4, message=response())
                assert (await reader.receive()).message.id == (await other.receive()).message.id == 7
                assert not line.closed

    asyncio.run(scenario())


@pytest.mark.parametrize("failure,reason", [
    ("send", "send failed"), ("receive", "receive failed"), ("deadline", "send timed out"),
])
def test_wire_io_failure_closes_line_and_streams(failure, reason):
    async def scenario():
        wire = Wire()

        async def send(text):
            if "message" in decode_frame(text):
                if failure == "deadline":
                    await anyio.sleep_forever()
                raise OSError("fixture I/O error")
            await wire.to_device.put(text)

        async def receive():
            await wire.to_ferry.get()
            raise OSError("fixture I/O error")

        options = {"write_timeout": 0.05} if failure == "deadline" else {}
        async with asyncio.timeout(3), wire.connected(send=send, receive=receive, **options) as line:
            async with line.transport("fixture") as (reader, writer), line.transport("other") as (other, _):
                if failure == "receive":
                    await wire.to_ferry.put(None)
                else:
                    with pytest.raises(anyio.BrokenResourceError):
                        await request(writer)
                with pytest.raises(anyio.EndOfStream):
                    await reader.receive()
                with pytest.raises(anyio.EndOfStream):
                    await other.receive()
                assert line.close_reason == reason

    asyncio.run(scenario())


def test_cannot_run_line_twice():
    async def scenario():
        wire = Wire()
        async with asyncio.timeout(3), wire.connected() as line, line.transport("fixture"):
            with pytest.raises(RuntimeError, match="receiver already"):
                await line.run()
            assert not line.closed
        with pytest.raises(RuntimeError, match="receiver already"):
            await line.run()

    asyncio.run(scenario())


def test_failed_open_write_is_unavailable():
    async def scenario():
        wire = Wire()

        async def send(_text):
            raise OSError("fixture I/O error")

        async with asyncio.timeout(3), wire.connected(send=send) as line:
            with pytest.raises(Refused) as caught:
                async with line.transport("fixture"):
                    pytest.fail("failed open yielded a transport")
            assert caught.value.code == "unavailable"
            assert line.close_reason == "send failed"

    asyncio.run(scenario())


def test_oversized_outbound_message_ends_only_its_stream():
    async def scenario():
        wire = Wire()
        async with asyncio.timeout(3), wire.connected() as line:
            async with line.transport("fixture") as (reader, writer), line.transport("other") as (other, other_writer):
                await wire.sent()
                await wire.sent()
                message = JSONRPCRequest(jsonrpc="2.0", id=7, method="tools/call", params={"arg": "x" * MAX_FRAME})
                with pytest.raises(FrameError, match="frame too large"):
                    await writer.send(SessionMessage(message))
                assert await wire.sent() == {"stream": 2, "end": True}
                with pytest.raises(anyio.EndOfStream):
                    await reader.receive()
                with pytest.raises(anyio.ClosedResourceError):
                    await request(writer)
                await request(other_writer)
                assert (await wire.sent())["stream"] == 4
                await wire.device_sends(4, message=response())
                assert (await other.receive()).message.id == 7
                assert not line.closed

    asyncio.run(scenario())


def test_receive_yields_between_immediately_available_frames():
    async def scenario():
        wire = Wire()
        first = asyncio.Event()
        reads = 0

        async def receive():
            nonlocal reads
            text = await wire.to_ferry.get()  # get() does not checkpoint if the queue is nonempty
            reads += 1
            first.set()
            return text

        line = Line(wire.to_device.put, receive)
        async with asyncio.timeout(3), line.transport("fixture"):
            await wire.device_sends(2, end=True)
            for _ in range(10):
                await wire.device_sends(2, end=True)
            async with anyio.create_task_group() as tasks:
                tasks.start_soon(line.run)
                await first.wait()
                assert reads == 1
                line.close("test finished")

    asyncio.run(scenario())


def test_sdk_pending_call_fails_when_device_disconnects():
    async def scenario():
        wire = Wire()
        device = Device(wire, hold_calls=2)  # never releases a single call to the backend
        async with asyncio.timeout(3), wire.connected() as line, anyio.create_task_group() as tasks:
            tasks.start_soon(device.run)
            async with Client(line.transport("fixture"), mode="auto", cache=None) as client:
                async def disconnect():
                    await device.first_call.wait()
                    await wire.to_ferry.put(None)

                tasks.start_soon(disconnect)
                with pytest.raises(MCPError) as caught:
                    await client.call_tool("look", {"where": "garden"})
                assert caught.value.code == CONNECTION_CLOSED
                assert line.closed and line.close_reason == "peer disconnected"
            tasks.cancel_scope.cancel()

    asyncio.run(scenario())


def test_codec_counts_utf8_bytes_and_accepts_exact_limit():
    empty = {"stream": 2, "open": ""}
    room = MAX_FRAME - len(encode_frame(empty))
    backend = "é" * (room // 2) + "x" * (room % 2)
    frame = {"stream": 2, "open": backend}
    text = encode_frame(frame)
    assert len(text.encode("utf-8")) == MAX_FRAME
    assert decode_frame(text) == frame
    with pytest.raises(FrameError, match="frame too large"):
        encode_frame({"stream": 2, "open": backend + "x"})
    with pytest.raises(FrameError, match="invalid frame"):
        decode_frame('{"stream": true, "end": true}')


@pytest.mark.parametrize("message", [r'{"value":["\ud800"]}', r'{"outer":{"\uDC00":1}}'])
def test_decode_rejects_escaped_lone_surrogates_but_not_pairs(message):
    with pytest.raises(FrameError, match="invalid UTF-8"):
        decode_frame(f'{{"stream":2,"message":{message}}}')
    assert decode_frame(r'{"stream":2,"open":"\ud83d\ude00"}')["open"] == "😀"
    assert decode_frame(r'{"stream":2,"open":"\\ud800"}')["open"] == r"\ud800"
