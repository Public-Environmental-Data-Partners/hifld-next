"""Bound MCP request buffering and keep protocol responses out of HTTP caches."""

from pydantic import JsonValue, TypeAdapter, ValidationError
from starlette.datastructures import MutableHeaders
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

_JSON = TypeAdapter[JsonValue](JsonValue)
DEFAULT_MAX_REQUEST_BYTES = 1024 * 1024


class McpIngress:
    def __init__(self, app: ASGIApp, maximum_bytes: int) -> None:
        if maximum_bytes < 1:
            raise ValueError("maximum_bytes must be positive")
        self._app = app
        self._maximum_bytes = maximum_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope.get("path") not in {"/mcp", "/mcp/"}:
            await self._app(scope, receive, send)
            return

        async def send_uncached(message: Message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)["Cache-Control"] = "no-store, no-transform"
            await send(message)

        if scope.get("method") != "POST":
            await self._app(scope, receive, send_uncached)
            return

        body = bytearray()
        try:
            async for chunk in Request(scope, receive).stream():
                if len(body) + len(chunk) > self._maximum_bytes:
                    await JSONResponse(
                        status_code=413,
                        content={
                            "code": "request_too_large",
                            "message": "MCP request exceeds the configured body limit.",
                        },
                    )(scope, receive, send_uncached)
                    return
                body.extend(chunk)
        except ClientDisconnect:
            return

        try:
            payload = _JSON.validate_json(body)
        except (ValidationError, RecursionError):
            # The SDK owns JSON and protocol validation beyond the null-ID ambiguity.
            payload = None
        if isinstance(payload, dict) and "method" in payload and "id" in payload:
            if payload["id"] is None:
                # The SDK's union otherwise accepts this request as a notification.
                await JSONResponse(
                    status_code=400,
                    content={
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32600, "message": "Request IDs must not be null."},
                    },
                )(scope, receive, send_uncached)
                return
        del payload

        replayed = False

        async def receive_body() -> Message:
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": bytes(body), "more_body": False}
            return await receive()

        await self._app(scope, receive_body, send_uncached)
