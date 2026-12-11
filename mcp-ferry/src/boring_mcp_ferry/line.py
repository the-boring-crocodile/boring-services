"""Ferry's side of the v1 device wire, independent of WebSockets and routing."""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

import anyio
from anyio.abc import ObjectSendStream
from mcp.client._transport import TransportStreams
from mcp.shared.message import SessionMessage
from mcp_types import JSONRPCError, JSONRPCNotification, JSONRPCRequest, JSONRPCResponse, RequestId
from pydantic import ValidationError

from boring_service_kit.outcomes import Refused
from boring_mcp_tender.wire import (
    BEARER, MAX_FRAME, MAX_LATE_FRAMES, MAX_LINE_QUEUE_BYTES, MAX_NOTIFICATION_FRAME, MAX_STREAM_QUEUE_BYTES,
    MAX_STREAMS, QUEUE_SIZE, FrameError, Inbox, QueueBudget, _check_notification, _decode_frame,
    decode_frame, encode_frame, encode_message,
)


class _Inbox(Inbox[SessionMessage | Exception]):
    def __init__(self, budget: QueueBudget) -> None:
        super().__init__(budget, max_items=QUEUE_SIZE, max_bytes=MAX_STREAM_QUEUE_BYTES,
                         max_line_bytes=MAX_LINE_QUEUE_BYTES)
        self.last_request: RequestId | None = None
        self.last_error_code: int | None = None
        self.ended = asyncio.Event()

    def finish(self) -> None:
        super().finish()
        self.ended.set()

    def close(self) -> None:
        super().close()
        self.ended.set()


@dataclass(eq=False)
class _Stream(ObjectSendStream[SessionMessage]):
    line: Line
    number: int
    incoming: _Inbox
    pending: set[RequestId] = field(default_factory=set)

    async def send(self, item: SessionMessage) -> None:
        await self.line._send_message(self, item)

    async def aclose(self) -> None:
        end = self.line._end(self.number)
        if end is not None:
            await asyncio.shield(end)


class Line:
    """One ordered text connection. Its owner runs ``run()`` once and closes the socket.

    Runs on asyncio. The callbacks must be cancellable; each write has a
    deadline. A closed line is never reopened. ``close`` is synchronous and
    wakes the receiver, any active write, and the open streams' readers.
    """

    def __init__(self, send_text: Callable[[str], Awaitable[None]],
                 receive_text: Callable[[], Awaitable[str | None]], *, write_timeout: float = 15) -> None:
        self._send_text = send_text
        self._receive_text = receive_text
        self._write_timeout = write_timeout
        self._send_lock = anyio.Lock()  # serialize frame preparation, including opens
        self._receive_scope: anyio.CancelScope | None = None
        self._send_scope: anyio.CancelScope | None = None
        self._write_task: asyncio.Task[None] | None = None
        self._ends: set[asyncio.Task[None]] = set()  # each still occupies a wire slot
        self._started = False
        self._last_open = 0
        self._streams: dict[int, _Stream] = {}
        self._budget = QueueBudget()
        self._close_reason: str | None = None
        self.late_frames = 0
        self.overflows = 0

    @property
    def closed(self) -> bool:
        return self._close_reason is not None

    @property
    def close_reason(self) -> str | None:
        return self._close_reason

    def _retire(self, number: int) -> bool:
        stream = self._streams.pop(number, None)
        if stream is None:
            return False
        stream.pending.clear()
        stream.incoming.finish()  # deliver already queued messages, then EOF
        return True

    def _end(self, number: int) -> asyncio.Task[None] | None:
        if not self._retire(number):
            return None
        # There can be at most MAX_STREAMS pending ends. The receiver never waits for them.
        task = asyncio.create_task(self._send_end(number))
        self._ends.add(task)
        task.add_done_callback(self._ends.discard)
        return task

    def close(self, reason: str) -> None:
        """End all streams and stop I/O; the first close reason wins."""
        if self.closed:
            return
        self._close_reason = reason
        for number in list(self._streams):
            self._retire(number)
        if self._receive_scope is not None:
            self._receive_scope.cancel()
        if self._send_scope is not None:
            self._send_scope.cancel()

    def _from_device(self, frame: dict[str, Any], size: int) -> None:
        """Validate device direction and correlation, then route without waiting on I/O."""
        if "open" in frame:
            raise FrameError("device open")
        raw = frame.get("message")
        if size > MAX_NOTIFICATION_FRAME and raw is not None and "method" in raw and "id" not in raw:
            raise FrameError("notification frame too large")
        number = frame["stream"]
        stream = self._streams.get(number)
        if stream is None:
            # Every positive even number up to the high-water mark was opened.
            # No need to keep tombstones for the lifetime of the line.
            if number > self._last_open:
                raise FrameError("unopened stream")
            self.late_frames += 1
            if self.late_frames > MAX_LATE_FRAMES:
                raise FrameError("too many late frames")
            return
        if raw is None:  # the envelope has end, not message
            self._retire(number)
            return

        msg: JSONRPCNotification | JSONRPCResponse | JSONRPCError
        try:
            if "method" in raw:
                if "id" in raw:
                    raise FrameError("device request")
                if "result" in raw or "error" in raw or raw.get("params", {}) is None:
                    raise FrameError("invalid JSON-RPC message")
                msg = JSONRPCNotification.model_validate(raw, strict=True)
                _check_notification(msg)
            else:
                if ("result" in raw) == ("error" in raw):
                    raise FrameError("invalid JSON-RPC message")
                model = JSONRPCResponse if "result" in raw else JSONRPCError
                msg = model.model_validate(raw, strict=True)
                if msg.id is None or msg.id not in stream.pending:
                    raise FrameError("unexpected response id")
                stream.pending.remove(msg.id)
        except ValidationError:
            raise FrameError("invalid JSON-RPC message") from None

        try:
            stream.incoming.put(SessionMessage(msg), size)
            # Only one request is pending per stream today; the id check keeps this right if
            # requests ever overlap on a stream.
            if isinstance(msg, JSONRPCError) and msg.id == stream.incoming.last_request:
                stream.incoming.last_error_code = msg.error.code
        except anyio.WouldBlock:
            self.overflows += 1
        except anyio.BrokenResourceError:  # the SDK already released the reader
            pass
        else:
            return
        self._end(number)

    async def run(self) -> None:
        """Read until disconnect, explicit close, cancellation, or a protocol violation."""
        if self._started:
            raise RuntimeError("line receiver already started")
        self._started = True
        try:
            with anyio.CancelScope() as self._receive_scope:
                while not self.closed:
                    try:
                        text = await self._receive_text()
                    except Exception:
                        self.close("receive failed")
                        break
                    if self.closed:
                        break
                    if text is None:
                        self.close("peer disconnected")
                        break
                    await anyio.sleep(0)  # receive_text can return immediately from a backlog
                    try:
                        self._from_device(*_decode_frame(text))
                    except FrameError as error:
                        self.close(str(error))
                        break
        finally:
            self._receive_scope = None
            self.close("receiver stopped")
            tasks = list(self._ends)
            if self._write_task is not None:
                tasks.append(self._write_task)
            if tasks:
                with anyio.CancelScope(shield=True):
                    await asyncio.wait(tasks)

    @asynccontextmanager
    async def _write_turn(self) -> AsyncIterator[None]:
        async with self._send_lock:
            # A cancelled caller may have released the lock before its write finished.
            if self._write_task is not None:
                await asyncio.wait((self._write_task,))
            yield

    async def _write_socket(self, text: str) -> None:
        try:
            if not self.closed:
                with anyio.move_on_after(self._write_timeout) as scope:
                    self._send_scope = scope
                    await self._send_text(text)
                if scope.cancel_called:
                    self.close("send timed out")
        except asyncio.CancelledError:
            self.close("send cancelled")
            raise
        except Exception:
            self.close("send failed")
        finally:
            self._send_scope = None
            self._write_task = None

    async def _write(self, text: str) -> None:
        """Hand one frame to the line without tying the socket write to the caller."""
        self._write_task = asyncio.create_task(self._write_socket(text))
        # Wait without transferring cancellation in either direction. A cancelled
        # writer closes the line; a cancelled caller leaves the write running.
        await asyncio.wait((self._write_task,))
        if self.closed:
            raise anyio.BrokenResourceError

    async def _send_message(self, stream: _Stream, item: SessionMessage) -> None:
        async with self._write_turn():
            if stream.number not in self._streams:
                raise anyio.ClosedResourceError
            message = item.message
            try:
                text = encode_message(stream.number, message)
            except FrameError:
                self._end(stream.number)
                raise
            if isinstance(message, JSONRPCRequest):
                if message.id in stream.pending:
                    raise ValueError("request id already pending")
                stream.pending.add(message.id)  # a reply can arrive before send_text returns
                stream.incoming.last_request, stream.incoming.last_error_code = message.id, None
            await self._write(text)

    async def _send_end(self, number: int) -> None:
        try:
            async with self._write_turn():
                if not self.closed:
                    await self._write(encode_frame({"stream": number, "end": True}))
        except asyncio.CancelledError:
            self.close("end send cancelled")
            raise
        except Exception:
            self.close("end send failed")  # preserves any earlier write failure reason

    def _admit(self) -> None:
        if self.closed:
            raise Refused("unavailable", "the device line is closed; nothing was sent")
        if len(self._streams) + len(self._ends) >= MAX_STREAMS:
            raise Refused("busy", "the device line has no free streams; nothing was sent")

    @asynccontextmanager
    async def transport(self, backend: str) -> AsyncIterator[TransportStreams]:
        """A single-use MCP SDK transport: open one stream, end it on exit."""
        self._admit()
        stream = None
        try:
            async with self._write_turn():
                self._admit()
                number = self._last_open + 2
                text = encode_frame({"stream": number, "open": backend})
                reader = _Inbox(self._budget)
                stream = self._streams[number] = _Stream(self, number, reader)
                self._last_open = number
                try:
                    await self._write(text)
                except anyio.BrokenResourceError:
                    raise Refused("unavailable", "the device line failed to open a stream; no MCP request was sent") from None
            yield reader, stream
        finally:
            if stream is not None:
                try:
                    await stream.aclose()
                finally:
                    reader.close()
