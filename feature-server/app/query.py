"""Bound query workers without queuing work behind a saturated process."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from threading import BoundedSemaphore

from starlette.responses import Response
from starlette.types import Receive, Scope, Send


class QueryOverloaded(Exception):
    """All query workers are occupied, including work from disconnected callers."""


class QueryExecutor:
    def __init__(self, concurrency: int) -> None:
        self._capacity = BoundedSemaphore(concurrency)

    def acquire(self) -> QueryLease:
        if not self._capacity.acquire(blocking=False):
            raise QueryOverloaded
        return QueryLease(self._capacity.release)


class QueryLease:
    """Hold capacity through worker completion and response transmission."""

    def __init__(self, release: Callable[[], None]) -> None:
        self._release = release
        self._closed = False
        self._running = False

    async def run[T](self, function: Callable[[], T]) -> T:
        future = asyncio.get_running_loop().run_in_executor(None, function)
        self._running = True

        def completed(result: asyncio.Future[T]) -> None:
            if not result.cancelled():
                result.exception()
            self._running = False
            if self._closed:
                self._release()

        future.add_done_callback(completed)
        return await asyncio.shield(future)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if not self._running:
            self._release()


class QueryResponse(Response):
    def __init__(self, response: Response, lease: QueryLease) -> None:
        super().__init__(
            response.body,
            status_code=response.status_code,
            media_type=response.media_type,
            background=response.background,
        )
        self.raw_headers = response.raw_headers
        self._lease = lease

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._lease.close()
