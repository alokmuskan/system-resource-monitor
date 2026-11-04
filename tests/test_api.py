"""HTTP contract (API_SPECIFICATION.md): shapes, bounds, error envelope, read-only storage."""

from __future__ import annotations

import time

import pytest
from conftest import make_config
from fastapi.testclient import TestClient

from resmon.api.app import create_app
from resmon.collector.metrics import Reading
from resmon.collector.runner import CollectorStatus
from resmon.storage import repository
from resmon.storage.db import SCHEMA_VERSION, connect

GIB = 1024**3
SAMPLE_KEYS = {
    "ts_ms", "ts_iso", "interval_ms", "is_gap", "cpu_percent", "mem_total_bytes",
    "mem_used_bytes", "mem_available_bytes", "mem_percent", "swap_used_bytes", "disk_read_bps",
    "disk_write_bps", "disk_space_used_bytes", "disk_space_total_bytes", "disk_space_percent",
    "net_sent_bps", "net_recv_bps", "availability",
    "cpu_per_core", "ctx_switches_ps", "interrupts_ps", "soft_interrupts_ps", "syscalls_ps", "process_count",
}


def reading(ts_ms: int, cpu: float = 20.0) -> Reading:
    return Reading(
        ts_ms=ts_ms, interval_ms=5000, cpu_percent=cpu, mem_total_bytes=16 * GIB,
        mem_used_bytes=4 * GIB, mem_available_bytes=12 * GIB, swap_used_bytes=0,
        disk_read_bps=10.0, disk_write_bps=None, disk_space_used_bytes=GIB,
        disk_space_total_bytes=2 * GIB, net_sent_bps=1.0, net_recv_bps=2.0, is_gap=False,
        availability={"cpu": "ok", "memory": "ok", "disk_io": "ok", "disk_space": "ok",
                      "network": "ok"},
        errors=[],
    )


@pytest.fixture
def populated(tmp_path):
    cfg = make_config(tmp_path)
    con = connect(cfg.storage.path)
    now = int(time.time() * 1000)
    for i in range(720):  # one hour at 5 s
        repository.insert_sample(con, reading(now - (720 - i) * 5000, cpu=float(i % 100)))
    con.commit()
    event_id = repository.insert_event(
        con, rule="zscore", metric="cpu", severity="warning", started_at_ms=now - 60_000,
        peak_value=99.0, threshold_value=70.0, sample_count=3,
        detail={"rule": "zscore", "trigger": {"z": 4.2}},
    )
    con.close()
    return cfg, event_id


@pytest.fixture
def client(populated):
    cfg, _ = populated
    return TestClient(create_app(cfg))


def assert_error(response, status: int, code: str) -> None:
    assert response.status_code == status
    body = response.json()
    assert set(body) == {"error"} and body["error"]["code"] == code
    assert "message" in body["error"]


def test_health_in_serve_mode_is_ok_and_reports_stopped_collector(client) -> None:
    body = client.get("/api/v1/health").json()
    assert body["status"] == "ok"
    assert body["collector"]["state"] == "stopped" and body["collector"]["run_id"] is None
    assert body["storage"]["schema_version"] == SCHEMA_VERSION and body["storage"]["writable"] is True
    assert body["thresholds"]["cpu_percent"] == 85.0
    assert body["metrics_available"]["cpu"] == "ok"


def test_health_reports_stalled_collector(populated) -> None:
    cfg, _ = populated
    status = CollectorStatus(expected=True, state="running", run_id=1,
                             last_sample_ts_ms=int(time.time() * 1000) - 60_000)
    body = TestClient(create_app(cfg, collector=status)).get("/api/v1/health").json()
    assert body["status"] == "stalled" and body["collector"]["state"] == "stalled"


def test_system_facts(client) -> None:
    body = client.get("/api/v1/system").json()
    assert body["cpu"]["logical"] >= 1 and body["mem_total_bytes"] > 0
    assert {"host", "platform", "volumes", "interfaces", "ui_refresh_ms"} <= set(body)


def test_latest_sample_shape(client) -> None:
    body = client.get("/api/v1/samples/latest").json()
    assert set(body) == SAMPLE_KEYS
    assert body["mem_percent"] == 25.0 and body["disk_write_bps"] is None


def test_latest_404_when_empty(tmp_path) -> None:
    cfg = make_config(tmp_path)
    connect(cfg.storage.path).close()
    assert_error(TestClient(create_app(cfg)).get("/api/v1/samples/latest"), 404, "not_found")


def test_missing_database_is_503_not_a_new_file(tmp_path) -> None:
    cfg = make_config(tmp_path)
    response = TestClient(create_app(cfg)).get("/api/v1/samples")
    assert_error(response, 503, "storage_unavailable")
    assert not (tmp_path / "resmon.db").exists()


def test_samples_default_window_and_ordering(client) -> None:
    body = client.get("/api/v1/samples").json()
    assert body["bucket_applied_ms"] >= body["interval_ms"]
    assert body["point_count"] == len(body["points"]) and 55 <= body["point_count"] <= 61
    stamps = [p["ts_ms"] for p in body["points"]]
    assert stamps == sorted(stamps)
    assert {"sample_count", "any_gap", "mem_percent"} <= set(body["points"][0])


def test_samples_never_exceed_max_points(client) -> None:
    now = int(time.time() * 1000)
    body = client.get(f"/api/v1/samples?from={now - 7 * 86_400_000}&to={now}&bucket=1").json()
    assert body["point_count"] <= body["max_points"] == 1200
    assert body["bucket_applied_ms"] >= 7 * 86_400_000 / 1200


def test_samples_empty_range(client) -> None:
    body = client.get("/api/v1/samples?from=1000&to=2000").json()
    assert body["points"] == [] and body["point_count"] == 0


def test_samples_invalid_range_and_type(client) -> None:
    assert_error(client.get("/api/v1/samples?from=10&to=5"), 400, "invalid_range")
    assert_error(client.get("/api/v1/samples?from=abc"), 422, "invalid_parameter")


def test_events_list_and_filters(client) -> None:
    body = client.get("/api/v1/events").json()
    assert body["count"] == 1 and body["open_count"] == 1
    event = body["events"][0]
    assert event["is_open"] and event["duration_ms"] is None and "detail" not in event
    assert client.get("/api/v1/events?status=closed").json()["count"] == 0
    assert client.get("/api/v1/events?metric=memory").json()["count"] == 0
    assert_error(client.get("/api/v1/events?metric=gpu"), 400, "invalid_parameter")
    assert_error(client.get("/api/v1/events?status=maybe"), 400, "invalid_parameter")


def test_event_detail(client, populated) -> None:
    _, event_id = populated
    body = client.get(f"/api/v1/events/{event_id}").json()
    assert body["detail"]["trigger"]["z"] == 4.2
    assert_error(client.get("/api/v1/events/9999"), 404, "not_found")


def test_summary_covers_every_metric(client) -> None:
    body = client.get("/api/v1/summary?window=1h").json()
    assert set(body["metrics"]) == {"cpu", "memory", "disk_read", "disk_write", "net_sent",
                                    "net_recv"}
    assert body["metrics"]["disk_write"]["samples"] == 0
    assert body["metrics"]["disk_write"]["avg"] is None
    assert body["metrics"]["memory"]["avg"] == 25.0
    assert_error(client.get("/api/v1/summary?window=2d"), 400, "invalid_parameter")
    assert_error(client.get("/api/v1/summary?from=1"), 400, "invalid_parameter")


def test_unknown_api_path_uses_envelope(client) -> None:
    assert_error(client.get("/api/v1/nope"), 404, "not_found")


def test_dashboard_assets(client) -> None:
    index = client.get("/")
    assert index.status_code == 200 and "System Resource Monitor" in index.text
    assert client.get("/static/app.js").status_code == 200
    vendor = client.get("/static/vendor/chart.umd.min.js")
    assert vendor.status_code == 200
    assert vendor.headers["cache-control"] == "public, max-age=86400"
    assert index.headers["cache-control"] == "no-cache"


def test_openapi_lists_every_endpoint(client) -> None:
    paths = set(client.get("/openapi.json").json()["paths"])
    assert {"/api/v1/health", "/api/v1/system", "/api/v1/samples/latest", "/api/v1/samples",
            "/api/v1/events", "/api/v1/events/{event_id}", "/api/v1/summary"} <= paths
