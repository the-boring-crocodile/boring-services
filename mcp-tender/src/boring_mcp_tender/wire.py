"""The wire v1 envelope and bounded queue used by Ferry and Tender."""
from __future__ import annotations

import json
import math
import re
from collections import deque
from dataclasses import dataclass
from typing import Any, TypeVar, get_args

import anyio
import anyio.lowlevel
from anyio.abc import ObjectReceiveStream
from mcp_types import JSONRPCError, JSONRPCNotification, JSONRPCRequest, JSONRPCResponse, LoggingLevel


MAX_FRAME = 1 << 20  # UTF-8 bytes, including the envelope
MAX_NOTIFICATION_FRAME = 64 << 10
MAX_STREAMS = 32
QUEUE_SIZE = 64
MAX_STREAM_QUEUE_BYTES = 4 << 20
MAX_LINE_QUEUE_BYTES = 16 << 20
MAX_LATE_FRAMES = 1000
CALL_BUDGET_META = "org.boringpond/remainingCallMs"
CALL_BUDGET_HEADER = "pond-budget-ms"
_LOG_LEVELS = get_args(LoggingLevel)
# The device credential on the wire: `Authorization: Bearer <token>` (RFC 6750 token68).
# Ferry's listener and the device agent both use this grammar.
BEARER = re.compile(rb"bearer +([A-Za-z0-9._~+/\-]+=*)", re.IGNORECASE)


class FrameError(ValueError):
    """Invalid wire data. Reasons do not include frame contents."""


def _check_frame(frame: Any) -> dict[str, Any]:
    if isinstance(frame, dict) and len(frame) == 2:
        number = frame.get("stream")
        if type(number) is int and number > 0 and number % 2 == 0:
            if (isinstance(frame.get("open"), str) or isinstance(frame.get("message"), dict)
                    or frame.get("end") is True):
                return frame
    raise FrameError("invalid frame")


def _check_text(text: str) -> int:
    if not isinstance(text, str):
        raise FrameError("expected text frame")
    if len(text) > MAX_FRAME:
        raise FrameError("frame too large")
    try:
        size = len(text) if text.isascii() else len(text.encode("utf-8"))
    except UnicodeEncodeError:
        raise FrameError("invalid UTF-8") from None
    if size > MAX_FRAME:
        raise FrameError("frame too large")
    return size


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("duplicate JSON key")
        obj[key] = value
    return obj


def _invalid_constant(_constant: str) -> Any:
    raise ValueError("not a JSON number")


def encode_frame(frame: dict[str, Any]) -> str:
    """Encode a v1 envelope. Direction and JSON-RPC semantics are checked separately."""
    _check_frame(frame)
    try:
        text = json.dumps(frame, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    except (TypeError, ValueError, RecursionError):
        raise FrameError("invalid JSON") from None
    _check_text(text)
    return text


def encode_message(number: int, message: JSONRPCRequest | JSONRPCNotification | JSONRPCResponse | JSONRPCError) -> str:
    """One JSON-RPC message as a v1 `message` frame; the one serialization both peers use.
    Unset optional fields are left out; null values inside params and results are kept."""
    raw = message.model_dump(mode="json", by_alias=True, exclude_none=True)
    if isinstance(message, JSONRPCError):
        raw["id"] = message.id  # nullable but required on the wire
    return encode_frame({"stream": number, "message": raw})


def _check_unicode(value: Any) -> None:
    if isinstance(value, str):
        value.encode("utf-8")
    elif isinstance(value, dict):
        for key, item in value.items():
            key.encode("utf-8")
            _check_unicode(item)
    elif isinstance(value, list):
        for item in value:
            _check_unicode(item)


def _decode_frame(text: str) -> tuple[dict[str, Any], int]:
    size = _check_text(text)
    try:
        frame = json.loads(text, object_pairs_hook=_unique_keys, parse_constant=_invalid_constant)
        # The input was UTF-8, but escapes can introduce lone surrogates.
        if r"\ud" in text or r"\uD" in text:
            _check_unicode(frame)
    except UnicodeEncodeError:
        raise FrameError("invalid UTF-8") from None
    except (ValueError, RecursionError):
        raise FrameError("invalid JSON") from None
    return _check_frame(frame), size


def decode_frame(text: str) -> dict[str, Any]:
    """Decode a v1 envelope without applying either peer's direction rules."""
    return _decode_frame(text)[0]


def _is_number(value: Any) -> bool:
    return type(value) is int or (type(value) is float and math.isfinite(value))


def _check_notification(msg: JSONRPCNotification) -> None:
    params = msg.params or {}
    if msg.method == "notifications/progress":
        if (type(params.get("progressToken")) not in (str, int)
                or not _is_number(params.get("progress"))
                or ("total" in params and not _is_number(params["total"]))
                or ("message" in params and not isinstance(params["message"], str))):
            raise FrameError("invalid notification params")
    elif msg.method == "notifications/message":
        if params.get("level") not in _LOG_LEVELS or "data" not in params:
            raise FrameError("invalid notification params")
    else:
        raise FrameError("device notification")


@dataclass
class QueueBudget:
    used: int = 0


T = TypeVar('T')


class Inbox(ObjectReceiveStream[T]):
    """Charge each item until it is actually read or discarded, even after end."""

    def __init__(self, budget: QueueBudget, *, max_items: int = QUEUE_SIZE,
                 max_bytes: int = MAX_STREAM_QUEUE_BYTES, max_line_bytes: int = MAX_LINE_QUEUE_BYTES) -> None:
        self._budget = budget
        self._max_items = max_items
        self._max_bytes = max_bytes
        self._max_line_bytes = max_line_bytes
        self._items: deque[tuple[T, int]] = deque()
        self._bytes = 0
        self._ready = anyio.Event()
        self._ended = self._closed = False

    def put(self, item: T, size: int) -> None:
        if self._closed:
            raise anyio.BrokenResourceError
        if len(self._items) >= self._max_items or self._bytes + size > self._max_bytes:
            raise anyio.WouldBlock
        if self._budget.used + size > self._max_line_bytes:
            raise FrameError("line queue byte limit exceeded")
        self._items.append((item, size))
        self._bytes += size
        self._budget.used += size
        self._ready.set()

    async def receive(self) -> T:
        await anyio.lowlevel.checkpoint()
        while True:
            if self._closed:
                raise anyio.ClosedResourceError
            if self._items:
                item, size = self._items.popleft()
                self._bytes -= size
                self._budget.used -= size
                return item
            if self._ended:
                raise anyio.EndOfStream
            if self._ready.is_set():
                self._ready = anyio.Event()
            await self._ready.wait()

    def finish(self) -> None:
        self._ended = True
        self._ready.set()

    def close(self) -> None:
        self._closed = True
        self._items.clear()
        self._budget.used -= self._bytes
        self._bytes = 0
        self._ready.set()

    async def aclose(self) -> None:
        self.close()
