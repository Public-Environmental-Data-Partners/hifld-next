from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from app.catalog.cache import managed_catalog_cache


def test_startup_reclaims_only_stale_catalog_snapshots(tmp_path: Path) -> None:
    stale = tmp_path / "catalog-candidate-stale.sqlite"
    stale.write_bytes(b"abandoned snapshot")
    unrelated = tmp_path / "unrelated.sqlite"
    unrelated.write_bytes(b"keep")
    similar = tmp_path / "catalog-candidate-stale.sqlite.backup"
    similar.write_bytes(b"keep")
    directory = tmp_path / "catalog-candidate-directory.sqlite"
    directory.mkdir()
    linked = tmp_path / "catalog-candidate-linked.sqlite"
    linked.symlink_to(unrelated)

    with managed_catalog_cache(tmp_path):
        assert not stale.exists()
        assert unrelated.read_bytes() == b"keep"
        assert similar.read_bytes() == b"keep"
        assert directory.is_dir()
        assert linked.is_symlink()


def test_second_process_cannot_remove_active_snapshot(tmp_path: Path) -> None:
    with managed_catalog_cache(tmp_path):
        active = tmp_path / "catalog-candidate-active.sqlite"
        active.write_bytes(b"live snapshot")
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                "from pathlib import Path; "
                "from app.catalog.cache import managed_catalog_cache; "
                "\nwith managed_catalog_cache(Path(__import__('sys').argv[1])): pass",
                str(tmp_path),
            ],
            env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])},
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode != 0
        assert "already in use" in result.stderr
        assert active.read_bytes() == b"live snapshot"


def test_lock_is_released_after_context_exit(tmp_path: Path) -> None:
    cache = tmp_path / "new-cache"
    with pytest.raises(ValueError, match="startup failed"), managed_catalog_cache(cache):
        raise ValueError("startup failed")

    with managed_catalog_cache(cache):
        pass


def test_process_exit_releases_lock_and_next_start_reclaims_snapshot(tmp_path: Path) -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import os, sys; from pathlib import Path; "
            "from app.catalog.cache import managed_catalog_cache; "
            "\nwith managed_catalog_cache(Path(sys.argv[1])):"
            "\n (Path(sys.argv[1]) / 'catalog-candidate-crashed.sqlite').write_bytes(b'snapshot')"
            "\n os._exit(137)",
            str(tmp_path),
        ],
        env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 137, result.stderr
    assert list(tmp_path.glob("catalog-candidate-*.sqlite"))
    with managed_catalog_cache(tmp_path):
        assert list(tmp_path.glob("catalog-candidate-*.sqlite")) == []
