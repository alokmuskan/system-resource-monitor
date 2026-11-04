"""OE-01 top processes: CPU from two scans, pid reuse, privacy, attribution, monitor lifecycle."""

from __future__ import annotations

import sys

import psutil
import pytest
from conftest import FakeClock, ScriptedSource, make_config

from resmon.collector.processes import (
    ProcessMonitor,
    ProcessSampler,
    PsutilProcessTable,
    RawProcess,
    attribution,
)
from resmon.collector.runner import SamplingLoop
from resmon.storage import repository
from resmon.storage.db import connect

MIB = 1024**2


class FakeTable:
    def __init__(self, scans: list[list[RawProcess]], skipped: int = 0) -> None:
        self.scans = scans
        self.skipped = skipped
        self.calls = 0

    def scan(self):
        rows = self.scans[min(self.calls, len(self.scans) - 1)]
        self.calls += 1
        return rows, self.skipped


class Ticker:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        value = self.t
        self.t += 2.0  # each scan is 2 s after the previous one
        return value


def sampler(scans, *, cpus: int = 4, skipped: int = 0) -> ProcessSampler:
    return ProcessSampler(FakeTable(scans, skipped), cpu_count=cpus, mem_total=1000 * MIB,
                          monotonic=Ticker(), now_ms=lambda: 1_800_000_000_000)


def proc(pid: int, cpu_s: float, rss_mib: int = 10, name: str | None = None,
         created: float = 1.0) -> RawProcess:
    return RawProcess(pid, name or f"p{pid}", created, cpu_s, rss_mib * MIB)


def test_first_scan_only_primes_cpu() -> None:
    s = sampler([[proc(10, 5.0)]])
    snap = s.sample()
    assert snap["warming_up"] is True
    assert snap["top_cpu"][0]["cpu_percent"] is None


def test_cpu_is_normalised_to_the_whole_machine() -> None:
    # 4 CPU-seconds over 2 wall seconds on a 4-core machine = 2 of 4 cores = 50 %
    s = sampler([[proc(10, 0.0), proc(11, 0.0)], [proc(10, 4.0), proc(11, 0.4)]])
    s.sample()
    snap = s.sample()
    assert snap["warming_up"] is False
    assert [(p["pid"], p["cpu_percent"]) for p in snap["top_cpu"]] == [(10, 50.0), (11, 5.0)]


def test_recycled_pid_is_not_compared_with_the_old_program() -> None:
    s = sampler([[proc(10, 100.0, created=1.0)], [proc(10, 0.5, created=2.0)]])
    s.sample()
    assert s.sample()["top_cpu"][0]["cpu_percent"] is None  # new process: no baseline yet


def test_memory_ranking_and_percent() -> None:
    s = sampler([[proc(1, 0, 50), proc(2, 0, 300), proc(3, 0, 120)]])
    snap = s.sample(limit=2)
    assert [p["pid"] for p in snap["top_memory"]] == [2, 3]
    assert snap["top_memory"][0]["mem_percent"] == 30.0


def test_idle_pseudo_process_is_ignored_and_skips_are_counted() -> None:
    s = sampler([[proc(0, 999.0, name="System Idle Process"), proc(5, 1.0)]], skipped=3)
    snap = s.sample()
    assert all(p["pid"] != 0 for p in snap["top_cpu"])
    assert snap["process_count"] == 4 and snap["skipped_access_denied"] == 3


def test_snapshot_contains_no_command_lines_or_users() -> None:
    s = sampler([[proc(5, 1.0)], [proc(5, 2.0)]])
    s.sample()
    row = s.sample()["top_cpu"][0]
    assert set(row) == {"pid", "name", "cpu_percent", "rss_bytes", "mem_percent"}


def test_attribution_only_for_cpu_and_memory() -> None:
    s = sampler([[proc(5, 1.0)], [proc(5, 3.0)]])
    s.sample()
    snap = s.sample()
    assert attribution(snap, "cpu")["processes"][0]["pid"] == 5
    assert attribution(snap, "memory")["basis"] == "rss_bytes"
    assert attribution(snap, "disk_read") is None  # per-process I/O is not attributable (L-07)
    assert attribution(None, "cpu") is None


def test_real_backend_returns_this_process() -> None:
    sampler_ = ProcessSampler()
    sampler_.sample(limit=1000)
    snap = sampler_.sample(limit=1000)
    pids = {p["pid"] for p in snap["top_memory"]}
    assert psutil.Process().pid in pids
    assert snap["scan_ms"] < 2000


@pytest.mark.skipif(sys.platform != "win32", reason="bulk table is Windows-only")
def test_windows_bulk_table_matches_psutil() -> None:
    from resmon.collector.processes import WindowsProcessTable

    rows, _ = WindowsProcessTable().scan()
    me = next(r for r in rows if r.pid == psutil.Process().pid)
    expected = psutil.Process().memory_info().rss
    assert abs(me.rss_bytes - expected) < 64 * MIB
    assert me.name.lower().startswith("python")
    assert len(rows) >= len(PsutilProcessTable().scan()[0]) * 0.9


def test_monitor_produces_snapshot_and_stops() -> None:
    s = sampler([[proc(5, 1.0)], [proc(5, 2.0)]])
    monitor = ProcessMonitor(s, refresh_s=0.05)
    monitor.start()
    assert monitor.ready.wait(5)
    assert monitor.latest is not None and monitor.latest["warming_up"] is False
    monitor.stop()
    monitor.join(timeout=5)
    assert not monitor.is_alive()


class StaticMonitor:
    """Stands in for ProcessMonitor inside the collector."""

    def __init__(self, snapshot) -> None:
        self.latest = snapshot


def test_cpu_episode_records_attribution(tmp_path) -> None:
    s = sampler([[proc(42, 0.0, name="hog.exe")], [proc(42, 7.0, name="hog.exe")]])
    s.sample()
    monitor = StaticMonitor(s.sample())
    cfg = make_config(tmp_path, **{"collector.interval_ms": 1000})
    loop = SamplingLoop(cfg, source=ScriptedSource([99.0]), clock=FakeClock(), max_ticks=5,
                        processes=monitor)  # type: ignore[arg-type]
    loop.start()
    loop.join(timeout=30)
    con = connect(cfg.storage.path)
    [event] = repository.list_events(con, from_ms=0, to_ms=2_000_000_000_000, metric="cpu",
                                     rule="static_threshold")
    detail = repository.get_event(con, event["id"])["detail"]
    assert detail["attribution"]["processes"][0]["name"] == "hog.exe"
    assert detail["attribution"]["processes"][0]["cpu_percent"] == 87.5  # 7 s / (2 s x 4)
