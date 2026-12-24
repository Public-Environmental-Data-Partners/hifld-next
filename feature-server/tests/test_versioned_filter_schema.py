"""The publisher's version-specific physical schema is the filter contract."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import duckdb
import pytest
from starlette.testclient import TestClient

from app import asgi
from app.catalog.registry import SnapshotRegistry


@pytest.mark.parametrize(
    ("version", "column", "other_version_column"),
    [("v1.0.0", "ID", "source_ID"), ("v1.1.0", "source_ID", "ID")],
)
def test_filter_uses_published_version_schema(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    version: str,
    column: str,
    other_version_column: str,
) -> None:
    parquet = tmp_path / "hospital.parquet"
    with duckdb.connect() as connection:
        connection.execute("LOAD spatial")
        connection.execute(
            f"COPY (SELECT 7 AS objectid, 'hospital-7' AS {column}, "
            "ST_AsWKB(ST_Point(0, 0)) AS geometry) TO ? (FORMAT PARQUET)",
            [str(parquet)],
        )

    catalog = tmp_path / "catalog.sqlite"
    with sqlite3.connect(catalog) as connection:
        fixture = Path(__file__).parent / "fixtures/publisher_catalog.sql"
        connection.executescript(fixture.read_text().replace("v1.0.0", version))
        connection.execute("UPDATE columns SET name = ? WHERE name = 'name'", [column])
        connection.execute("UPDATE assets SET href = ?", [str(parquet)])
        connection.execute("UPDATE asset_locations SET href = ?", [str(parquet)])
        connection.execute("UPDATE asset_objects SET object_key = ?", [str(parquet)])

    registry = SnapshotRegistry()
    monkeypatch.setattr(asgi, "registry", registry)
    registry.replace(asgi.build_snapshot(catalog))
    try:
        with TestClient(asgi.app) as client:
            for collection in (f"hifld~sample~points~{version}", "hifld~sample~points"):
                root = f"/collections/{collection}"
                queryables = client.get(f"{root}/queryables?f=json")
                assert queryables.status_code == 200
                assert column in queryables.json()["properties"]
                assert other_version_column not in queryables.json()["properties"]

                filtered = client.get(f"{root}/items", params={"f": "json", column: "hospital-7"})
                assert filtered.status_code == 200
                assert filtered.json()["numberMatched"] == 1
                assert filtered.json()["features"][0]["properties"][column] == "hospital-7"
                unsupported = client.get(
                    f"{root}/items", params={"f": "json", other_version_column: "hospital-7"}
                )
                assert unsupported.status_code == 400
    finally:
        registry.close()
