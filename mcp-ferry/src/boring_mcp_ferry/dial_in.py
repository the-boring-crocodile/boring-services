"""The private listener for devices dialing Ferry's v1 line."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
from collections.abc import Callable
from contextlib import suppress
from socket import socket

import uvicorn
from uvicorn.protocols.http.h11_impl import H11Protocol
from uvicorn.protocols.websockets.websockets_sansio_impl import WebSocketsSansIOProtocol
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocket, WebSocketDisconnect, WebSocketState

from boring_service_kit.pond import bind_socket

from .config import ConfigError, DialIn
from .line import BEARER, MAX_FRAME, Line

log = logging.getLogger("boring_mcp_ferry")
REPLACED = "replaced by a newer line"
# Unauthenticated peers must not decide how much Ferry logs: the first refused
# handshake is logged at once, the ones after it as one count per interval (and
# at shutdown).
REFUSAL_LOG_SECONDS = 60.0
# This listener's own server log (uvicorn and websockets lines), not the process-wide
# uvicorn.error: the refused-upgrade filter below applies to this listener only.
server_log = logging.getLogger("boring_mcp_ferry.dial_in.server")
# uvicorn's access logger is process-wide and the front ends turn it on; this listener's
# HTTP requests are counted refusals instead, so its access log goes nowhere.
_access_log = logging.getLogger("boring_mcp_ferry.dial_in.access")
_access_log.propagate = False
_access_log.disabled = True


def peer(client: object) -> str:
    """host:port of an ASGI client (Starlette's Address or uvicorn's tuple), else the text."""
    if isinstance(client, tuple) and len(client) == 2:
        return f"{client[0]}:{client[1]}"
    return "an unknown peer" if client is None else str(client)


class _RefusedUpgrades(logging.Filter):
    """The listener log's one filter: while an endpoint serves (`owner`, its refusal count),
    the lines uvicorn and websockets write for a refused request are left out; each refusal is
    counted once where its peer is known: the routes (403, plain HTTP 404), _DeviceProtocol (a
    handshake websockets refuses, 4xx) and _DeviceHTTP (invalid HTTP, 400). Every other line,
    failures (5xx) included, passes; without an owner, all pass.
    Message formats: uvicorn 0.54, websockets 17."""

    owner: Callable[[object], None] | None = None
    REFUSED = frozenset({"connection rejected (%d %s)",     # websockets: accept() refused it
                         "HTTP response sent (%d %s)"})     # websockets: its parser refused it
    COUNTED = frozenset({'%s - "WebSocket %s" 403',         # uvicorn: a route refused it
                         "Unsupported upgrade request.",    # h11: then served as plain HTTP
                         "Invalid HTTP request received."}) # h11: then send_400_response

    def filter(self, record: logging.LogRecord) -> bool:
        if self.owner is None:
            return True
        if record.msg in self.COUNTED:
            return False
        args = record.args if isinstance(record.args, tuple) else ()
        return not (record.msg in self.REFUSED and args and type(args[0]) is int and 400 <= args[0] < 500)


def _count(client: object) -> None:
    if _REFUSALS.owner is not None:
        _REFUSALS.owner(client)


_REFUSALS = _RefusedUpgrades()
server_log.addFilter(_REFUSALS)


class _DeviceProtocol(WebSocketsSansIOProtocol):
    """uvicorn's sans-I/O WebSocket protocol, logging to this listener's own logger.
    uvicorn has no setting for it, so this sets the two loggers its __init__ creates
    (uvicorn 0.54, pinned; tests drive real handshakes through it)."""

    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)  # type: ignore[arg-type]
        self.logger = server_log
        self.conn.logger = server_log

    def handle_connect(self, event: object) -> None:
        super().handle_connect(event)  # type: ignore[arg-type]
        if self.response.status_code != 101:  # websockets' accept() refused it (malformed): answered
            _count(self.client)

    def data_received(self, data: bytes) -> None:
        super().data_received(data)
        # websockets refuses a request it cannot parse (a header line over its 8 KiB limit, too
        # many headers) before uvicorn sees it, and queues its answer (431/414) or, for a broken
        # request, nothing; uvicorn 0.54 never sends it nor closes, so the connection was held.
        if self.conn.handshake_exc is None or self.handshake_initiated or self.close_sent:
            return
        self.handshake_complete = self.close_sent = True
        answer = b"".join(self.conn.data_to_send())
        # Nothing queued (a request websockets cannot read, such as an upgrade with a body that h11
        # accepted): answer 400.
        self.transport.write(answer or b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\n"
                                       b"Connection: close\r\n\r\n")
        self.transport.close()
        _count(self.client)


class _DeviceHTTP(H11Protocol):
    """uvicorn's h11 protocol (the only one Ferry's lock carries), logging to this listener's
    own logger and never to the process-wide access log (uvicorn 0.54, pinned)."""

    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)  # type: ignore[arg-type]
        self.logger = server_log
        self.access_logger = _access_log
        self.access_log = False

    def send_400_response(self, msg: str) -> None:
        _count(self.client)  # invalid HTTP: h11 could not parse the request
        super().send_400_response(msg)


class _Plain:
    """Any plain HTTP request, whatever its method (an ASGI app, so Starlette routes every
    method to it): only WebSocket upgrades are served here; counted as a refusal, not logged."""

    def __init__(self, count: Callable[[object], None]) -> None:
        self.count = count

    async def __call__(self, scope: dict[str, object], receive: object, send: object) -> None:
        self.count(scope.get("client"))
        await PlainTextResponse("Not Found", status_code=404)(scope, receive, send)  # type: ignore[arg-type]


class DialInEndpoint:
    def __init__(self, config: DialIn) -> None:
        if config.bind is None or config.port is None:
            raise ConfigError("dial_in: the listener address is not resolved (dial_in_listener)")
        self.config = config
        self.bind_address, self.port = config.bind, config.port
        self._lines: dict[str, Line] = {}
        self._report_timer: asyncio.TimerHandle | None = None  # set while refusals are being counted
        self._quieted = 0
        # Every other path is a refused handshake too, counted like a wrong token.
        self.app = Starlette(routes=[WebSocketRoute("/line", self._connect),
                                     WebSocketRoute("/{path:path}", self._elsewhere),
                                     Route("/{path:path}", _Plain(self._log_refusal))])
        # A request target no route matches (one without a leading "/": "*", an absolute URL,
        # "line") is refused by Starlette's default, counted here too.
        not_found = self.app.router.default

        async def unmatched(scope: dict[str, object], receive: object, send: object) -> None:
            self._log_refusal(scope.get("client"))
            await not_found(scope, receive, send)  # type: ignore[arg-type]

        self.app.router.default = unmatched  # type: ignore[assignment]

    def current(self, device: str) -> Line | None:
        line = self._lines.get(device)
        return line if line is not None and not line.closed else None

    def _authenticate(self, ws: WebSocket) -> str | None:
        headers = [value for name, value in ws.headers.raw if name == b"authorization"]
        match = BEARER.fullmatch(headers[0]) if len(headers) == 1 else None
        if match is None:
            return None
        digest = hashlib.sha256(match[1]).hexdigest()
        device = None
        for name, expected in self.config.devices.items():
            if hmac.compare_digest(digest, expected):
                device = name
        return device

    def _log_refusal(self, client: object) -> None:
        if self._report_timer is not None:
            self._quieted += 1
            return
        log.info("line refused from %s", peer(client))
        self._report_timer = asyncio.get_running_loop().call_later(REFUSAL_LOG_SECONDS, self._report_refusals)

    def _report_refusals(self) -> None:
        """End of an interval: report its count; keep counting while refusals continue."""
        self._report_timer = None
        if self._quieted:
            count, self._quieted = self._quieted, 0
            log.info("%d more line(s) refused in the last %g s", count, REFUSAL_LOG_SECONDS)
            self._report_timer = asyncio.get_running_loop().call_later(REFUSAL_LOG_SECONDS,
                                                                        self._report_refusals)

    def close(self) -> None:
        """At shutdown: stop filtering the listener log; report refusals not reported yet."""
        if _REFUSALS.owner == self._log_refusal:
            _REFUSALS.owner = None
        if self._report_timer is not None:
            self._report_timer.cancel()
            self._report_timer = None
        if self._quieted:
            count, self._quieted = self._quieted, 0
            log.info("%d more line(s) refused before shutdown", count)

    async def _elsewhere(self, ws: WebSocket) -> None:
        ws.scope["query_string"] = b""
        self._log_refusal(ws.client)
        await ws.close()  # HTTP 403, as for /line without a valid token

    async def _connect(self, ws: WebSocket) -> None:
        # Uvicorn logs the WebSocket path even with access_log=False. Remove the
        # ignored query before it logs the handshake; only the header is used.
        ws.scope["query_string"] = b""
        device = self._authenticate(ws)
        if device is None:
            self._log_refusal(ws.client)
            await ws.close()  # ASGI rejects the upgrade with HTTP 403
            return
        await ws.accept()

        disconnected = False

        async def receive_text() -> str | None:
            nonlocal disconnected
            message = await ws.receive()
            if message["type"] == "websocket.disconnect":
                disconnected = True
                return None
            text = message.get("text")
            if text is None:
                line.close("expected text frame")
            return text

        line = Line(ws.send_text, receive_text)
        previous = self.current(device)
        self._lines[device] = line
        if previous is not None:
            previous.close(REPLACED)
            log.info("line replaced for %s", device)
        log.info("line opened for %s", device)
        try:
            await line.run()
        finally:
            if self._lines.get(device) is line:
                del self._lines[device]
            reason = line.close_reason or "line stopped"
            log.info("line closed for %s: %s", device, reason)
            if not disconnected and ws.application_state is WebSocketState.CONNECTED:
                code = {"expected text frame": 1003, "frame too large": 1009, REPLACED: 1000}.get(reason, 1008)
                with suppress(OSError, WebSocketDisconnect):  # the peer may have gone away
                    await ws.close(code=code, reason=reason)

    def server(self) -> uvicorn.Server:
        # Leave HTTP headroom for two connections per configured device plus 16,
        # with a floor of 64. Uvicorn doesn't apply this limit to WebSocket upgrades.
        http_limit = max(64, 2 * len(self.config.devices) + 16)
        config = uvicorn.Config(
            self.app, host=self.bind_address, port=self.port, lifespan="on", access_log=False,
            proxy_headers=False, limit_concurrency=http_limit, timeout_keep_alive=2,
            http=_DeviceHTTP, ws=_DeviceProtocol, ws_max_size=MAX_FRAME + 1, ws_per_message_deflate=False,
            ws_ping_interval=20, ws_ping_timeout=20,
        )
        _REFUSALS.owner = self._log_refusal  # one listener per process; the newest one counts
        return uvicorn.Server(config)

    async def bind(self) -> socket:
        try:
            return await bind_socket(self.bind_address, self.port)
        except OSError as error:
            raise ConfigError(f"dial_in: cannot bind {self.bind_address}:{self.port} ({error.strerror})") from None
