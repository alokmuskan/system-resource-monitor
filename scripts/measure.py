"""Phase 7 measurements: turn the NFR targets into recorded numbers (TESTING_PLAN.md §6).

Runs the real application as subprocesses against throw-away databases and records:

* T-START-01  first sample after process start            (NFR-05)
* T-PERF-01   whole-process CPU of the collector           (NFR-01) at 5 s, 1 s, and with --processes
* T-E2E-02    freshness: sample age when a 5 s poller first sees it   (NFR-03)
* T-E2E-04    CPU of the full app (collector + server) while polled
* T-DB-03     hard kill -> integrity, no lost commits, run repaired, restart gap row  (NFR-08, AC-06/07)
* T-PERF-02   API p95 for a 1-hour window                  (NFR-04)
* T-DB-04     bytes per row -> 7-day size at 5 s and 1 s   (NFR-06)
* T-ACC-01    known disk write / loopback transfer vs. integrated measured rates  (NFR-02, AC-02)

Usage:  python scripts/measure.py [--quick] [--out docs/evidence/measurements.md]

``--quick`` shortens every window (for a smoke run); use the default for recorded evidence.
Nothing here touches ``data/resmon.db``. Takes ~5 minutes; keep the machine otherwise idle.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import socket
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any

import psutil

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from resmon.storage import repository
from resmon.storage.db import connect, quick_check

MIB = 1024 * 1024
DAY = 86_400_000


# --------------------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------------------


class Instance:
    """One ``python -m resmon`` subprocess with its own config, database and log."""

    def __init__(self, workdir: Path, name: str, args: list[str]) -> None:
        self.dir = workdir / name
        self.dir.mkdir(parents=True, exist_ok=True)
        self.db = self.dir / "resmon.db"
        config = self.dir / "config.toml"
        config.write_text(
            f'[storage]\npath = "{self.db.as_posix()}"\n'
            f'[logging]\npath = "{(self.dir / "resmon.log").as_posix()}"\nlevel = "WARNING"\n',
            encoding="utf-8",
        )
        self.args = [sys.executable, "-m", "resmon", "--config", str(config), *args]
        self.proc: subprocess.Popen[bytes] | None = None
        self.started = 0.0

    def start(self) -> Instance:
        self.started = time.perf_counter()
        self.proc = subprocess.Popen(self.args, cwd=ROOT, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL)
        return self

    @property
    def pid(self) -> int:
        assert self.proc is not None
        return self.proc.pid

    def cpu_seconds(self) -> float:
        times = psutil.Process(self.pid).cpu_times()
        return times.user + times.system

    def rows(self) -> int:
        if not self.db.exists():
            return 0
        try:
            con = sqlite3.connect(f"{self.db.resolve().as_uri()}?mode=ro", uri=True, timeout=5)
            try:
                return con.execute("SELECT COUNT(*) FROM samples").fetchone()[0]
            finally:
                con.close()
        except sqlite3.Error:
            return 0

    def kill(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.kill()  # TerminateProcess on Windows: the hard-kill case of NFR-08
            self.proc.wait(timeout=10)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def get_json(url: str) -> Any:
    with urllib.request.urlopen(url, timeout=10) as response:
        return json.loads(response.read())


def wait_http(url: str, timeout: float = 30) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            get_json(url)
            return
        except OSError:
            time.sleep(0.2)
    raise RuntimeError(f"server did not answer: {url}")


def pct(values: list[float], q: float) -> float:
    ordered = sorted(values)
    return ordered[max(0, min(len(ordered) - 1, round(q * len(ordered)) - 1))]


# --------------------------------------------------------------------------------------
# measurements
# --------------------------------------------------------------------------------------


def measure_startup(workdir: Path, interval_ms: int) -> dict[str, Any]:
    inst = Instance(workdir, f"startup-{interval_ms}", ["collect", "--interval-ms", str(interval_ms)])
    inst.start()
    try:
        deadline = time.perf_counter() + interval_ms / 1000 + 30
        while time.perf_counter() < deadline:
            if inst.rows() > 0:
                elapsed = time.perf_counter() - inst.started
                target = interval_ms / 1000 + 1
                return {"interval_ms": interval_ms, "first_sample_s": round(elapsed, 2),
                        "target_s": target, "pass": elapsed <= target}
            time.sleep(0.05)
        return {"interval_ms": interval_ms, "first_sample_s": None, "pass": False}
    finally:
        inst.kill()


def measure_overhead(inst: Instance, warmup: float, window: float) -> dict[str, Any]:
    time.sleep(warmup)
    cpu0, t0, rows0 = inst.cpu_seconds(), time.perf_counter(), inst.rows()
    time.sleep(window)
    cpu1, t1, rows1 = inst.cpu_seconds(), time.perf_counter(), inst.rows()
    share = (cpu1 - cpu0) / (t1 - t0) * 100
    return {"window_s": round(t1 - t0, 1), "samples": rows1 - rows0,
            "cpu_pct_of_one_core": round(share, 3)}


def measure_freshness(workdir: Path, window: float) -> dict[str, Any]:
    """Poll like the dashboard (every 5 s) and record how old each newly seen sample is."""
    port = free_port()
    inst = Instance(workdir, "freshness", ["run", "--interval-ms", "5000", "--port", str(port)])
    inst.start()
    base = f"http://127.0.0.1:{port}/api/v1"
    try:
        wait_http(f"{base}/system")
        time.sleep(7)
        cpu0, t0 = inst.cpu_seconds(), time.perf_counter()
        ages: list[float] = []
        latencies: list[float] = []
        seen: set[int] = set()
        end = time.time() + window
        while time.time() < end:
            started = time.perf_counter()
            try:
                latest = get_json(f"{base}/samples/latest")
                get_json(f"{base}/health")
                latencies.append((time.perf_counter() - started) * 1000)
                if latest["ts_ms"] not in seen:
                    seen.add(latest["ts_ms"])
                    ages.append(time.time() * 1000 - latest["ts_ms"])
            except OSError:
                pass
            time.sleep(5.0)
        app_cpu = (inst.cpu_seconds() - cpu0) / (time.perf_counter() - t0) * 100
        return {
            "polls": len(latencies),
            "age_when_first_seen_ms_p95": round(pct(ages, 0.95)) if ages else None,
            "target_ms": 7500,
            "poll_latency_ms_p95": round(pct(latencies, 0.95), 1) if latencies else None,
            "app_cpu_pct_of_one_core": round(app_cpu, 3),
            "pass": bool(ages) and pct(ages, 0.95) <= 7500,
        }
    finally:
        inst.kill()


def measure_kill(inst: Instance) -> dict[str, Any]:
    """Hard-kill a running collector, reopen, restart after > 3 x interval (AC-06, AC-07)."""
    before = inst.rows()
    inst.kill()
    con = connect(inst.db)
    issues = quick_check(con)
    after = con.execute("SELECT COUNT(*) FROM samples").fetchone()[0]
    con.close()
    time.sleep(4.0)  # > gap_factor (3) x 1 s interval
    restart = Instance(inst.dir.parent, inst.dir.name, ["collect", "--interval-ms", "1000",
                                                        "--count", "3"])
    restart.start()
    assert restart.proc is not None
    restart.proc.wait(timeout=60)
    con = connect(inst.db)
    reasons = [r[0] for r in con.execute("SELECT exit_reason FROM collector_runs ORDER BY id")]
    gap_rows = con.execute(
        "SELECT COUNT(*) FROM samples WHERE is_gap = 1 AND ts_ms > (SELECT MAX(started_at_ms) "
        "FROM collector_runs WHERE exit_reason = 'shutdown_unknown')").fetchone()[0]
    con.close()
    return {
        "rows_seen_before_kill": before,
        "rows_after_reopen": after,
        "no_committed_rows_lost": after >= before,
        "quick_check": "ok" if not issues else issues,
        "run_exit_reasons": reasons,
        "restart_gap_rows": gap_rows,
        "pass": not issues and after >= before and "shutdown_unknown" in reasons and gap_rows >= 1,
    }


def synthetic_rows(con: sqlite3.Connection, count: int, end_ms: int, interval_ms: int) -> None:
    from resmon.collector.metrics import Reading

    cores = psutil.cpu_count() or 8
    for i in range(count):
        ts = end_ms - (count - i) * interval_ms
        repository.insert_sample(con, Reading(
            ts_ms=ts, interval_ms=interval_ms, cpu_percent=20 + (i % 50),
            mem_total_bytes=16 * 1024**3, mem_used_bytes=9 * 1024**3 + i,
            mem_available_bytes=7 * 1024**3 - i, swap_used_bytes=1024**3,
            disk_read_bps=123456.7 + i, disk_write_bps=654321.1 + i,
            disk_space_used_bytes=200 * 1024**3, disk_space_total_bytes=500 * 1024**3,
            net_sent_bps=4567.8 + i, net_recv_bps=98765.4 + i, is_gap=False,
            availability={"cpu": "ok", "memory": "ok", "disk_io": "ok", "disk_space": "ok",
                          "network": "ok", "kernel": "ok"},
            errors=[], cpu_per_core=tuple(float((i * 7 + c * 13) % 100) for c in range(cores)),
            ctx_switches_ps=15000.0 + i, interrupts_ps=8000.0 + i, syscalls_ps=40000.0 + i,
            process_count=380,
        ))
        if i % 5000 == 0:
            con.commit()
    con.commit()


def measure_db_size(workdir: Path) -> dict[str, Any]:
    path = workdir / "size" / "resmon.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    con = connect(path)
    rows = 20_000
    synthetic_rows(con, rows, int(time.time() * 1000), 1000)
    con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    con.close()
    per_row = path.stat().st_size / rows
    week_5s = per_row * 7 * DAY / 5000 / MIB
    week_1s = per_row * 7 * DAY / 1000 / MIB
    return {"bytes_per_row": round(per_row, 1), "cores_per_row": psutil.cpu_count(),
            "projected_7d_at_5s_mib": round(week_5s, 1), "target_5s_mib": 40,
            "projected_7d_at_1s_mib": round(week_1s, 1), "target_1s_mib": 150,
            "pass": week_5s < 40 and week_1s < 150}


def measure_api(workdir: Path, requests: int) -> dict[str, Any]:
    inst_dir = workdir / "api"
    inst_dir.mkdir(parents=True, exist_ok=True)
    con = connect(inst_dir / "resmon.db")
    now = int(time.time() * 1000)
    synthetic_rows(con, 3600, now, 1000)  # one hour at the 1 s demo interval (worst case)
    con.close()
    port = free_port()
    inst = Instance(workdir, "api", ["serve", "--interval-ms", "1000", "--port", str(port)])
    inst.start()
    base = f"http://127.0.0.1:{port}/api/v1"
    try:
        wait_http(f"{base}/system")
        results: dict[str, Any] = {}
        endpoints = {
            "samples_1h": lambda: f"{base}/samples?from={int(time.time()*1000) - 3_600_000}",
            "samples_latest": lambda: f"{base}/samples/latest",
            "events_24h": lambda: f"{base}/events",
            "summary_1h": lambda: f"{base}/summary?window=1h",
            "cores_1h": lambda: f"{base}/cores?from={int(time.time()*1000) - 3_600_000}&columns=240",
        }
        for name, url in endpoints.items():
            for _ in range(5):
                get_json(url())  # warm-up
            timings = []
            for _ in range(requests):
                started = time.perf_counter()
                get_json(url())
                timings.append((time.perf_counter() - started) * 1000)
            results[name] = {"p50_ms": round(statistics.median(timings), 1),
                             "p95_ms": round(pct(timings, 0.95), 1)}
        points = get_json(endpoints["samples_1h"]())["point_count"]
        results["samples_1h"]["points"] = points
        results["target_p95_ms"] = 150
        results["pass"] = results["samples_1h"]["p95_ms"] <= 150
        return results
    finally:
        inst.kill()


def _integrated(db: Path, column: str, start_ms: int, end_ms: int) -> float:
    con = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)
    try:
        rows = con.execute(
            f"SELECT {column}, interval_ms FROM samples WHERE ts_ms BETWEEN ? AND ? "
            f"AND {column} IS NOT NULL", (start_ms, end_ms)).fetchall()
    finally:
        con.close()
    return sum(v * ivl / 1000 for v, ivl in rows)


def _baseline_rate(db: Path, column: str, start_ms: int, end_ms: int) -> float:
    con = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)
    try:
        values = [r[0] for r in con.execute(
            f"SELECT {column} FROM samples WHERE ts_ms BETWEEN ? AND ? AND {column} IS NOT NULL",
            (start_ms, end_ms))]
    finally:
        con.close()
    return statistics.median(values) if values else 0.0


def measure_reference(seconds: int = 30) -> dict[str, Any]:
    """T-ACC-03 / AC-02: psutil vs. Windows' own performance counters (typeperf) over the same seconds.

    Task Manager (Windows 10/11) shows "% Processor Utility", which is scaled by the current clock
    frequency and can differ from "% Processor Time" (what psutil's system times correspond to), so
    both are recorded.
    """
    if sys.platform != "win32":
        return {"skipped": "typeperf is Windows-only"}
    counters = [r"\Processor(_Total)\% Processor Time",
                r"\Processor Information(_Total)\% Processor Utility",
                r"\Memory\Available Bytes"]
    proc = subprocess.Popen(["typeperf", *counters, "-si", "1", "-sc", str(seconds)],
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    psutil.cpu_percent(None)
    ours_cpu: list[float] = []
    ours_avail: list[float] = []
    for _ in range(seconds):
        time.sleep(1)
        ours_cpu.append(psutil.cpu_percent(None))
        ours_avail.append(psutil.virtual_memory().available)
    out, _ = proc.communicate(timeout=60)
    rows = [line.split('","') for line in out.splitlines() if line.startswith('"') and "/" in line[:4]]
    def column(i: int) -> list[float]:
        values = []
        for r in rows:
            try:
                values.append(float(r[i].strip('"')))
            except (ValueError, IndexError):
                pass
        return values
    time_pct, util_pct, avail = column(1), column(2), column(3)
    ref_avail = statistics.fmean(avail) if avail else None
    return {
        "seconds": seconds,
        "psutil_cpu_avg": round(statistics.fmean(ours_cpu), 1),
        "typeperf_processor_time_avg": round(statistics.fmean(time_pct), 1) if time_pct else None,
        "typeperf_processor_utility_avg": round(statistics.fmean(util_pct), 1) if util_pct else None,
        "cpu_diff_points_vs_processor_time": round(statistics.fmean(ours_cpu) - statistics.fmean(time_pct), 1)
        if time_pct else None,
        "psutil_mem_available_gib": round(statistics.fmean(ours_avail) / 1024**3, 2),
        "typeperf_mem_available_gib": round(ref_avail / 1024**3, 2) if ref_avail else None,
        "pass": bool(time_pct) and abs(statistics.fmean(ours_cpu) - statistics.fmean(time_pct)) <= 5,
    }


def measure_loopback(mib: int = 100) -> dict[str, Any]:
    """L-04: does loopback TCP traffic reach the interface counters psutil reads?"""
    before = psutil.net_io_counters()
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)

    def sink() -> None:
        conn, _ = server.accept()
        with conn:
            while conn.recv(1 << 20):
                pass

    reader = threading.Thread(target=sink, daemon=True)
    reader.start()
    block = os.urandom(MIB)
    with socket.create_connection(server.getsockname()) as client:
        for _ in range(mib):
            client.sendall(block)
    reader.join(timeout=10)
    server.close()
    time.sleep(1.5)
    after = psutil.net_io_counters()
    counted = (after.bytes_sent - before.bytes_sent) / MIB
    return {"sent_mib": mib, "counted_sent_mib": round(counted, 2),
            "loopback_counted": counted > mib * 0.5}


def measure_accuracy(workdir: Path, disk_mib: int, net_mib: int) -> dict[str, Any]:
    inst = Instance(workdir, "accuracy", ["collect", "--interval-ms", "1000"])
    inst.start()
    try:
        time.sleep(12)  # baseline
        results: dict[str, Any] = {}

        # ---- disk: write a known number of bytes with fsync
        base_from = int(time.time() * 1000) - 9000
        base_to = int(time.time() * 1000)
        start = int(time.time() * 1000)
        chunk = os.urandom(4 * MIB)
        fd, path = tempfile.mkstemp(prefix="resmon-acc-", dir=workdir)
        with os.fdopen(fd, "wb", buffering=0) as handle:
            for _ in range(disk_mib // 4):
                handle.write(chunk)
            os.fsync(handle.fileno())
        written = disk_mib * MIB
        time.sleep(4)
        end = int(time.time() * 1000)
        os.remove(path)
        baseline = _baseline_rate(inst.db, "disk_write_bps", base_from, base_to)
        measured = _integrated(inst.db, "disk_write_bps", start - 500, end) \
            - baseline * (end - start + 500) / 1000
        results["disk_write"] = {"written_mib": disk_mib, "measured_mib": round(measured / MIB, 1),
                                 "baseline_mib_s": round(baseline / MIB, 2),
                                 "error_pct": round((measured - written) / written * 100, 1)}

        # ---- network: UDP of a known size to TEST-NET-1 (loopback is invisible on Windows)
        time.sleep(3)
        base_from, base_to = int(time.time() * 1000) - 3000, int(time.time() * 1000)
        block = os.urandom(1400)
        datagrams = net_mib * MIB // len(block)
        rate = 10 * MIB
        start = int(time.time() * 1000)
        t0 = time.time()
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            for i in range(datagrams):
                sock.sendto(block, ("192.0.2.1", 9))
                if i % 256 == 0:
                    ahead = (i + 1) * len(block) / rate - (time.time() - t0)
                    if ahead > 0:
                        time.sleep(ahead)
        payload = datagrams * len(block)
        on_wire = datagrams * (len(block) + 42)  # + UDP 8 + IPv4 20 + Ethernet 14 header bytes
        time.sleep(4)
        end = int(time.time() * 1000)
        baseline = _baseline_rate(inst.db, "net_sent_bps", base_from, base_to)
        measured = _integrated(inst.db, "net_sent_bps", start - 500, end) \
            - baseline * (end - start + 500) / 1000
        results["net_sent"] = {"transferred_mib": round(payload / MIB, 1),
                               "expected_on_wire_mib": round(on_wire / MIB, 1),
                               "measured_mib": round(measured / MIB, 1),
                               "error_pct": round((measured - on_wire) / on_wire * 100, 1)}
        results["net_recv"] = {"note": "not verifiable offline: needs a second host to send data"}
        results["target_error_pct"] = 10
        results["pass"] = all(abs(v["error_pct"]) <= 10 for v in results.values()
                              if isinstance(v, dict) and "error_pct" in v)
        return results
    finally:
        inst.kill()


# --------------------------------------------------------------------------------------
# report
# --------------------------------------------------------------------------------------


def verdict(ok: bool | None) -> str:
    return "PASS" if ok else "FAIL" if ok is not None else "-"


def report(r: dict[str, Any]) -> str:
    o5, o1, op = r["overhead_5s"], r["overhead_1s"], r["overhead_5s_processes"]
    f, k, a, d, acc = r["freshness"], r["kill"], r["api"], r["db_size"], r["accuracy"]
    s5, s1 = r["startup_5s"], r["startup_1s"]
    lines = [
        "# Measurements (Phase 7 evidence)",
        "",
        f"Recorded {r['date']} by `python scripts/measure.py` on **{r['machine']}**.",
        "Every number below is measured on this machine, not estimated. Re-run the script to refresh.",
        "",
        "| Case | What | Target | Measured | Result |",
        "|---|---|---|---|---|",
        (f"| T-PERF-01 / NFR-01 | Collector process CPU, 5 s interval ({o5['window_s']} s window) "
        f"| ≤ 1.0 % of one core | {o5['cpu_pct_of_one_core']} % | {verdict(o5['cpu_pct_of_one_core'] <= 1.0)} |"),
        (f"| T-PERF-01 | Collector process CPU, 1 s interval | (reported) | "
        f"{o1['cpu_pct_of_one_core']} % | - |"),
        (f"| OE-01 | Collector + process monitor (`--processes`), 5 s | (reported) | "
        f"{op['cpu_pct_of_one_core']} % | - |"),
        (f"| T-START-01 / NFR-05 | First sample after start, 5 s interval | ≤ {s5['target_s']} s | "
        f"{s5['first_sample_s']} s | {verdict(s5['pass'])} |"),
        (f"| T-START-01 | First sample after start, 1 s interval | ≤ {s1['target_s']} s | "
        f"{s1['first_sample_s']} s | {verdict(s1['pass'])} |"),
        (f"| T-E2E-02 / NFR-03 | Sample age when a 5 s poller first sees it (p95, {f['polls']} polls) "
        f"| ≤ 7.5 s | {f['age_when_first_seen_ms_p95']} ms | {verdict(f['pass'])} |"),
        (f"| T-E2E-04 | Whole app (collector + API) CPU while polled | ≤ 2 % of one core | "
        f"{f['app_cpu_pct_of_one_core']} % | {verdict(f['app_cpu_pct_of_one_core'] <= 2)} |"),
        (f"| T-PERF-02 / NFR-04 | `/samples` 1 h window at 1 s (3600 rows → {a['samples_1h']['points']} points), p95 "
        f"| ≤ 150 ms | {a['samples_1h']['p95_ms']} ms (p50 {a['samples_1h']['p50_ms']}) | {verdict(a['pass'])} |"),
        f"| T-PERF-02 | `/samples/latest` p95 | - | {a['samples_latest']['p95_ms']} ms | - |",
        (f"| T-PERF-02 | `/summary` 1 h p95 / `/cores` 1 h p95 | - | {a['summary_1h']['p95_ms']} ms / "
        f"{a['cores_1h']['p95_ms']} ms | - |"),
        (f"| T-DB-04 / NFR-06 | Size per row ({d['cores_per_row']} cores) → 7 days at 5 s | < 40 MiB | "
        f"{d['bytes_per_row']} B → {d['projected_7d_at_5s_mib']} MiB | {verdict(d['projected_7d_at_5s_mib'] < 40)} |"),
        (f"| T-DB-04 | 7 days at 1 s | < 150 MiB | {d['projected_7d_at_1s_mib']} MiB | "
        f"{verdict(d['projected_7d_at_1s_mib'] < 150)} |"),
        (f"| T-DB-03 / NFR-08 / AC-06 | Hard kill during collection, reopen | integrity ok, no committed row lost | "
        f"quick_check {k['quick_check']}, rows {k['rows_seen_before_kill']} → {k['rows_after_reopen']}, "
        f"runs {k['run_exit_reasons']} | {verdict(k['quick_check'] == 'ok' and k['no_committed_rows_lost'])} |"),
        (f"| T-COL-03 / AC-07 | Restart after > 3 × interval downtime | gap row, NULL rates | "
        f"{k['restart_gap_rows']} gap row(s) | {verdict(k['restart_gap_rows'] >= 1)} |"),
    ]
    d_acc, n_acc = acc["disk_write"], acc["net_sent"]
    lines += [
        (f"| T-ACC-01 / NFR-02 | Disk write: {d_acc['written_mib']} MiB written + fsync vs. "
         f"integrated `disk_write_bps` | ±10 % | {d_acc['measured_mib']} MiB "
         f"({d_acc['error_pct']:+} %) | {verdict(abs(d_acc['error_pct']) <= 10)} |"),
        (f"| T-ACC-01 / NFR-02 | Network sent: {n_acc['transferred_mib']} MiB UDP payload to "
         f"TEST-NET-1 ({n_acc['expected_on_wire_mib']} MiB on the wire) vs. integrated "
         f"`net_sent_bps` | ±10 % | {n_acc['measured_mib']} MiB ({n_acc['error_pct']:+} %) | "
         f"{verdict(abs(n_acc['error_pct']) <= 10)} |"),
        ("| T-ACC-01 | Network received | ±10 % | not verifiable offline (needs a second host) "
         "| - |"),
        (f"| T-ACC-03 / AC-02 | CPU avg over {r['reference']['seconds']} s: psutil vs. typeperf "
         f"`% Processor Time` (Task Manager's `% Processor Utility` shown for reference) | ±5 points | "
         f"{r['reference']['psutil_cpu_avg']} % vs. {r['reference']['typeperf_processor_time_avg']} % "
         f"(utility {r['reference']['typeperf_processor_utility_avg']} %) | "
         f"{verdict(r['reference']['pass'])} |"),
        (f"| T-ACC-03 / AC-02 | Available memory: psutil vs. typeperf `Available Bytes` | close | "
         f"{r['reference']['psutil_mem_available_gib']} GiB vs. "
         f"{r['reference']['typeperf_mem_available_gib']} GiB | - |"),
        (f"| L-04 check | {r['loopback']['sent_mib']} MiB over loopback TCP | counted? | "
         f"{r['loopback']['counted_sent_mib']} MiB counted "
         f"({'loopback IS included in totals' if r['loopback']['loopback_counted'] else 'loopback is invisible to the interface counters'}) "
         "| (limitation) |"),
    ]
    lines += ["", "Raw results:", "", "```json", json.dumps(r, indent=1), "```", ""]
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--quick", action="store_true", help="short windows (smoke run only)")
    parser.add_argument("--out", default=str(ROOT / "docs" / "evidence" / "measurements.md"))
    args = parser.parse_args()
    q = args.quick
    # The Windows console code page may not have "≤"/"→": never let printing fail the run.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    workdir = Path(tempfile.mkdtemp(prefix="resmon-measure-"))
    print(f"working in {workdir}")
    results: dict[str, Any] = {
        "date": time.strftime("%Y-%m-%d %H:%M"),
        "machine": f"{platform.node()} · {platform.platform()} · {psutil.cpu_count()} logical CPUs"
                   f" · {psutil.virtual_memory().total / 1024**3:.1f} GiB · Python {platform.python_version()}",
    }

    print("1/5 startup")
    results["startup_5s"] = measure_startup(workdir, 5000)
    results["startup_1s"] = measure_startup(workdir, 1000)

    print("2/5 overhead + freshness (concurrent)")
    o5 = Instance(workdir, "overhead-5s", ["collect", "--interval-ms", "5000"]).start()
    o1 = Instance(workdir, "overhead-1s", ["collect", "--interval-ms", "1000"]).start()
    op = Instance(workdir, "overhead-proc", ["collect", "--interval-ms", "5000",
                                             "--processes"]).start()
    out: dict[str, Any] = {}
    window = 30 if q else 120
    threads = [
        threading.Thread(target=lambda: out.__setitem__("overhead_5s",
                         measure_overhead(o5, 10, window))),
        threading.Thread(target=lambda: out.__setitem__("overhead_1s",
                         measure_overhead(o1, 10, window / 2))),
        threading.Thread(target=lambda: out.__setitem__("overhead_5s_processes",
                         measure_overhead(op, 10, window))),
        threading.Thread(target=lambda: out.__setitem__("freshness",
                         measure_freshness(workdir, 30 if q else 90))),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    results.update(out)
    print("3/5 hard kill + restart")
    results["kill"] = measure_kill(o1)
    o5.kill()
    op.kill()

    print("4/5 API latency + database size")
    results["api"] = measure_api(workdir, 30 if q else 200)
    results["db_size"] = measure_db_size(workdir)

    print("5/5 accuracy (keep the machine idle)")
    results["reference"] = measure_reference(10 if q else 30)
    results["loopback"] = measure_loopback()
    results["accuracy"] = measure_accuracy(workdir, 128 if q else 512, 50 if q else 200)

    text = report(results)
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(text, encoding="utf-8")
    print(text.split("Raw results:")[0])
    print(f"written to {out_path}")


if __name__ == "__main__":
    main()
