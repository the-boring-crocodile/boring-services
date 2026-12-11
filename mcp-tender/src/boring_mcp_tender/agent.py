"""Tender: one outbound line to Ferry and one local MCP transport per stream."""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import random
import signal
import sys
from contextlib import asynccontextmanager, suppress
from logging.handlers import RotatingFileHandler
from pathlib import Path
from time import monotonic
from typing import Any

import anyio
from mcp_types import (
    METHOD_NOT_FOUND, ErrorData, JSONRPCError, JSONRPCMessage, JSONRPCNotification,
    JSONRPCRequest, JSONRPCResponse, RequestId,
)
from pydantic import ValidationError
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, InvalidHandshake, InvalidStatus

from .config import ConfigError, HttpBackend, Stdio, TenderConfig, read
from .http import HttpSession, open_http
from .status import Status, read_status
from .stdio import StdioSession, open_stdio
from .wire import (
    CALL_BUDGET_META, MAX_FRAME, MAX_LATE_FRAMES, MAX_NOTIFICATION_FRAME, MAX_STREAMS, QUEUE_SIZE,
    FrameError, Inbox, QueueBudget, _check_notification, _decode_frame, encode_frame, encode_message,
)

log = logging.getLogger(__name__)
SLOW_TOOL_REPLY_SECONDS = 2.0
# The WebSocket client's DEBUG handshake trace includes Authorization.
_wire_log = logging.Logger(__name__ + ".wire", level=logging.CRITICAL + 1)


@asynccontextmanager
async def open_backend(backend: HttpBackend | Stdio, name: str):
    if isinstance(backend, Stdio):
        async with open_stdio(backend, name) as transport:
            yield transport, transport.messages()
    else:
        async with open_http(backend) as pair:
            yield pair


class _DirectConnect(connect):
    def process_redirect(self, exc: Exception) -> Exception:
        # Trust only the configured endpoint; in particular do not follow a loopback ws redirect.
        return exc


def _from_ferry(raw: dict[str, Any]) -> JSONRPCRequest | JSONRPCNotification:
    if "result" in raw or "error" in raw or raw.get("params", {}) is None:
        raise FrameError("expected a client request or notification")
    try:
        model = JSONRPCRequest if "id" in raw else JSONRPCNotification
        return model.model_validate(raw, strict=True)
    except ValidationError:
        raise FrameError("invalid JSON-RPC message") from None


def _take_budget(msg: JSONRPCRequest | JSONRPCNotification) -> tuple[JSONRPCRequest | JSONRPCNotification, float | None]:
    if not isinstance(msg, JSONRPCRequest) or msg.method != "tools/call":
        return msg, None
    params = msg.params or {}
    meta = params.get("_meta")
    if not isinstance(meta, dict) or CALL_BUDGET_META not in meta:
        return msg, None
    milliseconds = meta[CALL_BUDGET_META]
    if type(milliseconds) is not int or not 0 <= milliseconds <= 120_000:
        milliseconds = 0
    rest = {name: value for name, value in meta.items() if name != CALL_BUDGET_META}
    return msg.model_copy(update={"params": {**params, "_meta": rest}}), monotonic() + milliseconds / 1000


class _Relay:
    def __init__(self, backend: str, inbox: Inbox[tuple[JSONRPCMessage, float | None]]) -> None:
        self.backend = backend
        self.inbox = inbox
        self.scope = anyio.CancelScope()
        self.stopping = False
        self.pending: dict[RequestId, tuple[str, float]] = {}

    def stop(self) -> None:
        self.stopping = True
        self.inbox.close()
        self.scope.cancel()

    async def forward(self, transport: HttpSession | StdioSession) -> None:
        async for msg, deadline in self.inbox:
            if isinstance(msg, JSONRPCRequest):
                if msg.id in self.pending or len(self.pending) >= QUEUE_SIZE:
                    raise FrameError("too many pending requests or duplicate id")
                self.pending[msg.id] = (msg.method, monotonic())
            elif isinstance(msg, JSONRPCNotification) and msg.method == "notifications/cancelled":
                request_id = (msg.params or {}).get("requestId")
                if type(request_id) in (int, str):
                    self.pending.pop(request_id, None)
            if deadline is not None and isinstance(transport, HttpSession):
                await transport.send(msg, deadline=deadline)
            else:
                await transport.send(msg)


class _DeviceLine:
    def __init__(self, ws: ClientConnection, backends: dict[str, HttpBackend | Stdio], status: Status) -> None:
        self.ws, self.backends = ws, backends
        self.status = status
        self.streams: dict[int, _Relay] = {}
        self.tasks: set[asyncio.Task[None]] = set()
        self.budget = QueueBudget()
        self.last_open = self.late_frames = 0
        self.send_lock = asyncio.Lock()
        self.send_failed = False

    async def _send(self, text: str) -> None:
        async with self.send_lock:
            try:
                async with asyncio.timeout(15):
                    await self.ws.send(text)
            except TimeoutError:
                self.send_failed = True
                await self.ws.close(code=1011, reason="send timed out")
                raise
            except ConnectionClosed:
                self.send_failed = True
                raise

    async def _end(self, number: int) -> None:
        await self._send(encode_frame({"stream": number, "end": True}))

    async def _return(self, number: int, relay: _Relay, transport: HttpSession | StdioSession,
                      msg: JSONRPCMessage) -> None:
        if isinstance(msg, JSONRPCRequest):
            # No local server request may reach Ferry, even if it reuses a Ferry id.
            reply = JSONRPCError(jsonrpc="2.0", id=msg.id,
                                 error=ErrorData(code=METHOD_NOT_FOUND, message="Method not found"))
            await transport.send(reply)
            return
        if isinstance(msg, (JSONRPCResponse, JSONRPCError)):
            pending = relay.pending.pop(msg.id, None) if msg.id is not None else None
            if pending is None:
                return
            method, started = pending
            if method == "tools/call":
                elapsed = monotonic() - started
                if elapsed >= SLOW_TOOL_REPLY_SECONDS:
                    log.info("Local backend %s took %.2f s to answer a tool call", relay.backend, elapsed)
            if isinstance(msg, JSONRPCResponse):
                self.status.answered(relay.backend, recovered=method == "tools/call")
        else:
            assert isinstance(msg, JSONRPCNotification)
            try:
                _check_notification(msg)
            except FrameError:
                return
        try:
            text = encode_message(number, msg)
        except FrameError:
            if isinstance(msg, JSONRPCNotification):
                return
            raise
        if not isinstance(msg, JSONRPCNotification) or len(text.encode("utf-8")) <= MAX_NOTIFICATION_FRAME:
            await self._send(text)

    async def _relay(self, number: int, relay: _Relay, backend: HttpBackend | Stdio) -> None:
        log.debug("stream opened for %s", relay.backend)
        try:
            with relay.scope:
                async with open_backend(backend, relay.backend) as (transport, messages):
                    async with anyio.create_task_group() as group:
                        group.start_soon(relay.forward, transport)
                        try:
                            async for msg in messages:
                                await self._return(number, relay, transport, msg)
                        finally:
                            group.cancel_scope.cancel()
        except Exception as error:
            log.debug("relay failed for %s (%s)", relay.backend, type(error).__name__)
        finally:
            try:
                if not relay.stopping and not self.send_failed:
                    self.status.failed(relay.backend, isinstance(backend, Stdio))
                    relay.stop()
                    with suppress(ConnectionClosed, TimeoutError):
                        await self._end(number)
            finally:
                self.streams.pop(number)
                log.debug("stream ended for %s", relay.backend)

    async def run(self) -> None:
        try:
            async for text in self.ws:
                await asyncio.sleep(0)  # recv can return immediately from a backlog
                frame, size = _decode_frame(text)
                number = frame["stream"]
                if "open" in frame:
                    if number <= self.last_open:
                        raise FrameError("stream opens must increase")
                    self.last_open = number
                    backend = frame["open"]
                    if backend not in self.backends or len(self.streams) >= MAX_STREAMS or self.status.cooling(backend):
                        await self._end(number)
                        continue
                    relay = self.streams[number] = _Relay(backend, Inbox(self.budget))
                    task = asyncio.create_task(self._relay(number, relay, self.backends[backend]))
                    self.tasks.add(task)
                    task.add_done_callback(self.tasks.discard)
                elif number > self.last_open:
                    raise FrameError("unopened stream")
                elif (relay := self.streams.get(number)) is None or relay.stopping:
                    self.late_frames += 1
                    if self.late_frames > MAX_LATE_FRAMES:
                        raise FrameError("too many late frames")
                elif "end" in frame:
                    relay.stop()
                else:
                    msg = _from_ferry(frame["message"])
                    try:
                        relay.inbox.put(_take_budget(msg), size)
                    except anyio.WouldBlock:
                        relay.stop()
                        await self._end(number)
        finally:
            for relay in self.streams.values():
                relay.stop()
            await asyncio.gather(*self.tasks, return_exceptions=True)


async def _reconnect(config: TenderConfig, min_delay: float, max_delay: float,
                     status: Status | None = None) -> None:
    loop = asyncio.get_running_loop()
    status = status or Status(config.backends)
    delay = min_delay
    while True:
        opened = None
        refused = False
        reason = "stopped"
        try:
            async with _DirectConnect(config.ferry_url, additional_headers={"Authorization": f"Bearer {config.token}"},
                                      max_size=MAX_FRAME + 1, max_queue=4, compression=None, ping_interval=20,
                                      close_timeout=3, proxy=None, logger=_wire_log) as ws:
                opened = loop.time()
                status.connection(True)
                log.info("connected")
                try:
                    await _DeviceLine(ws, config.backends, status).run()
                    reason = f"WebSocket closed ({ws.close_code})"
                except FrameError as error:
                    reason = str(error)  # codec errors never include frame contents
                    await ws.close(code=1008, reason=reason)
        except InvalidStatus as error:
            code = error.response.status_code
            reason = f"HTTP {code}"
            if code == 403:
                log.warning("credential refused")
                refused = True
        except ConnectionClosed as error:
            reason = f"WebSocket closed ({error.rcvd.code if error.rcvd else 'no close frame'})"
        except (OSError, InvalidHandshake, TimeoutError, ValueError) as error:
            reason = type(error).__name__
        except Exception as error:
            # Keep dialing after unexpected failures, without logging exception details.
            reason = type(error).__name__
        finally:
            status.connection(False)
            log.info("disconnected: %s", reason)
        if opened is not None and loop.time() - opened >= 60:
            delay = min_delay
        if refused:
            delay = max_delay
        await asyncio.sleep(delay if refused else random.uniform(0.8 * delay, delay))
        delay = min(max_delay, 2 * delay)


async def run(config: TenderConfig, stop: asyncio.Event, *, min_delay: float = 1, max_delay: float = 60,
              status: Status | None = None) -> None:
    """Keep dialing until stopped; allow short retry intervals in loopback tests."""
    status = status or Status(config.backends)
    async with asyncio.TaskGroup() as tasks:
        task = tasks.create_task(_reconnect(config, min_delay, max_delay, status))
        heartbeat = tasks.create_task(status.heartbeat())
        await stop.wait()
        task.cancel()
        heartbeat.cancel()


async def serve(config: TenderConfig, status: Status | None = None) -> None:
    """Stop gracefully on the first SIGTERM/SIGINT and immediately on the second."""
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    signals = (signal.SIGTERM, signal.SIGINT)

    def shutdown(signum: signal.Signals) -> None:
        if stop.is_set():
            os._exit(128 + signum)  # Do not wait for stalled asynchronous cleanup.
        stop.set()

    previous: dict[int, Any] = {}
    try:
        try:
            for signum in signals:
                loop.add_signal_handler(signum, shutdown, signum)
        except NotImplementedError:
            # Windows' event loop has no signal handlers: Ctrl+C (SIGINT) and Ctrl+Break
            # (SIGBREAK) arrive through signal.signal, on the main thread, into the loop.
            signals = (signal.SIGINT, *([signal.SIGBREAK] if hasattr(signal, "SIGBREAK") else []))
            for signum in signals:
                previous[signum] = signal.signal(
                    signum, lambda number, _frame: loop.call_soon_threadsafe(shutdown, number))
        await run(config, stop, status=status)
    finally:
        if previous:
            for signum, handler in previous.items():
                signal.signal(signum, handler)
        else:
            for signum in signals:
                loop.remove_signal_handler(signum)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="boring-mcp-tender", description=__doc__)
    parser.add_argument("command", choices=("run", "status"), default="run", nargs="?")
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--log-file", type=Path, help="write a rotated log to this private directory")
    args = parser.parse_args(argv)
    if args.command == "status":
        print(json.dumps(read_status(args.config), indent=2))
        return
    try:
        config = read(args.config)
        fmt = "%(asctime)s %(name)s %(levelname)s %(message)s"
        if args.log_file is None:
            logging.basicConfig(level=logging.INFO, format=fmt)
        else:
            handler = RotatingFileHandler(args.log_file, maxBytes=1 << 20, backupCount=2, encoding="utf-8")
            logging.basicConfig(level=logging.INFO, format=fmt, handlers=[handler])
        for name in ("httpx2", "httpcore2"):
            logging.getLogger(name).setLevel(logging.WARNING)
        asyncio.run(serve(config, Status(config.backends, args.config)))
    except ConfigError as error:
        print(json.dumps({"status": "refused", "code": "invalid_request", "message": str(error)}), file=sys.stderr)
        raise SystemExit(2) from None


if __name__ == "__main__":
    main()
