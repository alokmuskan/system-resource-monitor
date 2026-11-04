"""Storage: schema, migration, write/read paths, retention, repair (DATABASE_DESIGN.md)."""

from __future__ import annotations

import sqlite3

import pytest

from resmon.collector.metrics import Reading
from resmon.storage import repository
from resmon.storage.db import (
    SCHEMA_VERSION,
    StorageUnavailable,
    connect,
    connect_readonly,
    quick_check,
)

DAY = repository.DAY_MS
NOW = 1_800_000_000_000
GIB = 1024**3


def make_reading(ts_ms: int, cpu: float | None = 20.0, *, is_gap: bool = False,
                 disk_read: float | None = 1000.0) -> Reading:
    return Reading(
        ts_ms=ts_ms, interval_ms=1000, cpu_percent=cpu, mem_total_bytes=16 * GIB,
        mem_used_bytes=8 * GIB, mem_available_bytes=8 * GIB, swap_used_bytes=0,
        disk_read_bps=disk_read, disk_write_bps=0.0, disk_space_used_bytes=GIB,
        disk_space_total_bytes=4 * GIB, net_sent_bps=1.5, net_recv_bps=2.5, is_gap=is_gap,
        availability={"cpu": "ok", "disk_io": "unsupported"}, errors=[],
    )


@pytest.fixture
def con(tmp_path):
    connection = connect(tmp_path / "t.db")
    yield connection
    connection.close()


def add_event(con, *, metric="cpu", rule="static_threshold", started=NOW, peak=90.0) -> int:
    return repository.insert_event(
        con, rule=rule, metric=metric, severity="warning", started_at_ms=started,
        peak_value=peak, threshold_value=85.0, sample_count=1, detail={"rule": rule},
    )


# --------------------------------------------------------------------------- schema


def test_schema_created_with_version_and_wal(con) -> None:
    assert quick_check(con) == []
    assert con.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert con.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"


def test_init_is_idempotent(tmp_path) -> None:
    for _ in range(3):
        connect(tmp_path / "t.db").close()
    assert quick_check(connect(tmp_path / "t.db")) == []


def test_migrates_prototype_schema_and_keeps_samples(tmp_path) -> None:
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.executescript(
        """
        CREATE TABLE runs (run_id INTEGER PRIMARY KEY, started_at_ms INTEGER);
        CREATE TABLE episodes (episode_id INTEGER PRIMARY KEY, rule TEXT);
        CREATE TABLE samples (ts_ms INTEGER PRIMARY KEY, interval_ms INTEGER NOT NULL,
            cpu_percent REAL, mem_total_bytes INTEGER, mem_used_bytes INTEGER,
            mem_available_bytes INTEGER, swap_used_bytes INTEGER, disk_read_bps REAL,
            disk_write_bps REAL, disk_space_used_bytes INTEGER, disk_space_total_bytes INTEGER,
            net_sent_bps REAL, net_recv_bps REAL, is_gap INTEGER NOT NULL DEFAULT 0,
            availability_text TEXT NOT NULL DEFAULT '{}');
        INSERT INTO samples (ts_ms, interval_ms, cpu_percent, availability_text)
            VALUES (1, 5000, 12.0, '{''cpu'': ''ok''}');
        PRAGMA user_version = 1;
        """
    )
    old.close()
    con = connect(path)
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"samples", "anomaly_events", "collector_runs"} <= tables
    assert not {"runs", "episodes"} & tables
    latest = repository.latest_sample(con)
    assert latest["cpu_percent"] == 12.0
    assert latest["availability"] == {"cpu": "ok"}  # prototype rows stored a Python repr


# --------------------------------------------------------------------------- samples


def test_sample_roundtrip_with_derived_percentages(con) -> None:
    repository.insert_sample(con, make_reading(NOW, cpu=33.333))
    con.commit()
    s = repository.latest_sample(con)
    assert s["cpu_percent"] == 33.3
    assert s["mem_percent"] == 50.0
    assert s["disk_space_percent"] == 25.0
    assert s["availability"] == {"cpu": "ok", "disk_io": "unsupported"}
    assert s["ts_iso"].endswith("Z")


def test_duplicate_timestamp_is_an_integrity_error(con) -> None:
    repository.insert_sample(con, make_reading(NOW))
    with pytest.raises(sqlite3.IntegrityError):
        repository.insert_sample(con, make_reading(NOW))


def test_series_buckets_average_and_keep_null_and_gaps(con) -> None:
    for i, cpu in enumerate([10.0, 20.0, None, 40.0]):
        repository.insert_sample(con, make_reading(NOW + i * 1000, cpu, is_gap=(i == 3),
                                                   disk_read=None))
    con.commit()
    points = repository.series(con, from_ms=NOW, to_ms=NOW + 4000, bucket_ms=2000)
    assert [p["ts_ms"] for p in points] == [NOW, NOW + 2000]
    assert points[0]["cpu_percent"] == 15.0 and points[0]["sample_count"] == 2
    assert points[1]["cpu_percent"] == 40.0  # AVG ignores NULL
    assert points[1]["any_gap"] is True and points[0]["any_gap"] is False
    assert points[0]["disk_read_bps"] is None  # never a fake zero
    assert points[0]["mem_percent"] == 50.0


@pytest.mark.parametrize("range_ms", [60_000, 3_600_000, 86_400_000, 7 * DAY])
def test_bucket_choice_bounds(range_ms) -> None:
    bucket = repository.choose_bucket_ms(0, range_ms, interval_ms=5000, max_points=1200,
                                         requested=None)
    assert bucket >= 5000
    assert range_ms / bucket <= 1200
    tiny = repository.choose_bucket_ms(0, range_ms, interval_ms=5000, max_points=1200,
                                       requested=1)
    assert tiny >= 5000 and range_ms / tiny <= 1200


# --------------------------------------------------------------------------- events and runs


def test_only_one_open_episode_per_rule_and_metric(con) -> None:
    add_event(con)
    add_event(con, rule="zscore")  # a different rule may be open at the same time
    with pytest.raises(sqlite3.IntegrityError):
        add_event(con)


def test_close_is_guarded_and_idempotent(con) -> None:
    event_id = add_event(con)
    kwargs = {"ended_at_ms": NOW + 5000, "end_reason": "cleared", "peak_value": 95.0,
                  "severity": "critical", "sample_count": 6, "detail": {"close": {}}}
    assert repository.close_event(con, event_id, **kwargs) == 1
    assert repository.close_event(con, event_id, **kwargs) == 0
    event = repository.get_event(con, event_id)
    assert event["duration_ms"] == 5000 and event["severity"] == "critical"
    assert event["detail"] == {"close": {}}


def test_list_events_overlap_and_status_filters(con) -> None:
    old = add_event(con, started=NOW - 10 * 60_000)
    repository.close_event(con, old, ended_at_ms=NOW - 9 * 60_000, end_reason="cleared",
                           peak_value=90.0, severity="warning", sample_count=1, detail={})
    add_event(con, metric="memory", started=NOW - 60_000)
    events = repository.list_events(con, from_ms=NOW - 5 * 60_000, to_ms=NOW)
    assert [e["metric"] for e in events] == ["memory"]  # the old one ended before the window
    assert repository.list_events(con, from_ms=0, to_ms=NOW, status="closed")[0]["id"] == old
    assert len(repository.list_events(con, from_ms=0, to_ms=NOW, metric="cpu")) == 1
    assert "detail" not in events[0]


def test_repair_orphans_closes_at_last_sample_never_before_start(con) -> None:
    repository.insert_sample(con, make_reading(NOW))
    con.commit()
    run_id = repository.open_run(con, started_at_ms=NOW - 1000, host="h", platform="p",
                                 python_version="3", psutil_version="7", app_version="0",
                                 sample_interval_ms=1000)
    late = add_event(con, started=NOW + 60_000)  # its samples were never written
    assert repository.repair_orphans(con) == (1, 1)
    assert repository.current_run(con) is None
    event = repository.get_event(con, late)
    assert event["end_reason"] == "shutdown_unknown"
    assert event["ended_at_ms"] == NOW + 60_000
    row = con.execute("SELECT ended_at_ms, exit_reason FROM collector_runs WHERE id = ?",
                      (run_id,)).fetchone()
    assert row == (NOW, "shutdown_unknown")


# --------------------------------------------------------------------------- retention / stats


def test_prune_respects_retention_and_keeps_open_episodes(con) -> None:
    repository.insert_sample(con, make_reading(NOW - 8 * DAY))
    repository.insert_sample(con, make_reading(NOW - 1 * DAY))
    con.commit()
    open_old = add_event(con, started=NOW - 100 * DAY)
    closed_old = add_event(con, metric="memory", started=NOW - 100 * DAY)
    repository.close_event(con, closed_old, ended_at_ms=NOW - 99 * DAY, end_reason="cleared",
                           peak_value=1.0, severity="warning", sample_count=1, detail={})
    args = {"samples_days": 7, "events_days": 90, "runs_days": 90, "now_ms": NOW}
    assert repository.prune(con, dry_run=True, **args) == {"samples": 1, "events": 1, "runs": 0}
    assert repository.table_counts(con)["samples"] == 2  # dry run deleted nothing
    assert repository.prune(con, **args) == {"samples": 1, "events": 1, "runs": 0}
    assert repository.get_event(con, open_old) is not None


def test_prune_zero_days_disables_pruning(con) -> None:
    repository.insert_sample(con, make_reading(NOW - 365 * DAY))
    con.commit()
    result = repository.prune(con, samples_days=0, events_days=0, runs_days=0, now_ms=NOW)
    assert result == {"samples": 0, "events": 0, "runs": 0}


def test_summary_nearest_rank_p95(con) -> None:
    for i in range(1, 21):
        repository.insert_sample(con, make_reading(NOW + i * 1000, float(i)))
    con.commit()
    summary = repository.summary(con, from_ms=NOW, to_ms=NOW + 30_000)
    cpu = summary["metrics"]["cpu"]
    assert (cpu["min"], cpu["max"], cpu["avg"], cpu["p95"]) == (1.0, 20.0, 10.5, 19.0)
    assert summary["metrics"]["memory"]["avg"] == 50.0
    assert summary["sample_count"] == 20


# --------------------------------------------------------------------------- read-only access


def test_readonly_connection_cannot_write(con, tmp_path) -> None:
    ro = connect_readonly(tmp_path / "t.db")
    with pytest.raises(sqlite3.Error):
        ro.execute("DELETE FROM samples")
    ro.close()


def test_readonly_missing_database_is_storage_unavailable(tmp_path) -> None:
    with pytest.raises(StorageUnavailable):
        connect_readonly(tmp_path / "missing.db")
    assert not (tmp_path / "missing.db").exists()  # never silently created
