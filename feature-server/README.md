# HIFLD Next feature server

This service exposes catalog-approved spatial GeoParquet through OGC API - Features.
It reads `_catalog/catalog.sqlite` as a publisher-owned, immutable snapshot and never
accepts client-supplied storage paths or SQL.

Feature queryables come from the catalog's version-specific column dictionary.
The publisher must describe the final GeoParquet column names and types, including
conversion renames, rather than copying a source-format dictionary. Queryables
never open remote data files. Correct schema metadata through a new immutable
catalog release; do not rewrite old data objects or rename fields at request time.

Reads support
offset/limit pagination, CRS84 bounding boxes, scalar property equality filters,
and native or revision-bound generated feature IDs. CQL expressions are not
implemented and must be rejected, not silently treated as unfiltered requests.
The service is read-only; only implemented capabilities are advertised.

`FEATURE_SERVER_STORAGE_LOCATIONS` is a JSON registry keyed by the catalog's
storage-location slug. Each entry is either a public GCS location
(`{"type":"gcs","bucket":"...","prefix":"hifld"}`) or a SeaweedFS
location (`{"type":"seaweedfs","bucket":"...","prefix":"hifld",
"endpoint_url":"https://..."}`). The process resolves only catalog object keys
through this registry; no client supplies a URI, endpoint, or credential. This
is the same storage boundary used by Dataset MCP.

`pygeoapi==0.24.0` and `duckdb==1.5.5` are intentionally exact pins. Build the image
to preinstall DuckDB `httpfs` and `spatial`; requests only `LOAD` those extensions.

Run checks:

```sh
uv sync --all-groups
uv run ruff check .
uv run ruff format --check .
uv run pyright
uv run basedpyright
uv run pytest
```

Required environment includes `FEATURE_SERVER_STORAGE_LOCATIONS` and either
`FEATURE_SERVER_CATALOG_URL` (direct compatibility mode) or
`FEATURE_SERVER_CATALOG_POINTER_URL` (the preferred immutable-release mode).
When a pointer is configured, the server validates its generation-scoped SQLite
key, size, SHA-256, and embedded catalog generation before activation. A failed
refresh keeps the last known-good snapshot active. The process is ready only
after it validates and activates a catalog.

The cache directory has one process owner, enforced by an OS lock held until
shutdown. Startup removes `catalog-candidate-*.sqlite` files left by a crashed
owner; normal refreshes retain the previous snapshot until its last request
finishes. Run one Uvicorn worker per cache directory. Unrelated files are kept.

Feature item/list requests share a process-wide query budget. The default is
one active query; excess requests receive HTTP 503 with `Retry-After: 1` rather
than accumulating in a queue. Health and catalog routes remain available. A
disconnected request holds capacity until its query thread finishes; completed
responses hold capacity until their bodies have been sent.

| Environment variable | Default | Purpose |
| --- | ---: | --- |
| `FEATURE_SERVER_QUERY_CONCURRENCY` | 1 | Active feature query handlers per process |
| `FEATURE_SERVER_QUERY_MEMORY_MIB` | 256 | DuckDB memory budget per query |
| `FEATURE_SERVER_QUERY_SPILL_MIB` | 256 | DuckDB spill budget per database |

These settings are positive integers. DuckDB's memory setting does not limit
all Python, geometry, or response allocations. Size the total container for
`concurrency × query memory` plus catalog, runtime, and response overhead.
Queries that exceed engine budgets can fail instead of finishing; large
collections still need profiling before increasing concurrency.

The Helm chart exposes these settings as `query.concurrency`, `query.memoryMiB`,
and `query.spillMiB`. Its defaults reserve 1 GiB ephemeral storage for the pod,
with 256 MiB each for catalog cache and query spill, leaving the rest for logs
and filesystem overhead. Keep spill, live/candidate catalogs, and logs within
the total pod limit when overriding values. The chart's `nodeSelector` controls
placement; the GCP overlay selects Spot nodes. Replica count remains one;
automatic scale-to-zero is not enabled.
