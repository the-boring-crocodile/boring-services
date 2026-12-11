"""Local Streamable HTTP transport. Ferry's SDK client owns MCP negotiation."""
from __future__ import annotations

import base64
import re
from time import monotonic
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import anyio
import httpx2
from anyio.abc import ObjectSendStream, TaskGroup
from mcp_types import (
    INTERNAL_ERROR, INVALID_REQUEST, METHOD_NOT_FOUND, PROTOCOL_VERSION_META_KEY,
    ErrorData, JSONRPCError, JSONRPCMessage, JSONRPCNotification, JSONRPCRequest, JSONRPCResponse, RequestId,
    jsonrpc_message_adapter,
)
from pydantic import ValidationError

from .config import HttpBackend
from .wire import CALL_BUDGET_HEADER, MAX_FRAME

SESSION = "Mcp-Session-Id"
VERSION = "MCP-Protocol-Version"
NAME_FIELD = {"tools/call": "name", "prompts/get": "name", "resources/read": "uri"}
MEDIA_TYPES = "application/json, text/event-stream"
MAX_REDIRECTS = 5


class _DispatchExpired(Exception):
    def __init__(self, *, sent: bool) -> None:
        self.sent = sent


def _http_name(value: str) -> str:
    if (re.fullmatch(r"[ -~]*", value) and value == value.strip()
            and not re.fullmatch(r"=\?base64\?.*\?=", value)):
        return value
    return f"=?base64?{base64.b64encode(value.encode()).decode('ascii')}?="


def _result(id: RequestId, code: int, message: str) -> JSONRPCError:
    return JSONRPCError(jsonrpc="2.0", id=id, error=ErrorData(code=code, message=message))


async def _body(response: httpx2.Response) -> bytes:
    result = bytearray()
    async for chunk in response.aiter_bytes(chunk_size=8192):
        result.extend(chunk)
        if len(result) > MAX_FRAME:
            raise ValueError("local HTTP response too large")
    return bytes(result)


class HttpSession:
    def __init__(self, client: httpx2.AsyncClient, backend: HttpBackend, tasks: TaskGroup,
                 output: ObjectSendStream[JSONRPCMessage]) -> None:
        self.client = client
        self.backend = backend
        self.tasks = tasks
        self.output = output
        self.session_id: str | None = None
        self.legacy_version: str | None = None
        self.pending: dict[RequestId, anyio.CancelScope] = {}

    def _headers(self, message: JSONRPCMessage | None = None) -> dict[str, str]:
        headers = {**self.backend.headers, "Accept": MEDIA_TYPES}
        if self.session_id:
            headers[SESSION] = self.session_id
        params = message.params if isinstance(message, (JSONRPCRequest, JSONRPCNotification)) else None
        metadata = (params or {}).get("_meta")
        version = metadata.get(PROTOCOL_VERSION_META_KEY) if isinstance(metadata, dict) else None
        if isinstance(version, str) and isinstance(message, (JSONRPCRequest, JSONRPCNotification)):
            headers[VERSION] = version
            headers["Mcp-Method"] = message.method
            name_key = NAME_FIELD.get(message.method)
            name = (params or {}).get(name_key)
            if isinstance(name, str):
                headers["Mcp-Name"] = _http_name(name)
        elif self.legacy_version:
            headers[VERSION] = self.legacy_version
        return headers

    @asynccontextmanager
    async def _request(self, method: str, headers: dict[str, str],
                       message: JSONRPCMessage | None = None, *,
                       deadline: float | None = None) -> AsyncIterator[httpx2.Response]:
        kwargs = {}
        if message is not None:
            body = message.model_dump(mode="json", by_alias=True, exclude_none=True)
            if isinstance(message, JSONRPCError):
                body["id"] = message.id
            kwargs["json"] = body
        request = self.client.build_request(method, self.backend.url, headers=headers, **kwargs)
        origin = (request.url.scheme, request.url.host, request.url.port)
        for hop in range(MAX_REDIRECTS + 1):
            if deadline is not None:
                milliseconds = int((deadline - monotonic()) * 1000)
                if milliseconds <= 0:
                    # A budgeted GET resumes a POST whose response stream ended.
                    raise _DispatchExpired(sent=hop > 0 or method == "GET")
                request.headers[CALL_BUDGET_HEADER] = str(milliseconds)
            response = await self.client.send(request, stream=True, follow_redirects=False)
            try:
                following = response.next_request
                if following is None:
                    yield response
                    return
                target = following.url
                if (target.scheme, target.host, target.port) != origin or target.username or target.password:
                    raise ValueError("local HTTP redirect left its origin")
                request = following
            finally:
                await response.aclose()
        raise ValueError("too many local HTTP redirects")

    async def _deliver(self, msg: JSONRPCMessage, request: JSONRPCRequest | None) -> bool:
        final = (request is not None and isinstance(msg, (JSONRPCResponse, JSONRPCError))
                 and msg.id == request.id)
        if final and request.method == "initialize" and isinstance(msg, JSONRPCResponse):
            version = msg.result.get("protocolVersion")
            if isinstance(version, str):
                self.legacy_version = version
        await self.output.send(msg)
        return final

    async def _sse(self, response: httpx2.Response, request: JSONRPCRequest | None = None,
                   event_id: list[str] | None = None) -> bool:
        async for event in httpx2.EventSource(response):
            if event_id is not None and event.id:
                event_id[:] = [event.id]
            if event.event != "message" or not event.data:
                continue
            if len(event.data.encode("utf-8")) > MAX_FRAME:
                raise ValueError("local HTTP event too large")
            msg = jsonrpc_message_adapter.validate_json(event.data)
            if await self._deliver(msg, request):
                return True
        return False

    async def _listen(self) -> None:
        # Legacy session servers can send a request on their GET stream.
        try:
            async with self._request("GET", self._headers()) as response:
                if response.is_success and response.headers.get("content-type", "").startswith("text/event-stream"):
                    await self._sse(response)
        except (httpx2.HTTPError, ValueError):
            return  # Optional in legacy Streamable HTTP; POST still works.

    async def _post(self, request: JSONRPCRequest, scope: anyio.CancelScope,
                    headers: dict[str, str], deadline: float | None) -> None:
        try:
            with scope:
                if not await self._reply(request, headers, deadline):
                    raise ValueError("local HTTP response ended")
        finally:
            self.pending.pop(request.id, None)

    async def _reply(self, request: JSONRPCRequest, headers: dict[str, str], deadline: float | None) -> bool:
        try:
            return await self._http_reply(request, headers, deadline)
        except _DispatchExpired as error:
            if error.sent:
                outcome = {"status": "failed", "code": "timeout", "effects": "unknown",
                           "message": "local HTTP budget expired after dispatch"}
            else:
                outcome = {"status": "refused", "code": "not_admitted",
                           "message": "no time left for local HTTP dispatch; nothing was sent"}
            reply = JSONRPCResponse(jsonrpc="2.0", id=request.id, result={
                "isError": True, "content": [], "structuredContent": outcome,
            })
            return await self._deliver(reply, request)

    async def _http_reply(self, request: JSONRPCRequest, headers: dict[str, str], deadline: float | None) -> bool:
        event_id: list[str] = []
        async with self._request("POST", headers, request, deadline=deadline) as response:
            if not response.is_success:
                try:
                    msg = jsonrpc_message_adapter.validate_json(await _body(response))
                    if isinstance(msg, JSONRPCError) and msg.id == request.id:
                        return await self._deliver(msg, request)
                except ValidationError:
                    pass
                if response.status_code == 404:
                    code = INVALID_REQUEST if self.session_id else METHOD_NOT_FOUND
                else:
                    code = INTERNAL_ERROR
                return await self._deliver(_result(request.id, code, "Local HTTP request refused"), request)
            if request.method == "initialize":
                self.session_id = response.headers.get(SESSION)
            content = response.headers.get("content-type", "").lower()
            if content.startswith("application/json"):
                msg = jsonrpc_message_adapter.validate_json(await _body(response))
                return await self._deliver(msg, request)
            if content.startswith("text/event-stream"):
                if await self._sse(response, request, event_id):
                    return True
        if self.legacy_version and event_id:
            # Resume the legacy response stream only. Never resend a tool POST.
            async with self._request("GET", {**headers, "Last-Event-ID": event_id[0]}, deadline=deadline) as response:
                if response.is_success and response.headers.get("content-type", "").startswith("text/event-stream"):
                    return await self._sse(response, request)
        return False

    async def send(self, message: JSONRPCMessage, *, deadline: float | None = None) -> None:
        headers = self._headers(message)
        if isinstance(message, JSONRPCRequest):
            scope = self.pending[message.id] = anyio.CancelScope()
            self.tasks.start_soon(self._post, message, scope, headers, deadline)
            return
        if isinstance(message, JSONRPCNotification) and message.method == "notifications/cancelled":
            request_id = (message.params or {}).get("requestId")
            if type(request_id) in (int, str) and (scope := self.pending.get(request_id)) is not None:
                scope.cancel()
            if not self.legacy_version:
                return  # Modern HTTP cancellation is response stream closure.
        async with self._request("POST", headers, message) as response:
            if not response.is_success:
                raise ValueError("local HTTP refused a notification or reply")
        if isinstance(message, JSONRPCNotification) and message.method == "notifications/initialized" and self.session_id:
            self.tasks.start_soon(self._listen)

    async def close(self) -> None:
        if self.session_id:
            with anyio.move_on_after(2, shield=True):
                try:
                    async with self._request("DELETE", self._headers()):
                        pass
                except (httpx2.HTTPError, ValueError):
                    pass


@asynccontextmanager
async def open_http(backend: HttpBackend) -> AsyncIterator[tuple[HttpSession, AsyncIterator[JSONRPCMessage]]]:
    writer, reader = anyio.create_memory_object_stream[JSONRPCMessage](0)
    # This HTTP client belongs to one MCP relay, including any legacy session.
    # Connections and cookies survive its requests and end with the relay.
    async with httpx2.AsyncClient(trust_env=False, timeout=httpx2.Timeout(125, connect=10)) as client, writer, reader:
        session = None
        try:
            async with anyio.create_task_group() as tasks:
                session = HttpSession(client, backend, tasks, writer)
                try:
                    yield session, reader
                finally:
                    tasks.cancel_scope.cancel()
        finally:
            if session is not None:
                await session.close()
