"""Exercise the public MCP transport, including its SDK notification distinction."""

from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
from starlette.types import Message, Receive, Scope, Send

from app.http.mcp_ingress import McpIngress
from app.http_app import create_http_app
from tests.test_http_app import _dependencies

HEADERS = {"Accept": "application/json, text/event-stream"}
INITIALIZE = {
    "jsonrpc": "2.0",
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-11-25",
        "capabilities": {},
        "clientInfo": {"name": "transport-regression", "version": "1"},
    },
}


@pytest.mark.asyncio
async def test_null_request_id_is_not_silently_accepted_as_notification(tmp_path: Path) -> None:
    app = create_http_app(_dependencies(), ui_html="<html/>", assets_directory=tmp_path)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.post("/mcp", headers=HEADERS, json={**INITIALIZE, "id": None})
            assert response.status_code == 400
            assert response.json() == {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32600, "message": "Request IDs must not be null."},
            }
            notification = await client.post(
                "/mcp/",
                headers=HEADERS,
                json={"jsonrpc": "2.0", "method": "notifications/initialized"},
            )
            assert notification.status_code == 202
            assert notification.content == b""


@pytest.mark.asyncio
@pytest.mark.parametrize("request_id", [0, "initialize-1"])
async def test_valid_requests_are_not_cached(request_id: int | str, tmp_path: Path) -> None:
    app = create_http_app(_dependencies(), ui_html="<html/>", assets_directory=tmp_path)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.post(
                "/mcp/", headers=HEADERS, json={**INITIALIZE, "id": request_id}
            )
            assert response.status_code == 200
            assert "no-store" in response.headers["cache-control"]
            assert '"protocolVersion"' in response.text


@pytest.mark.asyncio
async def test_default_body_limit_applies_without_content_length(tmp_path: Path) -> None:
    app = create_http_app(_dependencies(), ui_html="<html/>", assets_directory=tmp_path)

    async def chunks() -> AsyncIterator[bytes]:
        yield b'{"jsonrpc":"2.0","method":"notifications/initialized","params":{"padding":"'
        for _ in range(17):
            yield b"x" * (64 * 1024)
        yield b'"}}'

    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.post(
                "/mcp", headers={**HEADERS, "Content-Type": "application/json"}, content=chunks()
            )
            assert response.status_code == 413
            assert "no-store" in response.headers["cache-control"]


@pytest.mark.asyncio
@pytest.mark.parametrize("extra_bytes, status", [(0, 202), (1, 413)])
@pytest.mark.parametrize("chunked", [False, True])
async def test_configured_limit_checks_actual_bytes_at_boundary(
    extra_bytes: int, status: int, chunked: bool, tmp_path: Path
) -> None:
    app = create_http_app(
        _dependencies(), ui_html="<html/>", assets_directory=tmp_path, max_request_bytes=256
    )
    notification = b'{"jsonrpc":"2.0","method":"notifications/initialized"}'
    body = notification + b" " * (256 + extra_bytes - len(notification))

    async def chunks() -> AsyncIterator[bytes]:
        for offset in range(0, len(body), 13):
            yield body[offset : offset + 13]

    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.post(
                "/mcp",
                headers={**HEADERS, "Content-Type": "application/json"},
                content=chunks() if chunked else body,
            )
            assert response.status_code == status
            assert "no-store" in response.headers["cache-control"]


@pytest.mark.asyncio
async def test_sdk_still_handles_invalid_json_and_other_routes_are_unchanged(
    tmp_path: Path,
) -> None:
    app = create_http_app(_dependencies(), ui_html="<html/>", assets_directory=tmp_path)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.post(
                "/mcp", headers={**HEADERS, "Content-Type": "application/json"}, content=b"{"
            )
            assert response.status_code == 400
            assert response.json()["error"]["code"] == -32700
            health = await client.get("/healthz")
            assert health.status_code == 200
            assert "cache-control" not in health.headers


@pytest.mark.asyncio
async def test_disconnect_during_body_read_does_not_dispatch_or_send_response() -> None:
    called = False
    responses: list[Message] = []

    async def application(scope: Scope, receive: Receive, send: Send) -> None:
        nonlocal called
        called = True

    async def disconnect() -> Message:
        return {"type": "http.disconnect"}

    middleware = McpIngress(application, maximum_bytes=256)
    await middleware(
        {"type": "http", "method": "POST", "path": "/mcp", "headers": []},
        disconnect,
        _append_response(responses),
    )
    assert not called
    assert responses == []


def _append_response(responses: list[Message]) -> Send:
    async def send(message: Message) -> None:
        responses.append(message)

    return send
