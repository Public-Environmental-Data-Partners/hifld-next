import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from app.config import Settings

CHART = Path(__file__).resolve().parents[2] / "charts" / "dataset-mcp"


def test_chart_uses_release_name_for_primary_resources() -> None:
    result = subprocess.run(
        ["helm", "template", "dataset-mcp", str(CHART)],
        check=True,
        capture_output=True,
        text=True,
    )

    assert "kind: Service\nmetadata:\n  name: dataset-mcp\n" in result.stdout
    assert "kind: Deployment\nmetadata:\n  name: dataset-mcp\n" in result.stdout


def test_chart_configures_mcp_transport_allowlists() -> None:
    result = subprocess.run(
        [
            "helm",
            "template",
            "dataset-mcp",
            str(CHART),
            "--set",
            "http.allowedHosts[0]=mcp.example.test",
            "--set",
            "webappOrigins[0]=https://web.example.test",
        ],
        check=True,
        capture_output=True,
        text=True,
    )

    assert "name: DATASET_MCP_HTTP_ALLOWED_HOSTS" in result.stdout
    assert (
        'value: "dataset-mcp,dataset-mcp.default.svc.cluster.local,mcp.example.test"'
        in result.stdout
    )
    assert "name: DATASET_MCP_WEBAPP_ORIGINS" in result.stdout
    assert 'value: "https://web.example.test"' in result.stdout


def test_chart_includes_ingress_hostname_in_http_allowlist() -> None:
    result = subprocess.run(
        [
            "helm",
            "template",
            "dataset-mcp",
            str(CHART),
            "--set",
            "ingress.enabled=true",
            "--set",
            "ingress.host=mcp.example.test",
        ],
        check=True,
        capture_output=True,
        text=True,
    )

    assert (
        'value: "dataset-mcp,dataset-mcp.default.svc.cluster.local,mcp.example.test"'
        in result.stdout
    )


def test_chart_caps_duckdb_spill_below_the_empty_directory_limit() -> None:
    result = subprocess.run(
        ["helm", "template", "dataset-mcp", str(CHART)],
        check=True,
        capture_output=True,
        text=True,
    )

    assert "name: DATASET_MCP_DUCKDB_MAX_TEMP_DIRECTORY_SIZE" in result.stdout
    assert 'value: "3GiB"' in result.stdout
    # Both workers can spill up to 3 GiB independently.
    assert "emptyDir: {sizeLimit: 8Gi}" in result.stdout
    assert "ephemeral-storage: 8Gi" in result.stdout


def test_chart_allows_gke_node_local_dns() -> None:
    result = subprocess.run(
        ["helm", "template", "dataset-mcp", str(CHART)],
        check=True,
        capture_output=True,
        text=True,
    )

    assert 'cidr: "169.254.20.10/32"' in result.stdout
    assert "port: 53" in result.stdout


@pytest.mark.parametrize("wrapper", [False, True], ids=["default-chart", "parent-chart"])
def test_rendered_request_limit_is_accepted_by_application_settings(
    wrapper: bool, tmp_path: Path
) -> None:
    chart = CHART
    if wrapper:
        chart = tmp_path / "wrapper"
        shutil.copytree(CHART, chart / "charts" / "dataset-mcp")
        (chart / "Chart.yaml").write_text(
            "apiVersion: v2\nname: wrapper\nversion: 0.1.0\n"
            "dependencies:\n  - name: dataset-mcp\n    version: 0.1.0\n"
        )
        (chart / "values.yaml").write_text("dataset-mcp:\n  http:\n    maxRequestBytes: 1048576\n")
    result = subprocess.run(
        ["helm", "template", "dataset-mcp", str(chart)],
        check=True,
        capture_output=True,
        text=True,
    )
    deployment = next(
        document
        for document in yaml.safe_load_all(result.stdout)
        if document
        and document.get("kind") == "Deployment"
        and document["metadata"]["name"] == "dataset-mcp"
    )
    container = next(
        container
        for container in deployment["spec"]["template"]["spec"]["containers"]
        if container["name"] == "dataset-mcp"
    )
    value = next(
        entry["value"]
        for entry in container["env"]
        if entry["name"] == "DATASET_MCP_MAX_REQUEST_BYTES"
    )
    settings = Settings(
        catalog_base_url="http://webapp:3000",
        query_token_secret="x" * 32,
        max_request_bytes=value,
    )
    assert settings.max_request_bytes == 1048576
    assert value == "1048576"
