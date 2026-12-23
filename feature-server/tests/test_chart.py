import subprocess
from pathlib import Path

CHART = Path(__file__).resolve().parents[2] / "charts" / "feature-server"


def render_chart() -> str:
    result = subprocess.run(
        ["helm", "template", "feature-server", str(CHART)],
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout


def test_chart_matches_feature_server_runtime_contract() -> None:
    rendered = render_chart()
    assert "name: FEATURE_SERVER_CATALOG_URL" in rendered
    assert "name: FEATURE_SERVER_CATALOG_POINTER_URL" in rendered
    assert "name: FEATURE_SERVER_CATALOG_POLL_SECONDS" in rendered
    assert "name: FEATURE_SERVER_STORAGE_LOCATIONS" in rendered
    assert "name: FEATURE_SERVER_CATALOG_CACHE_DIRECTORY" in rendered
    assert "name: FEATURE_SERVER_TEMP_DIRECTORY" in rendered
    assert "name: TMPDIR" in rendered
    assert "path: /healthz" in rendered
    assert "path: /readyz" in rendered
    assert "readOnlyRootFilesystem: true" in rendered
    assert "sizeLimit: 256Mi" in rendered
    assert "ephemeral-storage: 1Gi" in rendered
    assert "name: FEATURE_SERVER_QUERY_CONCURRENCY" in rendered
    assert "name: FEATURE_SERVER_QUERY_MEMORY_MIB" in rendered
    assert "name: FEATURE_SERVER_QUERY_SPILL_MIB" in rendered


def test_chart_can_limit_external_health_check_ingress() -> None:
    rendered = subprocess.run(
        [
            "helm",
            "template",
            "feature-server",
            str(CHART),
            "--set-string",
            "networkPolicy.ingressCidrs[0]=35.191.0.0/16",
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert 'cidr: "35.191.0.0/16"' in rendered


def test_application_charts_apply_required_spot_placement(tmp_path: Path) -> None:
    import yaml

    selector = {"cloud.google.com/gke-spot": "true"}
    values = tmp_path / "spot.yaml"
    values.write_text(
        yaml.safe_dump({"nodeSelector": selector, "clickhouse": {"nodeSelector": selector}})
    )
    for name in ("webapp", "feature-server", "dataset-mcp"):
        rendered = subprocess.run(
            ["helm", "template", name, str(CHART.parent / name), "-f", str(values)],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        deployments = [d for d in yaml.safe_load_all(rendered) if d and d["kind"] == "Deployment"]
        assert deployments
        for deployment in deployments:
            assert deployment["spec"]["template"]["spec"].get("nodeSelector") == selector, (
                deployment["metadata"]["name"]
            )
