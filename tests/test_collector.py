"""The collector thread end to end: sample -> SQLite -> detector -> run record."""

from __future__ import annotations

import time

from conftest import FakeClock, ScriptedSource, make_config

from resmon.collector.runner import SamplingLoop
from resmon.storage import repository
from resmon.storage.db import connect


def run_loop(cfg, source, ticks: int) -> SamplingLoop:
    loop = SamplingLoop(cfg, source=source, clock=FakeClock(), max_ticks=ticks,
                        now_ms=lambda: 1_800_000_000_000)
    loop.start()
    loop.join(timeout=30)
    assert not loop.is_alive()
    assert loop.error is None, loop.error
    return loop


def test_loop_writes_samples_and_closes_its_run(tmp_path) -> None:
    cfg = make_config(tmp_path, **{"collector.interval_ms": 1000})
    loop = run_loop(cfg, ScriptedSource([10.0]), ticks=5)
    assert loop.status.samples_written == 5
    assert loop.status.state == "stopped"
    con = connect(cfg.storage.path)
    counts = repository.table_counts(con)
    assert counts["samples"] == 5 and counts["runs"] == 1
    run = con.execute("SELECT ended_at_ms, exit_reason, host, psutil_version, sample_interval_ms "
                      "FROM collector_runs").fetchone()
    assert run[0] is not None and run[1] == "signal"
    assert run[2] and run[3] != "0.0.0" and run[4] == 1000  # real metadata, not placeholders
    points = repository.series(con, from_ms=0, to_ms=2_000_000_000_000, bucket_ms=1000)
    assert points[0]["disk_read_bps"] is None  # first sample has no rate baseline (RC-04)
    assert points[1]["disk_read_bps"] == 1024 * 1024  # 1 MiB per 1 s tick
    assert loop.status.overhead["cycles"] == 5


def test_injected_cpu_overload_becomes_one_persisted_episode(tmp_path) -> None:
    cfg = make_config(tmp_path, **{"collector.interval_ms": 1000})
    script = [10.0] * 5 + [99.0] * 10 + [5.0] * 10
    run_loop(cfg, ScriptedSource(script), ticks=len(script))
    con = connect(cfg.storage.path)
    events = repository.list_events(con, from_ms=0, to_ms=2_000_000_000_000, metric="cpu",
                                    rule="static_threshold")
    assert len(events) == 1
    event = repository.get_event(con, events[0]["id"])
    assert event["end_reason"] == "cleared"
    assert event["severity"] == "critical"  # 99 >= 85 + 10
    assert event["peak_value"] == 99.0
    assert event["detail"]["trigger"]["limit"] == 85.0
    assert event["detail"]["close"]["end_reason"] == "cleared"


def test_episode_open_at_shutdown_is_closed(tmp_path) -> None:
    cfg = make_config(tmp_path, **{"collector.interval_ms": 1000})
    run_loop(cfg, ScriptedSource([99.0]), ticks=6)
    con = connect(cfg.storage.path)
    assert repository.count_open_events(con) == 0
    [event] = repository.list_events(con, from_ms=0, to_ms=2_000_000_000_000, metric="cpu",
                                     rule="static_threshold")
    assert event["end_reason"] == "shutdown_unknown"


def test_startup_repairs_a_killed_run(tmp_path) -> None:
    cfg = make_config(tmp_path, **{"collector.interval_ms": 1000})
    con = connect(cfg.storage.path)
    repository.open_run(con, started_at_ms=1_800_000_000_000 - 60_000, host="h", platform="p", python_version="3",
                        psutil_version="7", app_version="0", sample_interval_ms=1000)
    con.close()
    run_loop(cfg, ScriptedSource([10.0]), ticks=1)
    con = connect(cfg.storage.path)
    reasons = [r[0] for r in con.execute("SELECT exit_reason FROM collector_runs ORDER BY id")]
    assert reasons == ["shutdown_unknown", "signal"]


def test_stop_interrupts_the_wait_promptly(tmp_path) -> None:
    cfg = make_config(tmp_path, **{"collector.interval_ms": 10000})
    loop = SamplingLoop(cfg, source=ScriptedSource([10.0]))  # real clock, 10 s interval
    loop.start()
    assert loop.ready.wait(10)
    started = time.monotonic()
    loop.stop()
    loop.join(timeout=5)
    assert not loop.is_alive()
    assert time.monotonic() - started < 3  # did not sleep out the 10 s interval
    assert loop.status.state == "stopped"


def test_unwritable_database_reports_failure(tmp_path) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("x")
    cfg = make_config(tmp_path, **{"storage.path": str(blocker / "resmon.db")})
    loop = SamplingLoop(cfg, source=ScriptedSource([10.0]), clock=FakeClock(), max_ticks=1)
    loop.start()
    loop.join(timeout=10)
    assert loop.error is not None
    assert loop.status.state == "failed"


def _restart(cfg, wall_ms: int) -> None:
    loop = SamplingLoop(cfg, source=ScriptedSource([10.0]), clock=FakeClock(wall_ms=wall_ms),
                        max_ticks=2, now_ms=lambda: 1_800_000_000_000)
    loop.start()
    loop.join(timeout=30)


def test_restart_after_long_stop_marks_a_gap_row(tmp_path) -> None:
    """AC-07: stop longer than gap_factor x interval, restart -> is_gap row, NULL rates."""
    cfg = make_config(tmp_path, **{"collector.interval_ms": 1000})
    _restart(cfg, 1_800_000_000_000)            # rows at +1 s, +2 s
    _restart(cfg, 1_800_000_000_000 + 60_000)   # resumes a minute later
    _restart(cfg, 1_800_000_000_000 + 63_500)   # quick restart: 1.5 s after the last row
    con = connect(cfg.storage.path)
    rows = con.execute("SELECT ts_ms, is_gap, disk_read_bps FROM samples ORDER BY ts_ms").fetchall()
    assert [r[1] for r in rows] == [0, 0, 1, 0, 0, 0]
    assert rows[2][2] is None  # the gap row never carries a rate spike
