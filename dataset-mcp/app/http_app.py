"""ASGI assembly for MCP, tile, static asset, and health endpoints."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.types import ASGIApp, Receive, Scope, Send

from app.argument_diagnostics import ArgumentIngressDiagnostics
from app.catalog.client import catalog_request_scope
from app.http.disconnect import serve_connected_tile
from app.http.mcp_ingress import DEFAULT_MAX_REQUEST_BYTES, McpIngress
from app.http.queries import QueryHttpService, create_query_router
from app.http.tiles import TileService, create_tile_router
from app.mcp_server import AppDependencies, UIResourceConfig, create_mcp_server

type LifecycleAction = Callable[[], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class HttpDependencies:
    tools: AppDependencies
    startup: tuple[LifecycleAction, ...] = ()
    shutdown: tuple[LifecycleAction, ...] = ()
    tile_service: TileService | None = None
    tile_timeout_seconds: float = 60.0
    query_service: QueryHttpService | None = None
    webapp_origins: tuple[str, ...] = ()
    mcp_allowed_hosts: tuple[str, ...] | None = None
    mcp_allowed_origins: tuple[str, ...] | None = None


class ConcurrencyLimiter:
    """Fail-fast bounds for tile and non-tile query execution."""

    def __init__(self, app: ASGIApp, maximum: int) -> None:
        self._app = app
        # Bound HTTP waiters independently of execution. One map query gets at
        # most `maximum` slots, leaving room for seven other query identities.
        # Actual SQL remains bounded by the worker pool and tile-cache admission.
        self._tile_semaphore = asyncio.Semaphore(maximum * 8)
        self._query_semaphore = asyncio.Semaphore(maximum)
        self._maximum_per_tile_query = maximum
        self._tile_queries: dict[str, int] = {}

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        semaphore = self._semaphore_for(scope)
        if semaphore is not None:
            tile_key = self._tile_query_key(scope) if semaphore is self._tile_semaphore else None
            if semaphore.locked() or (
                tile_key is not None
                and self._tile_queries.get(tile_key, 0) >= self._maximum_per_tile_query
            ):
                response = JSONResponse(
                    status_code=503,
                    content={
                        "code": "server_overloaded",
                        "message": "The server is handling too many expensive requests.",
                    },
                    headers={
                        "Access-Control-Allow-Origin": "*",
                        "Cache-Control": "no-store",
                        "Retry-After": "1",
                    },
                )
                await response(scope, receive, send)
                return
            await semaphore.acquire()
            if tile_key is not None:
                self._tile_queries[tile_key] = self._tile_queries.get(tile_key, 0) + 1
            try:
                if semaphore is self._tile_semaphore and scope.get("method") == "GET":
                    await serve_connected_tile(self._app, scope, receive, send)
                else:
                    await self._app(scope, receive, send)
            finally:
                semaphore.release()
                if tile_key is not None:
                    remaining = self._tile_queries[tile_key] - 1
                    if remaining:
                        self._tile_queries[tile_key] = remaining
                    else:
                        del self._tile_queries[tile_key]
            return
        await self._app(scope, receive, send)

    @staticmethod
    def _tile_query_key(scope: Scope) -> str:
        parts = scope.get("path", "").split("/")
        if len(parts) == 6 and parts[1] == "tiles":
            return parts[2]
        if len(parts) == 8 and parts[1:3] == ["api", "queries"]:
            return parts[3]
        return "legacy"

    def _semaphore_for(self, scope: Scope) -> asyncio.Semaphore | None:
        if scope["type"] != "http" or scope.get("method") == "OPTIONS":
            return None
        path = scope.get("path", "")
        path_parts = path.split("/")
        if path.startswith("/tiles/") or (
            len(path_parts) > 5
            and path_parts[1:3] == ["api", "queries"]
            and path_parts[4] == "tiles"
        ):
            return self._tile_semaphore
        if (
            path == "/mcp"
            or path.startswith("/mcp/")
            or path == "/api/queries"
            or path.startswith("/api/queries/")
        ):
            return self._query_semaphore
        return None


class McpPathCanonicalizer:
    """Serve the optional trailing slash without an HTTP redirect."""

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope.get("path") == "/mcp/":
            scope = dict(scope)
            scope["path"] = "/mcp"
            scope["raw_path"] = b"/mcp"
        await self._app(scope, receive, send)


class CatalogRequestScope:
    """Keep source/collection resolution reuse isolated to an ASGI request."""

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        with catalog_request_scope():
            await self._app(scope, receive, send)


class AssetHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        response = await call_next(request)
        if request.url.path.startswith("/assets/"):
            if request.url.path.endswith("/maplibre-gl-worker.cjs"):
                response.headers["Content-Type"] = "text/javascript"
            response.headers["Access-Control-Allow-Origin"] = "*"
            response.headers["Cross-Origin-Resource-Policy"] = "cross-origin"
        return response


class LazyProductionApplication:
    """Delay environment parsing until ASGI startup while remaining import-safe."""

    def __init__(self) -> None:
        self._application: ASGIApp | None = None
        self._lock = asyncio.Lock()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if self._application is None:
            async with self._lock:
                if self._application is None:
                    from app.production import create_production_app

                    self._application = create_production_app()
        await self._application(scope, receive, send)


def create_http_app(
    dependencies: AppDependencies | HttpDependencies,
    *,
    ui_html: str | None = None,
    resource_config: UIResourceConfig | None = None,
    assets_directory: Path | None = None,
    max_concurrency: int = 8,
    max_request_bytes: int = DEFAULT_MAX_REQUEST_BYTES,
) -> FastAPI:
    """Create a single lifespan for stateless MCP and sibling HTTP routes."""
    if max_concurrency < 1:
        raise ValueError("max_concurrency must be at least one")
    if isinstance(dependencies, HttpDependencies):
        http_dependencies = dependencies
    else:
        http_dependencies = HttpDependencies(tools=dependencies)
    mcp = create_mcp_server(
        http_dependencies.tools, ui_html=ui_html, resource_config=resource_config
    )
    # FastMCP v3 applies the stateless setting on the ASGI factory, not FastMCP().
    mcp_asgi = mcp.http_app(
        "/mcp",
        stateless_http=True,
        host_origin_protection="auto",
        allowed_hosts=(
            list(http_dependencies.mcp_allowed_hosts)
            if http_dependencies.mcp_allowed_hosts is not None
            else None
        ),
        allowed_origins=(
            list(http_dependencies.mcp_allowed_origins)
            if http_dependencies.mcp_allowed_origins is not None
            else None
        ),
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncGenerator[None, None]:
        async with mcp_asgi.lifespan(mcp_asgi):
            try:
                for startup in http_dependencies.startup:
                    await startup()
                yield
            finally:
                for shutdown in reversed(http_dependencies.shutdown):
                    await shutdown()

    app = FastAPI(lifespan=lifespan)
    app.add_middleware(McpPathCanonicalizer)
    app.add_middleware(AssetHeadersMiddleware)
    app.add_middleware(McpIngress, maximum_bytes=max_request_bytes)
    # Cancel the whole response-wrapper task on disconnect. Putting the limiter
    # inside BaseHTTPMiddleware makes intentional cancellation look like a
    # missing response to that middleware.
    app.add_middleware(ConcurrencyLimiter, maximum=max_concurrency)
    app.add_middleware(ArgumentIngressDiagnostics)
    app.add_middleware(CatalogRequestScope)

    async def invalid_request(_: Request, __: Exception) -> JSONResponse:
        return JSONResponse(
            status_code=400,
            content={"error": {"code": "invalid_request", "message": "request validation failed"}},
        )

    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    app.add_exception_handler(ValueError, invalid_request)
    app.add_api_route("/healthz", healthz, methods=["GET"])
    if http_dependencies.tile_service is None:

        async def missing_tile(z: int, x: int, y: int) -> Response:
            del z, x, y
            return Response(status_code=404)

        app.add_api_route("/tiles/{z}/{x}/{y}.mvt", missing_tile, methods=["GET"])
    else:
        app.include_router(
            create_tile_router(
                http_dependencies.tile_service,
                timeout_seconds=http_dependencies.tile_timeout_seconds,
            )
        )
    if http_dependencies.query_service is not None:
        app.include_router(
            create_query_router(
                http_dependencies.query_service,
                webapp_origins=http_dependencies.webapp_origins,
                tile_timeout_seconds=http_dependencies.tile_timeout_seconds,
            )
        )

    static_root = assets_directory or Path(__file__).parent.parent / "ui" / "dist"
    if not static_root.is_dir():
        raise FileNotFoundError(f"built UI assets directory does not exist: {static_root}")
    app.mount("/assets", StaticFiles(directory=static_root), name="assets")

    app.mount("", mcp_asgi, name="mcp")
    return app


app: ASGIApp = LazyProductionApplication()
