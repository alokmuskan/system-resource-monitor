# Measurements (Phase 7 evidence)

Recorded 2026-11-04 12:33 by `python scripts/measure.py` on **LAPTOP-8VMDREKQ · Windows-11-10.0.26300-SP0 · 12 logical CPUs · 15.7 GiB · Python 3.13.5**.
Every number below is measured on this machine, not estimated. Re-run the script to refresh.

| Case | What | Target | Measured | Result |
|---|---|---|---|---|
| T-PERF-01 / NFR-01 | Collector process CPU, 5 s interval (120.1 s window) | ≤ 1.0 % of one core | 0.182 % | PASS |
| T-PERF-01 | Collector process CPU, 1 s interval | (reported) | 0.572 % | - |
| OE-01 | Collector + process monitor (`--processes`), 5 s | (reported) | 0.716 % | - |
| T-START-01 / NFR-05 | First sample after start, 5 s interval | ≤ 6.0 s | 5.88 s | PASS |
| T-START-01 | First sample after start, 1 s interval | ≤ 2.0 s | 1.66 s | PASS |
| T-E2E-02 / NFR-03 | Sample age when a 5 s poller first sees it (p95, 18 polls) | ≤ 7.5 s | 4831 ms | PASS |
| T-E2E-04 | Whole app (collector + API) CPU while polled | ≤ 2 % of one core | 0.664 % | PASS |
| T-PERF-02 / NFR-04 | `/samples` 1 h window at 1 s (3600 rows → 1188 points), p95 | ≤ 150 ms | 77.1 ms (p50 63.3) | PASS |
| T-PERF-02 | `/samples/latest` p95 | - | 32.7 ms | - |
| T-PERF-02 | `/summary` 1 h p95 / `/cores` 1 h p95 | - | 51.0 ms / 51.2 ms | - |
| T-DB-04 / NFR-06 | Size per row (12 cores) → 7 days at 5 s | < 40 MiB | 218.3 B → 25.2 MiB | PASS |
| T-DB-04 | 7 days at 1 s | < 150 MiB | 125.9 MiB | PASS |
| T-DB-03 / NFR-08 / AC-06 | Hard kill during collection, reopen | integrity ok, no committed row lost | quick_check ok, rows 129 → 129, runs ['shutdown_unknown', 'signal'] | PASS |
| T-COL-03 / AC-07 | Restart after > 3 × interval downtime | gap row, NULL rates | 1 gap row(s) | PASS |
| T-ACC-01 / NFR-02 | Disk write: 512 MiB written + fsync vs. integrated `disk_write_bps` | ±10 % | 512.3 MiB (+0.1 %) | PASS |
| T-ACC-01 / NFR-02 | Network sent: 200.0 MiB UDP payload to TEST-NET-1 (206.0 MiB on the wire) vs. integrated `net_sent_bps` | ±10 % | 206.1 MiB (+0.0 %) | PASS |
| T-ACC-01 | Network received | ±10 % | not verifiable offline (needs a second host) | - |
| T-ACC-03 / AC-02 | CPU avg over 30 s: psutil vs. typeperf `% Processor Time` (Task Manager's `% Processor Utility` shown for reference) | ±5 points | 6.0 % vs. 6.1 % (utility 3.7 %) | PASS |
| T-ACC-03 / AC-02 | Available memory: psutil vs. typeperf `Available Bytes` | close | 2.81 GiB vs. 2.81 GiB | - |
| L-04 check | 100 MiB over loopback TCP | counted? | 0.0 MiB counted (loopback is invisible to the interface counters) | (limitation) |

Raw results:

```json
{
 "date": "2026-11-04 12:33",
 "machine": "LAPTOP-8VMDREKQ \u00b7 Windows-11-10.0.26300-SP0 \u00b7 12 logical CPUs \u00b7 15.7 GiB \u00b7 Python 3.13.5",
 "startup_5s": {
  "interval_ms": 5000,
  "first_sample_s": 5.88,
  "target_s": 6.0,
  "pass": true,
  "runs_s": [
   5.88,
   5.7,
   5.65
  ],
  "note": "re-measured after priming moved before DB setup (worst of 3)"
 },
 "startup_1s": {
  "interval_ms": 1000,
  "first_sample_s": 1.66,
  "target_s": 2.0,
  "pass": true,
  "runs_s": [
   1.66,
   1.59,
   1.59
  ],
  "note": "re-measured after priming moved before DB setup (worst of 3)"
 },
 "overhead_1s": {
  "window_s": 60.1,
  "samples": 60,
  "cpu_pct_of_one_core": 0.572
 },
 "freshness": {
  "polls": 18,
  "age_when_first_seen_ms_p95": 4831,
  "target_ms": 7500,
  "poll_latency_ms_p95": 114.6,
  "app_cpu_pct_of_one_core": 0.664,
  "pass": true
 },
 "overhead_5s_processes": {
  "window_s": 120.1,
  "samples": 24,
  "cpu_pct_of_one_core": 0.716
 },
 "overhead_5s": {
  "window_s": 120.1,
  "samples": 24,
  "cpu_pct_of_one_core": 0.182
 },
 "kill": {
  "rows_seen_before_kill": 129,
  "rows_after_reopen": 129,
  "no_committed_rows_lost": true,
  "quick_check": "ok",
  "run_exit_reasons": [
   "shutdown_unknown",
   "signal"
  ],
  "restart_gap_rows": 1,
  "pass": true
 },
 "api": {
  "samples_1h": {
   "p50_ms": 63.3,
   "p95_ms": 77.1,
   "points": 1188
  },
  "samples_latest": {
   "p50_ms": 23.8,
   "p95_ms": 32.7
  },
  "events_24h": {
   "p50_ms": 24.2,
   "p95_ms": 33.4
  },
  "summary_1h": {
   "p50_ms": 40.4,
   "p95_ms": 51.0
  },
  "cores_1h": {
   "p50_ms": 42.2,
   "p95_ms": 51.2
  },
  "target_p95_ms": 150,
  "pass": true
 },
 "db_size": {
  "bytes_per_row": 218.3,
  "cores_per_row": 12,
  "projected_7d_at_5s_mib": 25.2,
  "target_5s_mib": 40,
  "projected_7d_at_1s_mib": 125.9,
  "target_1s_mib": 150,
  "pass": true
 },
 "reference": {
  "seconds": 30,
  "psutil_cpu_avg": 6.0,
  "typeperf_processor_time_avg": 6.1,
  "typeperf_processor_utility_avg": 3.7,
  "cpu_diff_points_vs_processor_time": -0.1,
  "psutil_mem_available_gib": 2.81,
  "typeperf_mem_available_gib": 2.81,
  "pass": true
 },
 "loopback": {
  "sent_mib": 100,
  "counted_sent_mib": 0.0,
  "loopback_counted": false
 },
 "accuracy": {
  "disk_write": {
   "written_mib": 512,
   "measured_mib": 512.3,
   "baseline_mib_s": 0.2,
   "error_pct": 0.1
  },
  "net_sent": {
   "transferred_mib": 200.0,
   "expected_on_wire_mib": 206.0,
   "measured_mib": 206.1,
   "error_pct": 0.0
  },
  "net_recv": {
   "note": "not verifiable offline: needs a second host to send data"
  },
  "target_error_pct": 10,
  "pass": true
 }
}
```

## v2 Phase 5 live breakdowns overhead (2026-12-22)

Same laptop, real psutil, `BreakdownMonitor` alone (two threads; the main thread only sleeps). 2 local volumes,
7 adapters (Wi-Fi, Tailscale, WSL/Hyper-V, Bluetooth, loopback, two "Local Area Connection*" virtual adapters).

| Interval | Window | Process CPU | Share of one core | Thread-time counters |
|---|---|---|---|---|
| 5 s (default) | 120 s | 47 ms | 0.039 % | 0.091 % (109 ms over 24 adapter reads) |
| 1 s | 120 s | 562 ms | 0.469 % | 0.495 % over 60 s (281 ms over 59 adapter reads) |

Windows reports thread and process CPU time in 15.6 ms steps, so per-read figures are approximate; the window
totals are the result. NFR-01 at 5 s: collector 0.182 % (above) plus breakdowns at most 0.091 % is about 0.27 % of one
core, under 1.0 % (**PASS**). The per-adapter call is the main cost, about 4.7 ms each. The database is unchanged:
nothing is stored.

## v2 Phase 9 container-aware metrics (2026-12-22)

**Real kernel check.** WSL2 Ubuntu (kernel cgroup v2, Python 3.12.3), `resmon/collector/container.py` run directly
against `/sys/fs/cgroup` (no psutil needed for the reader). Temporary scopes from `systemd-run --user --scope`.

| Case | `/proc/self/cgroup` | Detected | Reader values |
|---|---|---|---|
| No limit | `0::/init.scope` | `detected: false`, both sources `host`, reason `no CPU quota or memory limit below the host` | `cpu.max` = `max 100000`, `memory.max` = `max` |
| `CPUQuota=50%`, `MemoryMax=512M` | `0::/user.slice/.../app.slice/run-....scope` (nested, no cgroup namespace) | `cgroup_version 2`, `cpu_quota_cores 0.5`, `memory_limit_bytes 536870912` | `cpu.max` = `50000 100000`; used 8.1 MiB of 512 MiB |

| Quota | Load | `ContainerSource.cpu_percent()` over three 2 s windows | Expected |
|---|---|---|---|
| 0.5 CPU (`CPUQuota=50%`) | one busy thread | 100.0, 98.0, 95.8 | ~100 % of the allowance |
| 2.0 CPU (`CPUQuota=200%`) | one busy thread | 50.7, 53.1, 48.8 | ~50 % |

**Not measured here:** Docker/Kubernetes cgroup namespaces (the reader then uses the mount root, covered by the
fake-tree tests), cgroup v1 on a real kernel, and the Render instance (record `/api/v1/system` → `container` as
owner after the next deploy).

**Overhead.** Per tick the source reads `cpu.stat`, `memory.current`, `memory.stat` and `memory.swap.current`.
Measured on this Windows laptop against fake files: 0.46 ms per tick, i.e. 0.009 % of one core at 5 s and 0.046 % at
1 s, well inside NFR-01. On Linux cgroupfs the reads are served from memory and are not expected to cost more.

