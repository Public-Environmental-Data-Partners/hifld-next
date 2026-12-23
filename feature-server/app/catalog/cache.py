"""Exclusive lifetime ownership and crash recovery for downloaded catalogs."""

from __future__ import annotations

import fcntl
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def managed_catalog_cache(directory: Path) -> Iterator[None]:
    """Reclaim abandoned snapshots while excluding other live cache owners.

    Hold this context for the entire catalog lifetime, including shutdown. The
    lock file stays in place so all owners lock the same inode; the OS releases
    ownership even when a process exits without running cleanup.
    """
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / ".catalog-cache.lock").open("a+b") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError(f"catalog cache directory is already in use: {directory}") from error
        try:
            for candidate in directory.glob("catalog-candidate-*.sqlite"):
                if candidate.is_file() and not candidate.is_symlink():
                    candidate.unlink()
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
