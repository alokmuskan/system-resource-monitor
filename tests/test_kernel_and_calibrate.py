"""v1.0 additions: kernel activity counters, per-core CPU, schema v3, heatmap, calibration."""

from __future__ import annotations

import sqlite3
import sys
import time

import pytest
from conftest import FakeClock, make_config

from resmon.calibrate import _nice_rate, calibrate, replay, toml_snippet
from resmon.cli import main
from resmon.collector.metrics import PsutilSource, Reading, Snapshot, collect
from resmon.collector.rates import derive
from resmon.config import AnomalyConfig
from resmon.storage import repository
from resmon.storage.db import SCHEMA_VERSION, connect, quick_check

GIB = 1024**3
MIB = 1024**2
T0 = 1_800_000_000_000


def snap(mono_s: float, *, ctx: int | None, cores=(10.0, 90.0)) -> Snapshot:
    return Snapshot(
        ts_ms=T0 + int(mono_s * 1000), monotonic_ns=int(mono_s * 1e9), cpu_percent=50.0,
        mem_total_bytes=None, mem_used_bytes=None, mem_available_bytes=None, swap_used_bytes=None,
        disk_read_bytes=None, disk_write_bytes=None, disk_space_used_bytes=None,
        disk_space_total_bytes=None, net_sent_bytes=None, net_recv_bytes=None,
        cpu_per_core=cores, ctx_switches=ctx, interrupts=None if ctx is None else ctx // 2,
        soft_interrupts=None, syscalls=None, process_count=300,
    )


def reading(ts_ms: int, *, cpu: float, mem_pct: float = 50.0, cores=None, ctx=None) -> Reading:
    total = 16 * GIB
    return Reading(
        ts_ms=ts_ms, interval_ms=1000, cpu_percent=cpu, mem_total_bytes=total,
        mem_used_bytes=int(total * mem_pct / 100),
        mem_available_bytes=int(total * (100 - mem_pct) / 100), swap_used_bytes=0,
        disk_read_bps=1000.0, disk_write_bps=1000.0, disk_space_used_bytes=None,
        disk_space_total_bytes=None, net_sent_bps=10.0, net_recv_bps=10.0, is_gap=False,
        availability={}, errors=[], cpu_per_core=cores, ctx_switches_ps=ctx, process_count=250,
    )


# --------------------------------------------------------------------------- collection


def test_kernel_counters_become_rates() -> None:
    r = derive(snap(2.0, ctx=31_000), snap(0.0, ctx=1_000), configured_interval_ms=2000,
               gap_factor=3)
    assert r.ctx_switches_ps == 15_000.0 and r.interrupts_ps == 7_500.0
    assert r.syscalls_ps is None and r.soft_interrupts_ps is None  # not provided -> NULL
    assert r.cpu_per_core == (10.0, 90.0) and r.process_count == 300


def test_kernel_rates_null_on_first_tick_and_counter_reset_is_zero() -> None:
    first = derive(snap(1.0, ctx=5), None, configured_interval_ms=1000, gap_factor=3)
    assert first.ctx_switches_ps is None and first.cpu_per_core == (10.0, 90.0)
    reset = derive(snap(2.0, ctx=5), snap(1.0, ctx=1_000_000), configured_interval_ms=1000,
                   gap_factor=3)
    assert reset.ctx_switches_ps == 0.0 and "ctx_switches:counter_reset" in reset.errors


def test_per_core_values_are_clamped() -> None:
    r = derive(snap(1.0, ctx=1, cores=(-3.0, 120.0)), None, configured_interval_ms=1000,
               gap_factor=3)
    assert r.cpu_per_core == (0.0, 100.0)


def test_real_source_reports_kernel_group() -> None:
    source = PsutilSource()
    source.prime_cpu()
    s = collect(source, clock=FakeClock(), disk_space_path=".")
    assert s.availability["kernel"] == "ok"
    assert s.ctx_switches and s.ctx_switches > 0 and s.process_count and s.process_count > 1
    assert s.cpu_per_core and len(s.cpu_per_core) >= 1
    if sys.platform == "win32":
        assert s.soft_interrupts is None  # psutil always reports 0 here: stored as unknown
    elif sys.platform.startswith("linux"):
        assert s.syscalls is None


# --------------------------------------------------------------------------- storage v3


def test_v2_database_gains_v3_columns(tmp_path) -> None:
    path = tmp_path / "v2.db"
    con = connect(path)
    con.execute("PRAGMA user_version = 2")
    con.execute("CREATE TABLE s2 AS SELECT ts_ms, interval_ms FROM samples")  # a v2-shaped table
    con.execute("DROP TABLE samples")
    con.execute("CREATE TABLE samples (ts_ms INTEGER PRIMARY KEY, interval_ms INTEGER NOT NULL,"
                " cpu_percent REAL, mem_total_bytes INTEGER, mem_used_bytes INTEGER,"
                " mem_available_bytes INTEGER, swap_used_bytes INTEGER, disk_read_bps REAL,"
                " disk_write_bps REAL, disk_space_used_bytes INTEGER,"
                " disk_space_total_bytes INTEGER, net_sent_bps REAL, net_recv_bps REAL,"
                " is_gap INTEGER NOT NULL DEFAULT 0,"
                " availability_text TEXT NOT NULL DEFAULT '{}')")
    con.execute("INSERT INTO samples (ts_ms, interval_ms, cpu_percent) VALUES (1, 5000, 7.0)")
    con.commit()
    con.close()
    con = connect(path)
    assert con.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION == 4
    assert quick_check(con) == []
    old = repository.latest_sample(con)
    assert old["cpu_percent"] == 7.0 and old["ctx_switches_ps"] is None  # old rows stay NULL
    assert old["cpu_per_core"] is None


def test_roundtrip_and_series_include_kernel_metrics(tmp_path) -> None:
    con = connect(tmp_path / "t.db")
    repository.insert_sample(con, reading(T0, cpu=10, cores=(5.0, 15.0), ctx=1000.0))
    repository.insert_sample(con, reading(T0 + 1000, cpu=20, cores=(25.0, 35.0), ctx=3000.0))
    con.commit()
    latest = repository.latest_sample(con)
    assert latest["cpu_per_core"] == [25.0, 35.0] and latest["process_count"] == 250
    [point] = repository.series(con, from_ms=T0, to_ms=T0 + 2000, bucket_ms=2000)
    assert point["ctx_switches_ps"] == 2000.0 and point["process_count"] == 250


def test_core_heatmap_averages_buckets_and_leaves_gaps_empty(tmp_path) -> None:
    con = connect(tmp_path / "t.db")
    repository.insert_sample(con, reading(T0, cpu=10, cores=(10.0, 50.0)))
    repository.insert_sample(con, reading(T0 + 1000, cpu=10, cores=(30.0, 70.0)))
    repository.insert_sample(con, reading(T0 + 9000, cpu=10, cores=(100.0, 0.0)))
    con.commit()
    heat = repository.core_heatmap(con, from_ms=T0, to_ms=T0 + 10_000, columns=10)
    assert heat["cores"] == 2 and heat["bucket_ms"] == 1000
    assert heat["matrix"][0][0] == 10.0 and heat["matrix"][0][1] == 30.0
    assert heat["matrix"][0][5] is None  # no sample: empty, never 0 %
    assert heat["matrix"][1][9] == 0.0 and heat["column_samples"][9] == 1


def test_cores_endpoint(tmp_path) -> None:
    from fastapi.testclient import TestClient

    from resmon.api.app import create_app

    cfg = make_config(tmp_path)
    con = connect(cfg.storage.path)
    now = int(time.time() * 1000)
    repository.insert_sample(con, reading(now - 5000, cpu=10, cores=(10.0, 50.0)))
    con.commit()
    client = TestClient(create_app(cfg))
    body = client.get(f"/api/v1/cores?from={now - 10_000}&to={now}&columns=10").json()
    assert body["cores"] == 2 and len(body["matrix"][0]) == 10
    assert client.get("/api/v1/cores?columns=5").status_code == 422


# --------------------------------------------------------------------------- calibration


def history(con: sqlite3.Connection, cpu_values: list[float], mem_pct: float = 50.0,
            start: int = T0) -> None:
    for i, cpu in enumerate(cpu_values):
        repository.insert_sample(con, reading(start + i * 1000, cpu=cpu, mem_pct=mem_pct))
    con.commit()


def test_nice_rate_rounding() -> None:
    assert _nice_rate(3 * MIB) == 5 * MIB
    assert _nice_rate(21 * MIB) == 25 * MIB
    assert _nice_rate(0) == pytest.approx(0.1 * MIB)


def test_replay_counts_static_episodes() -> None:
    rows = [{"ts_ms": T0 + i * 1000, "interval_ms": 1000, "is_gap": False,
             "cpu_percent": cpu, "mem_total_bytes": None, "mem_used_bytes": None,
             "mem_available_bytes": None, "swap_used_bytes": None, "disk_read_bps": None,
             "disk_write_bps": None, "net_sent_bps": None, "net_recv_bps": None}
            for i, cpu in enumerate([10, 90, 90, 90] + [10] * 6 + [95, 95, 95] + [10] * 6)]
    assert replay(rows, AnomalyConfig())["cpu"] == 2


def test_busy_memory_baseline_is_raised_and_quiet_cpu_keeps_default(tmp_path) -> None:
    cfg = make_config(tmp_path)
    con = connect(cfg.storage.path)
    history(con, [5.0 + (i % 10) for i in range(120)], mem_pct=92.0)  # RAM idles at 92 %
    results, rows = calibrate(con, cfg, from_ms=T0, to_ms=T0 + 200_000)
    by = {r.metric: r for r in results}
    assert rows == 120
    assert by["memory"].episodes_current == 1  # the default 90 % would alert all day
    assert by["memory"].suggested == 97.0 and by["memory"].episodes_suggested == 0
    assert by["cpu"].suggested == 85.0  # never lowered below the documented default
    assert "threshold_pct = 97.0" in toml_snippet(results)


def test_calibrate_cli_requires_enough_history_and_never_overwrites(tmp_path) -> None:
    cfg = make_config(tmp_path)
    con = connect(cfg.storage.path)
    start = int(time.time() * 1000) - 200_000
    history(con, [10.0] * 5, start=start)
    con.close()
    out: list[str] = []
    argv = ["--db", cfg.storage.path, "--log-level", "ERROR"]
    assert main([*argv, "calibrate", "--window", "soon"], stdout=out.append,
                stderr=out.append) == 2  # an unreadable window is rejected
    assert main([*argv, "calibrate", "--window", "1d"], stdout=out.append,
                stderr=out.append) == 1
    assert any("only 5 samples" in line for line in out)
    existing = tmp_path / "config.toml"
    existing.write_text("# mine\n")
    con = connect(cfg.storage.path)
    history(con, [10.0] * 100, start=start + 10_000)
    con.close()
    out.clear()
    assert main([*argv, "calibrate", "--window", "1d", "--write", str(existing)],
                stdout=out.append, stderr=out.append) == 1
    assert existing.read_text() == "# mine\n"
