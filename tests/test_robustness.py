"""Robustness cases: second instance (T-ROB-04, D-023) and a failing metric (T-ROB-01, NFR-07)."""

from __future__ import annotations

from conftest import FakeClock, ScriptedSource, make_config

from resmon.cli import main
from resmon.collector.metrics import Reading
from resmon.collector.runner import CollectorConflict, SamplingLoop
from resmon.storage import repository
from resmon.storage.db import connect

NOW = 1_800_000_000_000


def live_other_collector(db_path: str, *, last_sample_age_ms: int) -> int:
    """Leave an open run with a sample ``last_sample_age_ms`` before NOW, as a running peer would."""
    con = connect(db_path)
    run_id = repository.open_run(con, started_at_ms=NOW - 600_000, host="other-host", platform="p",
                                 python_version="3", psutil_version="7", app_version="1",
                                 sample_interval_ms=5000)
    repository.insert_sample(con, Reading(
        ts_ms=NOW - last_sample_age_ms, interval_ms=5000, cpu_percent=1.0, mem_total_bytes=None,
        mem_used_bytes=None, mem_available_bytes=None, swap_used_bytes=None, disk_read_bps=None,
        disk_write_bps=None, disk_space_used_bytes=None, disk_space_total_bytes=None,
        net_sent_bps=None, net_recv_bps=None, is_gap=False, availability={}, errors=[]))
    con.commit()
    con.close()
    return run_id


def start(cfg, source=None) -> SamplingLoop:
    loop = SamplingLoop(cfg, source=source or ScriptedSource([10.0]), clock=FakeClock(wall_ms=NOW),
                        max_ticks=3, now_ms=lambda: NOW)
    loop.start()
    loop.join(timeout=30)
    return loop


def test_second_collector_is_refused_and_the_live_run_is_untouched(tmp_path) -> None:
    cfg = make_config(tmp_path, **{"collector.interval_ms": 1000})
    run_id = live_other_collector(cfg.storage.path, last_sample_age_ms=4000)  # < 3 x 5 s
    loop = start(cfg)
    assert isinstance(loop.error, CollectorConflict)
    assert "other-host" in str(loop.error) and loop.status.state == "failed"
    con = connect(cfg.storage.path)
    assert repository.current_run(con)["id"] == run_id  # not "repaired" while it is alive
    assert repository.table_counts(con)["runs"] == 1    # no run of our own was opened


def test_stale_open_run_is_a_crash_leftover_and_is_repaired(tmp_path) -> None:
    cfg = make_config(tmp_path, **{"collector.interval_ms": 1000})
    live_other_collector(cfg.storage.path, last_sample_age_ms=60_000)  # > 3 x 5 s
    loop = start(cfg)
    assert loop.error is None and loop.status.samples_written == 3
    con = connect(cfg.storage.path)
    reasons = [r[0] for r in con.execute("SELECT exit_reason FROM collector_runs ORDER BY id")]
    assert reasons == ["shutdown_unknown", "signal"]


def test_cli_exits_with_code_3_on_conflict(tmp_path) -> None:
    cfg = make_config(tmp_path, **{"collector.interval_ms": 1000})
    live_other_collector(cfg.storage.path, last_sample_age_ms=-10_000_000_000)  # "fresh" vs now
    err: list[str] = []
    code = main(["--db", cfg.storage.path, "--log-level", "CRITICAL", "collect", "--count", "1"],
                stdout=err.append, stderr=err.append, source=ScriptedSource([10.0]),
                clock=FakeClock())
    assert code == 3
    assert any("another collector" in line for line in err)


class BrokenDiskSource(ScriptedSource):
    def disk_io(self):  # every tick fails, like a driver error
        raise RuntimeError("driver exploded")


def test_failing_metric_does_not_stop_collection(tmp_path) -> None:
    """T-ROB-01 / NFR-07: the sample is stored with that metric NULL; the rest is intact."""
    cfg = make_config(tmp_path, **{"collector.interval_ms": 1000})
    loop = start(cfg, source=BrokenDiskSource([42.0]))
    assert loop.error is None and loop.status.samples_written == 3
    assert loop.status.metric_errors >= 3
    latest = repository.latest_sample(connect(cfg.storage.path))
    assert latest["disk_read_bps"] is None and latest["disk_write_bps"] is None
    assert latest["availability"]["disk_io"] == "error"
    assert latest["cpu_percent"] == 42.0 and latest["net_sent_bps"] is not None
