from __future__ import annotations

import asyncio
from collections.abc import Callable
from threading import Event

import pytest

from app.query import QueryExecutor, QueryOverloaded, QueryResponse


async def run_query[T](executor: QueryExecutor, function: Callable[[], T]) -> T:
    lease = executor.acquire()
    try:
        return await lease.run(function)
    finally:
        lease.close()


def test_overload_and_cancelled_request_hold_capacity_until_worker_exits() -> None:
    async def exercise() -> None:
        executor = QueryExecutor(1)
        started = Event()
        finish = Event()

        def blocking_query() -> str:
            started.set()
            assert finish.wait(5)
            return "finished"

        request = asyncio.create_task(run_query(executor, blocking_query))
        try:
            assert await asyncio.to_thread(started.wait, 5)
            with pytest.raises(QueryOverloaded):
                await run_query(executor, lambda: "must not run")
            request.cancel()
            with pytest.raises(asyncio.CancelledError):
                await request
            with pytest.raises(QueryOverloaded):
                await run_query(executor, lambda: "must not run after disconnect")
        finally:
            finish.set()
        for _ in range(100):
            try:
                assert await run_query(executor, lambda: "available") == "available"
                break
            except QueryOverloaded:
                await asyncio.sleep(0.01)
        else:
            pytest.fail("query capacity was not returned after worker completion")

    asyncio.run(exercise())


def test_query_exception_returns_capacity() -> None:
    async def exercise() -> None:
        executor = QueryExecutor(1)

        def broken() -> str:
            raise ValueError("query failed")

        with pytest.raises(ValueError, match="query failed"):
            await run_query(executor, broken)
        assert await run_query(executor, lambda: "available") == "available"

    asyncio.run(exercise())


def test_capacity_includes_slow_response_and_is_returned_on_send_cancellation() -> None:
    from starlette.responses import Response

    async def exercise() -> None:
        executor = QueryExecutor(1)
        lease = executor.acquire()
        body = await lease.run(lambda: b"feature response")
        response = QueryResponse(Response(body, headers={"X-Test": "preserved"}), lease)
        sending = asyncio.Event()

        async def send(message) -> None:
            if message["type"] == "http.response.body":
                sending.set()
                await asyncio.Event().wait()

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        request = asyncio.create_task(response({"type": "http", "method": "GET"}, receive, send))
        await asyncio.wait_for(sending.wait(), 5)
        try:
            assert response.body == body
            assert response.headers["x-test"] == "preserved"
            with pytest.raises(QueryOverloaded):
                executor.acquire()
        finally:
            request.cancel()
            with pytest.raises(asyncio.CancelledError):
                await request
        executor.acquire().close()

    asyncio.run(exercise())


def test_http_overload_keeps_health_and_catalog_endpoints_available(tmp_path, monkeypatch) -> None:
    import sqlite3
    from pathlib import Path

    import httpx

    from app import asgi
    from app.catalog.registry import SnapshotRegistry

    catalog = tmp_path / "catalog.sqlite"
    with sqlite3.connect(catalog) as connection:
        connection.executescript(
            (Path(__file__).parent / "fixtures/publisher_catalog.sql").read_text()
        )
    snapshots = SnapshotRegistry()
    snapshots.replace(asgi.build_snapshot(catalog))
    monkeypatch.setattr(asgi, "registry", snapshots)
    monkeypatch.setattr(asgi, "query_executor", QueryExecutor(1))
    started = Event()
    finish = Event()
    original = asgi._invoke_handler

    def blocked(function, api, request, args):
        if function is asgi.itemtypes_api.get_collection_items:
            started.set()
            assert finish.wait(5)
            return {}, 200, {"type": "FeatureCollection", "features": []}
        return original(function, api, request, args)

    monkeypatch.setattr(asgi, "_invoke_handler", blocked)

    async def exercise() -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=asgi.app), base_url="http://test"
        ) as client:
            query = asyncio.create_task(
                client.get("/collections/hifld~sample~points~v1.0.0/items?f=json")
            )
            try:
                assert await asyncio.to_thread(started.wait, 5)
                busy = await client.get("/collections/hifld~sample~points~v1.0.0/items/7?f=json")
                assert busy.status_code == 503
                assert busy.headers["retry-after"] == "1"
                assert (await client.get("/healthz")).status_code == 204
                assert (await client.get("/collections?f=json")).status_code == 200
            finally:
                finish.set()
                await query
                snapshots.close()

    asyncio.run(exercise())
