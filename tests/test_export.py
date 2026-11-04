"""OE-02 export: bounded ranges, units, null handling, layouts, events, API and CLI."""

from __future__ import annotations

import csv
import io
import json
import time

import pytest
from conftest import make_config
from fastapi.testclient import TestClient

from resmon import export
from resmon.api.app import create_app
from resmon.cli import main
from resmon.collector.metrics import Reading
from resmon.storage import repository
from resmon.storage.db import connect

GIB = 1024**3
T0 = 1_800_000_000_000


def reading(ts_ms: int, cpu: float | None) -> Reading:
    return Reading(
        ts_ms=ts_ms, interval_ms=1000, cpu_percent=cpu, mem_total_bytes=16 * GIB,
        mem_used_bytes=4 * GIB, mem_available_bytes=12 * GIB, swap_used_bytes=0,
        disk_read_bps=None, disk_write_bps=2048.5, disk_space_used_bytes=None,
        disk_space_total_bytes=None, net_sent_bps=0.0, net_recv_bps=1.0, is_gap=False,
        availability={}, errors=[],
    )


@pytest.fixture
def db(tmp_path):
    cfg = make_config(tmp_path)
    con = connect(cfg.storage.path)
    for i, cpu in enumerate([10.0, None, 30.0]):
        repository.insert_sample(con, reading(T0 + i * 1000, cpu))
    con.commit()
    event_id = repository.insert_event(
        con, rule="static_threshold", metric="cpu", severity="critical", started_at_ms=T0,
        peak_value=99.0, threshold_value=85.0, sample_count=3,
        detail={"attribution": {"processes": [{"pid": 7, "name": "hog.exe"}]}},
    )
    repository.close_event(con, event_id, ended_at_ms=T0 + 2000, end_reason="cleared",
                           peak_value=99.0, severity="critical", sample_count=3,
                           detail={"attribution": {"processes": [{"pid": 7, "name": "hog.exe"}]}})
    yield cfg, con
    con.close()


def text(con, **kwargs) -> str:
    return "".join(export.stream(con, from_ms=T0, to_ms=T0 + 10_000, **kwargs))


@pytest.mark.parametrize(("from_ms", "to_ms", "message"), [
    (None, T0, "required"),
    (T0, T0, "earlier"),
    (T0, T0 + 40 * repository.DAY_MS, "too large"),
])
def test_ranges_must_be_bounded(from_ms, to_ms, message) -> None:
    with pytest.raises(export.ExportError, match=message):
        export.validate(from_ms, to_ms, fmt="csv", layout="long", dataset="samples")


def test_long_csv_has_units_and_empty_nulls(db) -> None:
    _, con = db
    rows = list(csv.DictReader(io.StringIO(text(con))))
    assert list(rows[0]) == export.LONG_HEADER
    assert len(rows) == 3 * len(export.EXPORT_METRICS)
    cpu = [r for r in rows if r["metric"] == "cpu_percent"]
    assert [r["value"] for r in cpu] == ["10.0", "", "30.0"]  # null -> empty, never 0
    assert {r["unit"] for r in cpu} == {"percent"}
    write = next(r for r in rows if r["metric"] == "disk_write_bps")
    assert write["value"] == "2048.5" and write["unit"] == "bytes_per_second"
    assert next(r for r in rows if r["metric"] == "disk_read_bps")["value"] == ""


def test_wide_csv_one_row_per_sample(db) -> None:
    _, con = db
    rows = list(csv.DictReader(io.StringIO(text(con, layout="wide"))))
    assert len(rows) == 3 and rows[1]["cpu_percent"] == "" and rows[0]["mem_percent"] == "25.0"
    assert rows[0]["timestamp"].endswith("Z") and rows[0]["is_gap"] == "0"


def test_json_export_keeps_null(db) -> None:
    _, con = db
    body = json.loads(text(con, fmt="json"))
    assert body["units"]["cpu_percent"] == "percent"
    assert [s["cpu_percent"] for s in body["samples"]] == [10.0, None, 30.0]


def test_events_csv_includes_top_processes(db) -> None:
    _, con = db
    [row] = list(csv.DictReader(io.StringIO(text(con, dataset="events"))))
    assert row["metric"] == "cpu" and row["duration_s"] == "2.0"
    assert row["unit"] == "percent" and row["top_processes"] == "hog.exe (7)"


def test_parse_time_forms() -> None:
    now = T0
    assert export.parse_time("now", now_ms=now) == now
    assert export.parse_time("-2h", now_ms=now) == now - 7_200_000
    assert export.parse_time(str(T0 - 5), now_ms=now) == T0 - 5
    assert export.parse_time("2026-11-04T10:00", now_ms=now) > 0
    with pytest.raises(export.ExportError):
        export.parse_time("yesterday", now_ms=now)


def test_api_export_download(db) -> None:
    cfg, _ = db
    client = TestClient(create_app(cfg))
    response = client.get(f"/api/v1/export?from={T0}&to={T0 + 10_000}&layout=wide")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    assert "attachment" in response.headers["content-disposition"]
    assert len(response.text.strip().splitlines()) == 4
    bad = client.get("/api/v1/export?from=5")
    assert bad.status_code == 400 and bad.json()["error"]["code"] == "invalid_range"
    bad = client.get(f"/api/v1/export?from={T0}&to={T0 + 1}&format=xml")
    assert bad.json()["error"]["code"] == "invalid_parameter"


def test_cli_export_writes_file(db, tmp_path) -> None:
    cfg, _ = db
    config = tmp_path / "c.toml"
    config.write_text(f'[storage]\npath = "{cfg.storage.path.replace(chr(92), "/")}"\n'
                      f'[logging]\npath = "{(tmp_path / "l.log").as_posix()}"\n')
    out_file = tmp_path / "out.csv"
    out: list[str] = []
    code = main(["--config", str(config), "db", "export", "--from", str(T0), "--to",
                 str(T0 + 10_000), "--dataset", "events", "-o", str(out_file)],
                stdout=out.append, stderr=out.append)
    assert code == 0, out
    assert "hog.exe" in out_file.read_text(encoding="utf-8")
    code = main(["--config", str(config), "db", "export", "--to", "now"],
                stdout=out.append, stderr=out.append)
    assert code == 2  # no start: exports must be bounded


def test_processes_endpoint_disabled_by_default(db) -> None:
    cfg, _ = db
    client = TestClient(create_app(cfg))
    assert client.get("/api/v1/system").json()["processes_enabled"] is False
    response = client.get("/api/v1/processes")
    assert response.status_code == 404 and "--processes" in response.json()["error"]["message"]


def test_processes_endpoint_serves_cached_snapshot(db) -> None:
    cfg, _ = db

    class Monitor:
        refresh_s = 2.0

        def __init__(self) -> None:
            self.latest = {"ts_ms": int(time.time() * 1000), "warming_up": False, "top_cpu": [],
                           "top_memory": [], "process_count": 0, "skipped_access_denied": 0,
                           "scan_ms": 1.0, "backend": "Fake"}

    client = TestClient(create_app(cfg, processes=Monitor()))  # type: ignore[arg-type]
    body = client.get("/api/v1/processes").json()
    assert body["refresh_ms"] == 2000 and body["age_ms"] >= 0
    assert client.get("/api/v1/system").json()["processes_enabled"] is True
