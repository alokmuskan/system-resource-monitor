"""Phase 4: Prometheus ``/metrics`` endpoint, access rules, and output format."""

from __future__ import annotations

import contextlib
import json
import re
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from conftest import make_config
from fastapi.testclient import TestClient
from test_auth_demo import GIB, PASSWORD, REAL_CPU, make_auth, seed_real_db

from resmon import __version__
from resmon.api.app import create_app
from resmon.api.demo import DemoData
from resmon.api.metrics import CONTENT_TYPE, MetricsSnapshot, render
from resmon.collector.metrics import METRIC_GROUPS, Reading
from resmon.config import load_config
from resmon.storage import repository
from resmon.storage.db import connect

TOKEN = "scrape-token-0123456789abcdef"
ROOT = Path(__file__).resolve().parent.parent
LINE = re.compile(
    r'^(?P<name>[a-zA-Z_:][a-zA-Z0-9_:]*)(?P<labels>\{[^}]*\})? (?P<value>-?[0-9.eE+-]+)$'
)
LABEL = re.compile(r'(?P<key>[a-zA-Z_][a-zA-Z0-9_]*)="(?P<value>(?:[^"\\]|\\.)*)"')


@pytest.fixture(autouse=True)
def _no_env_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RESMON_METRICS_TOKEN", raising=False)


@contextlib.contextmanager
def metrics_client(
    tmp_path: Any,
    *,
    enabled: bool = True,
    token: str | None = None,
    auth_enabled: bool = False,
    demo: str = "off",
    seed: bool = True,
) -> Iterator[tuple[TestClient, Any]]:
    cfg = make_config(tmp_path, **{"metrics.enabled": enabled, "api.public_demo": demo})
    if seed:
        seed_real_db(cfg)
    demo_obj = None
    if auth_enabled and demo == "sample":
        demo_dir = tmp_path / "demo-root"
        demo_dir.mkdir(exist_ok=True)
        demo_obj = DemoData(cfg, base_dir=demo_dir)
    app = create_app(cfg, auth=make_auth(enabled=auth_enabled), demo=demo_obj,
                     metrics_token=token)
    with TestClient(app) as client:
        yield client, cfg


def parse(text: str) -> dict[str, Any]:
    """Strict line parser: every line is HELP, TYPE, or ``name{labels} value``."""
    assert text.endswith("\n")
    helps: set[str] = set()
    types: dict[str, str] = {}
    samples: dict[tuple[str, tuple[tuple[str, str], ...]], float] = {}
    for line in text.splitlines():
        if line.startswith("# HELP "):
            helps.add(line.split(" ", 3)[2])
            continue
        if line.startswith("# TYPE "):
            _, _, name, kind = line.split(" ")
            types[name] = kind
            continue
        match = LINE.match(line)
        assert match, f"unparseable line: {line!r}"
        name = match["name"]
        assert name in helps and name in types, f"{name} lacks HELP/TYPE"
        labels = tuple(sorted(
            (m["key"], m["value"]) for m in LABEL.finditer(match["labels"] or "")
        ))
        key = (name, labels)
        assert key not in samples, f"duplicate sample {key}"
        samples[key] = float(match["value"])
    assert helps == set(types), "every metric needs both HELP and TYPE"
    return {"names": set(types), "types": types, "samples": samples}


def value(parsed: dict[str, Any], name: str, **labels: str) -> float | None:
    return parsed["samples"].get((name, tuple(sorted(labels.items()))))


def insert(cfg: Any, **fields: Any) -> None:
    base: dict[str, Any] = {
        "ts_ms": int(time.time() * 1000),
        "interval_ms": 5000,
        "cpu_percent": 12.5,
        "mem_total_bytes": 8 * GIB,
        "mem_used_bytes": 2 * GIB,
        "mem_available_bytes": 6 * GIB,
        "swap_used_bytes": None,
        "disk_read_bps": 0.0,
        "disk_write_bps": 0.0,
        "disk_space_used_bytes": GIB,
        "disk_space_total_bytes": 4 * GIB,
        "net_sent_bps": None,
        "net_recv_bps": None,
        "is_gap": False,
        "availability": {g: "ok" for g in METRIC_GROUPS} | {"network": "unsupported"},
        "errors": [],
    }
    con = connect(cfg.storage.path)
    try:
        repository.insert_sample(con, Reading(**(base | fields)))
        con.commit()
    finally:
        con.close()


# --------------------------------------------------------------------------- config


def test_metrics_config_default_off_and_toml(tmp_path: Any) -> None:
    assert make_config(tmp_path).metrics.enabled is False
    toml = tmp_path / "config.toml"
    toml.write_text("[metrics]\nenabled = true\n", encoding="utf-8")
    cfg, warnings = load_config(toml, environ={})
    assert cfg.metrics.enabled is True and warnings == []


# --------------------------------------------------------------------------- access


def test_disabled_endpoint_is_404_even_with_token(tmp_path: Any) -> None:
    with metrics_client(tmp_path, enabled=False, token=TOKEN) as (client, _cfg):
        response = client.get("/metrics", headers={"Authorization": f"Bearer {TOKEN}"})
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "not_found"


def test_open_local_mode_serves_valid_output_matching_latest_sample(tmp_path: Any) -> None:
    with metrics_client(tmp_path) as (client, _cfg):
        response = client.get("/metrics")
        assert response.status_code == 200
        assert response.headers["content-type"] == CONTENT_TYPE
        parsed = parse(response.text)
        latest = client.get("/api/v1/samples/latest").json()

    assert value(parsed, "resmon_info", version=__version__) == 1
    assert value(parsed, "resmon_cpu_percent") == latest["cpu_percent"] == REAL_CPU
    for name, key in [
        ("resmon_memory_used_bytes", "mem_used_bytes"),
        ("resmon_memory_total_bytes", "mem_total_bytes"),
        ("resmon_memory_available_bytes", "mem_available_bytes"),
        ("resmon_swap_used_bytes", "swap_used_bytes"),
        ("resmon_disk_read_bytes_per_second", "disk_read_bps"),
        ("resmon_disk_space_used_bytes", "disk_space_used_bytes"),
        ("resmon_disk_space_total_bytes", "disk_space_total_bytes"),
        ("resmon_network_sent_bytes_per_second", "net_sent_bps"),
        ("resmon_network_received_bytes_per_second", "net_recv_bps"),
    ]:
        assert value(parsed, name) == latest[key], name
    # disk_write_bps is NULL in the seeded row: omitted, never a fake zero.
    assert latest["disk_write_bps"] is None
    assert value(parsed, "resmon_disk_write_bytes_per_second") is None
    assert value(parsed, "resmon_samples_stored") == 1
    assert value(parsed, "resmon_anomaly_events_open") == 1
    assert value(parsed, "resmon_storage_writable") == 1
    # No collector runs inside the test app.
    assert value(parsed, "resmon_collector_running") == 0
    age = value(parsed, "resmon_sample_age_seconds")
    assert age is not None and 0 <= age < 60
    for group in METRIC_GROUPS:
        assert value(parsed, "resmon_metric_available", metric=group) == 1
    assert all(kind == "gauge" for kind in parsed["types"].values())


def test_token_rules_in_local_mode(tmp_path: Any) -> None:
    with metrics_client(tmp_path, token=TOKEN) as (client, _cfg):
        missing = client.get("/metrics")
        assert missing.status_code == 401
        assert missing.headers["www-authenticate"].startswith("Bearer")
        assert missing.json()["error"]["code"] == "unauthorized"
        assert client.get("/metrics", headers={"Authorization": "Bearer nope"}).status_code == 401
        assert client.get(
            "/metrics", headers={"Authorization": f"Basic {TOKEN}"}
        ).status_code == 401
        ok = client.get("/metrics", headers={"Authorization": f"bearer {TOKEN}"})
        assert ok.status_code == 200 and "resmon_cpu_percent" in ok.text
        assert TOKEN not in ok.text


def test_bearer_without_configured_token_is_rejected(tmp_path: Any) -> None:
    with metrics_client(tmp_path) as (client, _cfg):
        assert client.get("/metrics", headers={"Authorization": "Bearer x"}).status_code == 401
        assert client.get("/metrics").status_code == 200


def test_token_is_read_from_environment(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RESMON_METRICS_TOKEN", TOKEN)
    with metrics_client(tmp_path) as (client, _cfg):
        assert client.get("/metrics").status_code == 401
        headers = {"Authorization": f"Bearer {TOKEN}"}
        assert client.get("/metrics", headers=headers).status_code == 200


def test_auth_and_demo_rules(tmp_path: Any) -> None:
    with metrics_client(
        tmp_path, token=TOKEN, auth_enabled=True, demo="sample"
    ) as (client, _cfg):
        # Demo guests never get /metrics, real or sample.
        guest = client.get("/metrics")
        assert guest.status_code == 401
        # Scrapers use the bearer token; it returns real data, not the demo sample.
        scraped = parse(client.get(
            "/metrics", headers={"Authorization": f"Bearer {TOKEN}"}
        ).text)
        assert value(scraped, "resmon_cpu_percent") == REAL_CPU
        # A wrong bearer is rejected even with an owner session.
        assert client.post("/api/v1/auth/login", json={"password": PASSWORD}).status_code == 200
        assert client.get("/metrics", headers={"Authorization": "Bearer bad"}).status_code == 401
        owner = client.get("/metrics")
        assert owner.status_code == 200
        assert value(parse(owner.text), "resmon_cpu_percent") == REAL_CPU


def test_locked_mode_without_token_needs_owner(tmp_path: Any) -> None:
    with metrics_client(tmp_path, auth_enabled=True) as (client, _cfg):
        assert client.get("/metrics").status_code == 401
        client.post("/api/v1/auth/login", json={"password": PASSWORD})
        assert client.get("/metrics").status_code == 200


# --------------------------------------------------------------------------- content rules


def test_unavailable_groups_are_omitted_not_zero(tmp_path: Any) -> None:
    with metrics_client(tmp_path, seed=False) as (client, cfg):
        insert(cfg)
        parsed = parse(client.get("/metrics").text)
    assert value(parsed, "resmon_metric_available", metric="network") == 0
    assert value(parsed, "resmon_network_sent_bytes_per_second") is None
    assert value(parsed, "resmon_network_received_bytes_per_second") is None
    assert value(parsed, "resmon_swap_used_bytes") is None
    # A genuine measured zero is still reported.
    assert value(parsed, "resmon_disk_read_bytes_per_second") == 0
    assert value(parsed, "resmon_cpu_percent") == 12.5


def test_group_marked_unavailable_hides_its_stored_values(tmp_path: Any) -> None:
    with metrics_client(tmp_path, seed=False) as (client, cfg):
        insert(cfg, availability={g: "ok" for g in METRIC_GROUPS} | {"disk_io": "error"})
        parsed = parse(client.get("/metrics").text)
    assert value(parsed, "resmon_metric_available", metric="disk_io") == 0
    assert value(parsed, "resmon_disk_read_bytes_per_second") is None
    assert value(parsed, "resmon_disk_write_bytes_per_second") is None


def test_empty_database_still_parses(tmp_path: Any) -> None:
    with metrics_client(tmp_path, seed=False) as (client, cfg):
        connect(cfg.storage.path).close()  # schema exists, no samples yet
        response = client.get("/metrics")
    assert response.status_code == 200
    parsed = parse(response.text)
    assert value(parsed, "resmon_cpu_percent") is None
    assert value(parsed, "resmon_sample_age_seconds") is None
    assert value(parsed, "resmon_samples_stored") == 0
    assert value(parsed, "resmon_storage_writable") == 1
    for group in METRIC_GROUPS:
        assert value(parsed, "resmon_metric_available", metric=group) == 0


def test_missing_database_reports_storage_down_not_zero_counts(tmp_path: Any) -> None:
    with metrics_client(tmp_path, seed=False) as (client, _cfg):
        response = client.get("/metrics")
    assert response.status_code == 200
    parsed = parse(response.text)
    assert value(parsed, "resmon_storage_writable") == 0
    assert value(parsed, "resmon_samples_stored") is None
    assert value(parsed, "resmon_anomaly_events_open") is None


def test_labels_are_bounded_and_leak_nothing(tmp_path: Any) -> None:
    with metrics_client(tmp_path, token=TOKEN) as (client, cfg):
        text = client.get("/metrics", headers={"Authorization": f"Bearer {TOKEN}"}).text
        system = client.get("/api/v1/system").json()
    parsed = parse(text)
    label_keys = {k for (_name, labels) in parsed["samples"] for k, _v in labels}
    assert label_keys <= {"version", "metric"}
    metric_labels = {v for (name, labels) in parsed["samples"] for k, v in labels if k == "metric"}
    assert metric_labels == set(METRIC_GROUPS)
    # Interface names are covered by the bounded label check above (short names such as
    # "lo" would match ordinary help text).
    forbidden = [TOKEN, str(tmp_path), cfg.storage.path, system["host"]]
    for needle in forbidden:
        assert needle not in text


def test_render_is_deterministic_and_escapes_labels() -> None:
    snap = MetricsSnapshot(
        version='1.0"x\\y\nz',
        latest={"cpu_percent": 5.0, "availability": {"cpu": "ok"}},
        samples_stored=3,
        open_events=0,
        storage_writable=True,
        collector_running=False,
        sample_age_s=float("nan"),
    )
    first = render(snap)
    assert first == render(snap)
    assert 'resmon_info{version="1.0\\"x\\\\y\\nz"} 1' in first
    parsed = parse(first)
    assert value(parsed, "resmon_cpu_percent") == 5.0
    # Non-finite values and groups missing from availability are omitted / marked 0.
    assert value(parsed, "resmon_sample_age_seconds") is None
    assert value(parsed, "resmon_metric_available", metric="memory") == 0
    assert value(parsed, "resmon_memory_used_bytes") is None


# --------------------------------------------------------------------------- docs examples


def emitted_names() -> set[str]:
    return parse(render(MetricsSnapshot("1", None, 0, 0, True, True, None)))["names"]


def test_grafana_example_uses_only_emitted_metrics() -> None:
    dashboard = json.loads((ROOT / "docs/examples/grafana-resmon.json").read_text("utf-8"))
    exprs = [
        target["expr"]
        for panel in dashboard["panels"]
        for target in panel.get("targets", [])
    ]
    assert exprs
    used = {name for expr in exprs for name in re.findall(r"\bresmon_[a-z_]+", expr)}
    assert used and used <= emitted_names(), used - emitted_names()


def test_prometheus_doc_uses_only_emitted_metrics() -> None:
    text = (ROOT / "docs/PROMETHEUS.md").read_text("utf-8")
    used = set(re.findall(r"\bresmon_[a-z_]+", text))
    assert used <= emitted_names(), used - emitted_names()
    assert "bearer_token" in text or "authorization" in text
