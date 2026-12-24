"""FastMCP registration for catalog, query, and query-map tools."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal

from fastmcp import FastMCP
from fastmcp.apps import AppConfig, ResourceCSP
from fastmcp.tools import ToolResult as FastMCPToolResult
from mcp.types import TextContent
from pydantic import BeforeValidator

from app.argument_diagnostics import ArgumentToolDiagnostics
from app.catalog.client import CatalogClientError
from app.catalog.models import QuerySourceRef
from app.errors import AppError
from app.tool_inputs import decode_json_parameter
from app.tools import discovery, inspection, maps, query

type JSONValue = None | bool | int | float | str | list[JSONValue] | dict[str, JSONValue]

UI_RESOURCE_URI = "ui://hifld/dataset-explorer.html"
UI_MIME_TYPE = "text/html;profile=mcp-app"
OPENFREEMAP_ORIGIN = "https://tiles.openfreemap.org"
ESRI_IMAGERY_ORIGIN = "https://services.arcgisonline.com"


def _query_source_payload(source: QuerySourceRef) -> dict[str, JSONValue]:
    return {
        "alias": source.alias,
        "collection_slug": source.collection_slug,
        "dataset_slug": source.dataset_slug,
        "file_slug": source.file_slug,
        "version": source.version,
        "asset_key": source.asset_key,
        "storage_location_slug": source.storage_location_slug,
    }


@dataclass(frozen=True, slots=True)
class AppDependencies:
    catalog: discovery.CatalogClient
    query: query.QueryService


@dataclass(frozen=True, slots=True)
class UIResourceConfig:
    tile_origin: str
    worker_asset_origin: str = "self"
    basemap_origin: str = OPENFREEMAP_ORIGIN
    satellite_origin: str = ESRI_IMAGERY_ORIGIN

    def csp(self) -> ResourceCSP:
        return ResourceCSP(
            connect_domains=list(
                dict.fromkeys(
                    [
                        self.tile_origin,
                        *([self.worker_asset_origin] if self.worker_asset_origin != "self" else []),
                        self.basemap_origin,
                        self.satellite_origin,
                        # Explicit public tile sources are fetched by the widget, not the server.
                        "https:",
                    ]
                )
            ),
            resource_domains=list(
                dict.fromkeys(
                    [
                        self.worker_asset_origin,
                        self.basemap_origin,
                        self.satellite_origin,
                        "blob:",
                    ]
                )
            ),
        )


def default_ui_html() -> str:
    """Read the immutable, build-time UI bundle supplied by the image."""
    path = Path(__file__).parent.parent / "ui" / "dist" / "index.html"
    return path.read_text(encoding="utf-8")


def _app_config(*, visibility: list[Literal["app", "model"]]) -> AppConfig:
    return AppConfig(resource_uri=UI_RESOURCE_URI, visibility=visibility)


def _result(result: discovery.ToolResult | query.ToolResult) -> FastMCPToolResult:
    return FastMCPToolResult(
        content=[TextContent(type="text", text=result.text)],
        structured_content=dict(result.structured_content),
        meta=(
            dict(result.meta)
            if isinstance(result, query.ToolResult) and result.meta is not None
            else None
        ),
    )


def _error_result(error: Exception) -> FastMCPToolResult:
    if isinstance(error, AppError):
        code, message = error.code.value, error.message
    elif isinstance(error, CatalogClientError):
        known_codes = {
            "catalog_not_found",
            "catalog_unavailable",
            "catalog_contract_invalid",
            "schema_version_not_found",
        }
        code = error.code if error.code in known_codes else "internal_error"
        message = (
            "The catalog request could not be completed"
            if code == "catalog_unavailable"
            else "The catalog response did not match its contract"
            if code == "catalog_contract_invalid"
            else "The catalog resource was not found"
            if code in {"catalog_not_found", "schema_version_not_found"}
            else "The request could not be completed"
        )
    elif isinstance(error, ValueError):
        code, message = "invalid_request", "request validation failed"
    else:
        code, message = "internal_error", "request could not be completed"
    payload: dict[str, JSONValue] = {"error": {"code": code, "message": message}}
    return FastMCPToolResult(
        content=[TextContent(type="text", text=f"Error: {message}")],
        structured_content=payload,
        is_error=True,
    )


def create_mcp_server(
    dependencies: AppDependencies,
    *,
    ui_html: str | None = None,
    resource_config: UIResourceConfig | None = None,
) -> FastMCP:
    """Create a stateless-ready MCP server with dependency-injected tools.

    FastMCP 3.x configures stateless Streamable HTTP on ``http_app`` rather
    than the constructor; ``http_app.py`` supplies that setting.
    """
    mcp = FastMCP(
        "HIFLD Dataset Explorer",
        instructions=(
            "Cite data query results using the returned citation block: dataset/file version, "
            "source metadata and asset URLs, retrieval time, checksum, and source/license notices. "
            "Preserve the token-free replay recipe for reproducibility. Query tokens expire. "
            "Unknown agency/license metadata is not permission to invent attribution or rights. "
            "Report source quality warnings and distinguish raw source values from validated facts."
        ),
    )
    mcp.add_middleware(ArgumentToolDiagnostics())
    query_map_app = _app_config(visibility=["model"])
    query_map_refresh_app = _app_config(visibility=["app"])
    config = resource_config or UIResourceConfig(tile_origin="self")

    def configured_worker_url() -> str:
        origin = config.worker_asset_origin
        if origin == "self":
            origin = config.tile_origin
        if origin == "self":
            raise ValueError("a public worker asset origin is required for external map sources")
        return f"{origin.rstrip('/')}/assets/maplibre-gl-worker.cjs"

    async def list_collections() -> FastMCPToolResult:
        """List catalog collections as the starting point for dataset discovery."""
        try:
            return _result(await discovery.list_collections(dependencies.catalog))
        except Exception as error:
            return _error_result(error)

    mcp.tool()(list_collections)

    async def get_collection(identity: str) -> FastMCPToolResult:
        """Get collection metadata by numeric ID or slug."""
        try:
            return _result(await discovery.get_collection(dependencies.catalog, identity))
        except Exception as error:
            return _error_result(error)

    mcp.tool()(get_collection)

    async def search_datasets(
        collection: str,
        search: str | None = None,
        tags: list[str] | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> FastMCPToolResult:
        """Search one collection; tags use key=value and results are paginated."""
        try:
            return _result(
                await discovery.search_datasets(
                    dependencies.catalog,
                    search=search,
                    collection=collection,
                    tags=tags or (),
                    limit=limit,
                    offset=offset,
                )
            )
        except Exception as error:
            return _error_result(error)

    mcp.tool()(search_datasets)

    async def get_dataset(collection: str, identity: str) -> FastMCPToolResult:
        """Get dataset metadata and compact file summaries by ID or slug."""
        try:
            return _result(await discovery.get_dataset(dependencies.catalog, collection, identity))
        except Exception as error:
            return _error_result(error)

    mcp.tool()(get_dataset)

    async def get_dataset_file(collection: str, dataset: str, identity: str) -> FastMCPToolResult:
        """Get all available file formats and ready-to-copy source references.

        Prefer map_sources (published PMTiles) for displaying existing data in
        view_map without SQL. Use query_sources for filtering, joins, aggregation,
        calculations, or exact analysis. Choose sources independently per layer;
        a map can combine prebuilt tiles with query results. Inspect schema and
        available formats rather than assuming a dataset has prebuilt tiles.
        query_hints summarizes observed Hive partition fields and values from
        catalog paths, not an exhaustive inventory. References are deduplicated;
        rename aliases when combining sources or self-joining. Before spatial
        SQL, call inspect_query_source for actual Parquet columns and geometry CRS.
        """
        try:
            return _result(
                await discovery.get_dataset_file(
                    dependencies.catalog, collection, dataset, identity
                )
            )
        except Exception as error:
            return _error_result(error)

    mcp.tool()(get_dataset_file)

    async def get_dataset_file_schema(
        collection: str,
        dataset: str,
        identity: str,
        version: str | None = None,
        column_offset: int = 0,
        column_limit: int = 100,
    ) -> FastMCPToolResult:
        """Get a bounded page of catalog schema columns and their provenance.

        These may predate generated Parquet fields or reflect only a sample.
        Use inspect_query_source for actual Parquet columns and typed geometry CRS.
        """
        try:
            return _result(
                await discovery.get_dataset_file_schema(
                    dependencies.catalog,
                    collection,
                    dataset,
                    identity,
                    version=version,
                    column_offset=column_offset,
                    column_limit=column_limit,
                )
            )
        except Exception as error:
            return _error_result(error)

    mcp.tool()(get_dataset_file_schema)

    async def read_geoparquet_rows(
        source: QuerySourceRef,
        columns: list[str] | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> FastMCPToolResult:
        """Read rows using a source reference copied from get_dataset_file.query_sources.

        The source object contains alias, collection_slug, dataset_slug,
        file_slug, version, asset_key, and optionally storage_location_slug.
        The server resolves its storage location; callers cannot provide an
        object-store URL.
        """
        try:
            return _result(
                await query.read_geoparquet_rows(
                    dependencies.query,
                    _query_source_payload(source),
                    columns=columns or (),
                    limit=limit,
                    offset=offset,
                )
            )
        except Exception as error:
            return _error_result(error)

    mcp.tool()(read_geoparquet_rows)

    async def query_parquet(
        sources: list[QuerySourceRef],
        sql: str,
        limit: int = 100,
        geometry_column: str | None = None,
        result_crs: str | None = None,
    ) -> FastMCPToolResult:
        """Run one safe read-only SELECT over up to eight catalog sources.

        Copy source objects from get_dataset_file.query_sources and reference
        their aliases as SQL tables. SELECTs, joins, CTEs, aggregates, and the
        allowlisted spatial functions are supported. The limit bounds the
        returned first page, not the relational meaning of SQL LIMIT clauses.
        Raw GEOMETRY values are not returned as GeoJSON. Use ST_AsHexWKB for a
        serialized representation or generate_mvt_tile_url for scalable maps.

        Before view_map, test new or revised query-layer SQL here with a small
        returned-page limit, identical sources and result_crs. Inspect errors,
        empty results, geometry, and styling columns; reuse the validated SQL.
        A small returned page does not bound the work of joins or aggregates.
        """
        try:
            return _result(
                await query.query_geoparquet(
                    dependencies.query,
                    [_query_source_payload(source) for source in sources],
                    sql,
                    limit=limit,
                    geometry_column=geometry_column,
                    result_crs=result_crs,
                )
            )
        except Exception as error:
            return _error_result(error)

    mcp.tool(description=f"{query_parquet.__doc__}\n{inspection.QUERY_GUIDANCE}")(query_parquet)

    async def inspect_query_source(source: QuerySourceRef) -> FastMCPToolResult:
        """Inspect actual Parquet columns and geometry CRS using a zero-row query.

        Copy one query_sources reference from get_dataset_file. Uses the existing
        bounded query service with SELECT * LIMIT 0: may list objects/read metadata but
        does not scan feature rows. Returns columns, geometry_fields with CRS
        when available, and numeric bbox_candidates. Candidates alone do not
        prove bbox CRS or geometry association. Combine with query_hints to find
        usable Hive partitions. Unknown CRS stays null; do not guess it.
        No query tokens, tile URLs, or feature rows are returned.
        """
        try:
            return _result(await inspection.inspect_query_source(dependencies.query, source))
        except Exception as error:
            return _error_result(error)

    mcp.tool()(inspect_query_source)

    async def generate_mvt_tile_url(
        sources: list[QuerySourceRef],
        sql: str,
        geometry_column: str | None = None,
        result_crs: str | None = None,
    ) -> FastMCPToolResult:
        """Generate an MVT tile URL template for a geometry-returning SQL query.

        Use this when SQL-derived tiles are needed. For displaying existing data,
        prefer prebuilt map_sources from get_dataset_file with view_map; do not
        regenerate tiles merely to display or style an existing tiled dataset.

        Copy catalog source references from get_dataset_file.query_sources.
        SQL must SELECT a GEOMETRY column, not ST_AsGeoJSON or geometry text.
        Set geometry_column when more than one geometry is returned. Set
        result_crs to choose the CRS in which sources and coordinate literals
        are evaluated. Map queries default to EPSG:4326. Tiles clip geometry
        server-side from that working CRS.

        Returns tile_url with {z}/{x}/{y}, required headers, expires_at,
        source_layer, geometry_column, and result_crs. Send the returned headers
        on each tile GET. Regenerate after expiry. No features or map UI are
        returned. The initial one-row probe does not limit the tiled result;
        each tile retains existing query time, memory, and density limits.
        """
        try:
            return _result(
                await query.generate_mvt_tile_url(
                    dependencies.query,
                    [_query_source_payload(source) for source in sources],
                    sql,
                    geometry_column=geometry_column,
                    result_crs=result_crs,
                )
            )
        except Exception as error:
            return _error_result(error)

    mcp.tool(
        annotations={"readOnlyHint": True, "destructiveHint": False},
        description=f"{generate_mvt_tile_url.__doc__}\n{inspection.QUERY_GUIDANCE}",
    )(generate_mvt_tile_url)

    async def get_query_page(
        query_token: str, offset: int, page_size: int = 100
    ) -> FastMCPToolResult:
        """Re-run a signed query and return a bounded page at the requested offset."""
        try:
            return _result(
                await query.get_query_page(dependencies.query, query_token, offset, page_size)
            )
        except Exception as error:
            return _error_result(error)

    mcp.tool()(get_query_page)

    async def view_query_map(
        title: query.MapTitle,
        layers: Annotated[list[query.MapQueryLayerInput], BeforeValidator(decode_json_parameter)],
        basemap: query.BasemapStyle = "street",
        camera: Annotated[
            query.MapCameraInput | None, BeforeValidator(decode_json_parameter)
        ] = None,
    ) -> FastMCPToolResult:
        """Execute and map up to eight named spatial GeoParquet queries.

        Prefer view_map for ordinary visualization or mixed prebuilt/query maps.
        Check get_dataset_file.map_sources before querying only to display data.
        This legacy tool always executes SQL for every layer.

        The widget sends asynchronous map_status model-context updates when the
        host supports them: loading, loaded, partial, or failed, with per-layer
        status and sanitized errors. Loaded applies only to the current viewport,
        not the entire dataset or proof that features are present. Use these
        updates to report failures and partial success. Missing feedback is not
        success; ask the user for the widget error if updates are unavailable.

        Success prepares a map configuration; it does not confirm that the host
        rendered it or loaded every layer. Do not claim visual success without
        confirmation from the widget or user. For an invalid map result, report
        the widget's validation field paths as a configuration/host problem.
        Do not change SQL or switch to expensive query layers to fix validation
        errors. Tile-fetch errors are separate and require their own diagnosis.

        Copy source objects from get_dataset_file.query_sources into each
        layer and provide its safe read-only SQL. Always supply a meaningful
        map title and unique layer names. For data-driven styling, select the
        styled columns in SQL and set color_property directly on that layer,
        with optional breaks and color_scheme. Numeric columns can also drive
        point_radius_property or line_width_property. The server creates query
        tokens internally, so callers never copy opaque tokens into this tool.
        """
        try:
            return _result(
                await query.view_query_map(
                    dependencies.query,
                    title=title,
                    layers=layers,
                    basemap=basemap,
                    camera=camera,
                )
            )
        except Exception as error:
            return _error_result(error)

    mcp.tool(
        app=query_map_app, description=f"{view_query_map.__doc__}\n{inspection.QUERY_GUIDANCE}"
    )(view_query_map)

    async def view_map(
        title: query.MapTitle,
        layers: Annotated[list[maps.MapLayerInput], BeforeValidator(decode_json_parameter)],
        basemap: query.BasemapStyle = "street",
        camera: Annotated[
            query.MapCameraInput | None, BeforeValidator(decode_json_parameter)
        ] = None,
    ) -> FastMCPToolResult:
        """Configure a map from query, catalog PMTiles, or public HTTPS vector sources.

        Prefer published PMTiles through a catalog source for displaying existing
        data, including viewport navigation and styling existing properties.
        Inspect get_dataset_file.map_sources first. Use a query source when SQL
        is needed for filtering, joins, aggregation, or calculated properties,
        or when no suitable prebuilt tiles exist. Camera bounds only position
        the map; they do not filter the dataset. Choose independently for each layer:
        prebuilt tiles and query results can be combined in the same map.
        Tiles may contain simplified geometries or omit features at some zooms;
        use query_parquet against the underlying data for exact analysis, not tiles.

        Each layer has a layer_name, a discriminated source, shared styling fields,
        and visibility. Query sources contain inputs and SQL. Catalog sources copy a
        map_sources reference from get_dataset_file. Explicit pmtiles and tilejson
        sources use a public HTTPS URL; vector_tiles uses public HTTPS XYZ templates
        and requires source_layer. The server never fetches explicit source URLs.

        Before mapping new or revised SQL, run that exact SQL with query_parquet
        using a small returned-page limit and the same inputs and result_crs.
        Check errors, empty results, geometry, and styling columns. A page limit
        does not necessarily make joins or aggregates cheap; do not add SQL LIMIT
        merely for testing and then accidentally map only that limited subset.

        This tool executes a bounded one-row preview for every query layer before
        returning a map. If any query preparation fails, it returns a tool error
        instead of a map. Success includes per-layer preview rows, columns, warnings,
        and result_status in text and structured content. Geometry previews are
        summaries, not GeoJSON. Empty layers are explicitly identified. The widget
        reuses prepared tile access; previews do not guarantee successful rendering.

        The widget sends asynchronous map_status model-context updates when the
        host supports them: loading, loaded, partial, or failed, with per-layer
        status and sanitized errors. Loaded applies only to the current viewport,
        not the entire dataset or proof that features are present. Use these
        updates to report failures and partial success. Missing feedback is not
        success; ask the user for the widget error if updates are unavailable.

        Success prepares a map configuration; it does not confirm that the host
        rendered it or loaded every layer. Do not claim visual success without
        confirmation from the widget or user. For an invalid map result, report
        the widget's validation field paths as a configuration/host problem.
        Do not change SQL or switch to expensive query layers to fix validation
        errors. Tile-fetch errors are separate and require their own diagnosis.
        """
        try:
            return _result(
                await maps.view_map(
                    dependencies.query,
                    dependencies.catalog,
                    title=title,
                    layers=layers,
                    basemap=basemap,
                    camera=camera,
                    worker_url=configured_worker_url(),
                )
            )
        except Exception as error:
            return _error_result(error)

    mcp.tool(app=query_map_app, description=f"{view_map.__doc__}\n{inspection.QUERY_GUIDANCE}")(
        view_map
    )

    async def refresh_query_map(map_spec: query.MapDefinitionInput) -> FastMCPToolResult:
        """Refresh runtime map tokens from a durable map definition.

        This app-only tool lets a restored or long-running map renew its signed
        query tokens without persisting query state on the MCP server.
        """
        try:
            return _result(await query.refresh_query_map(dependencies.query, map_spec))
        except Exception as error:
            return _error_result(error)

    mcp.tool(app=query_map_refresh_app)(refresh_query_map)

    async def prepare_map_layer(layer: maps.MapLayerInput) -> FastMCPToolResult:
        """Prepare one query layer independently for the map widget.

        This app-only tool validates and previews the query before issuing its
        signed tile access. Other map layers can continue loading independently.
        """
        try:
            return _result(await maps.prepare_map_layer(dependencies.query, layer))
        except Exception as error:
            return _error_result(error)

    mcp.tool(app=query_map_refresh_app)(prepare_map_layer)

    async def refresh_map(map_spec: maps.MapDefinitionInput) -> FastMCPToolResult:
        """Refresh catalog resolution and validate query previews from a durable map spec."""
        try:
            return _result(
                await maps.refresh_map(
                    dependencies.query,
                    dependencies.catalog,
                    map_spec,
                    worker_url=configured_worker_url(),
                )
            )
        except Exception as error:
            return _error_result(error)

    mcp.tool(app=query_map_refresh_app)(refresh_map)

    def query_map() -> str:
        return ui_html if ui_html is not None else default_ui_html()

    mcp.resource(
        UI_RESOURCE_URI,
        name="query-map",
        mime_type=UI_MIME_TYPE,
        app=AppConfig(csp=config.csp()),
    )(query_map)

    return mcp
