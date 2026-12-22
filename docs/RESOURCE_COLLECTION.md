# Resource Collection

| Field | Value |
|---|---|
| Document status | Draft for review |
| Version | 0.1.0 |
| Depends on | `PROJECT_SPECIFICATION.md` §7 (units), P-01/P-11/P-27/P-31, L-01…L-12 |
| Implements | FR-01 … FR-05, FR-20, NFR-01, NFR-02, NFR-07 |
| Last updated | 2026-10-25 |

This document defines **exactly how each number is produced**: the psutil call, the arithmetic, the unit,
the failure behavior, and the caveat that must be reported honestly. If the implementation disagrees with
this document, one of them is wrong and must be changed.

---

## 1. Measurement model: two kinds of numbers

All four resource dimensions come from two fundamentally different kinds of OS data, and conflating them is
the most common way a monitoring tool lies:

| Kind | Example | How it becomes a metric |
|---|---|---|
| **Instantaneous / state** | memory in use (`psutil.virtual_memory()`), disk occupancy (`disk_usage`) | Read the state, convert to bytes, store as is |
| **Cumulative counter** | bytes read since boot (`disk_io_counters`), bytes sent since boot (`net_io_counters`) | Read the counter twice, divide the difference by the elapsed time to get a **rate** |
| **Kernel-derived ratio** | CPU utilization (`cpu_percent`) | The OS already does the delta internally: busy time vs. total time across all CPUs |

Consequences that shape the whole design:

1. **A rate metric cannot exist on the first sample.** There is no previous counter, so rates are `NULL`,
   not `0` (§7 of the specification: `0` means measured zero).
2. **The interval is part of the measurement.** Every rate depends on the actual elapsed time between two
   reads, which is why the *actual* `interval_ms` is stored with each row (FR-06) and why rates use the
   **monotonic** clock (RC-08).
3. **A counter can go backwards** (device reset, adapter reconnect). That must be detected, not divided by
   (RC-09).

---

## 2. Metric specification

Column names below are final and are used by `DATABASE_DESIGN.md`, `API_SPECIFICATION.md`, and
`DASHBOARD_SPECIFICATION.md`.

### 2.1 CPU utilization — `cpu_percent`

| Property | Value |
|---|---|
| Requirement | FR-01 |
| psutil call | `psutil.cpu_percent(interval=None, percpu=False)` |
| Storage column | `samples.cpu_percent REAL` (0–100, percent of **total logical capacity**) |
| Display unit | `%`, one decimal place |
| Meaning | Share of aggregate CPU time that was not idle across all logical CPUs since the previous call, including kernel time (system, interrupt, DPC on Windows) |
| Semantic detail | 100 % means all 12 logical CPUs busy. A single-threaded process on a 12-core machine maxes out near **8.3 %**, not 100 % — the report must say this and the docs must not call a 12-core box "100 % busy" for one busy core |

**Priming (mandatory, L-01).** `cpu_percent(interval=None)` computes the delta against the *previous* call
for the same internal state; the first call has nothing to compare with and returns `0.0` (verified on the
reference machine). Therefore:

```
rc.prime_cpu()          # calls cpu_percent(interval=None) once, discards the value
# later, at the first real tick:
cpu = psutil.cpu_percent(interval=None)   # valid: interval ≈ P-01
```

RC-07 in §7 formalizes this. If priming is skipped, the first stored sample shows a fabricated 0 % and the
acceptance test T-COL-01 must fail.

**Why not `interval=1.0`?** That variant *blocks* for the interval, which would double the loop period
(wait 1 s + measure 1 s). Non-blocking sampling with our own cadence is required to keep the interval at
P-01 and to keep the collector independent of psutil's internal sleeping.

**Why not `cpu_times_percent`?** It is useful context (Windows exposes `interrupt`/`dpc` breakdown, verified)
but adds columns with no chart and no requirement. It is documented as an optional enhancement, not stored
in v1.

### 2.2 Memory usage — `mem_*`

| Property | Value |
|---|---|
| Requirement | FR-02 |
| psutil call | `psutil.virtual_memory()`, `psutil.swap_memory()` |
| Storage columns | `mem_total_bytes`, `mem_used_bytes`, `mem_available_bytes`, `swap_used_bytes` — all `INTEGER` bytes |
| Display | `GiB` (binary), one decimal place |
| Derived percent | `mem_percent = (mem_total_bytes − mem_available_bytes) / mem_total_bytes × 100` |

**Memory percent formula (normative, used identically by the detector and the API):**

```
mem_percent = (total - available) / total * 100
```

This is psutil's own `percent` definition and the one that corresponds to how Windows and Linux account for
reclaimable cache: `available` is the estimate of memory obtainable without swapping, so `total − available`
is the memory genuinely consumed. `free` is **not** stored: on modern systems `free` is dominated by page
cache and dropping to near zero is normal, healthy behavior — storing it invites a misleading "RAM almost
full" chart (see §6).

`used` is stored alongside because it is what users compare against Task Manager / `free -m`, and because
the report should show that `used ≠ total − available` (they differ by cache and kernel accounting).

**Percent is never stored** (specification §7). The API computes `mem_percent` from the stored bytes so a
single formula lives in one place; the UI only formats it.

If `mem_available_bytes` is `NULL` on a platform, `mem_percent` is `NULL` (never `0`).

### 2.3 Disk I/O throughput — `disk_read_bps`, `disk_write_bps`

| Property | Value |
|---|---|
| Requirement | FR-03 |
| psutil call | `psutil.disk_io_counters(perdisk=False)` |
| Storage columns | `disk_read_bps REAL`, `disk_write_bps REAL` — **bytes per second** |
| Display | `MiB/s`, one decimal place |
| Meaning | Aggregate block-device traffic across all physical disks, read and written, averaged over the interval |
| Platform note | Windows reports physical drives (`PhysicalDrive0`), not mount points (verified, L-03). This is throughput of the block layer, which is the right level for an OS project |

**Formula (normative):**

```
dt_s   = (monotonic_now_ns - monotonic_prev_ns) / 1e9
read   = (read_bytes_now  - read_bytes_prev)  / dt_s
write  = (write_bytes_now - write_bytes_prev) / dt_s
```

Guards applied in order (all specified in RC-04…RC-10):

1. `dt_s <= 0` → treat as a gap; rates `NULL`.
2. `dt_s > gap_factor × interval_s` (P-11, default 3×) → `is_gap = 1`; rates `NULL`.
3. `delta < 0` (counter reset) → that rate is `0.0`; log `counter_reset`.
4. Result `< 0` or non-finite → `NULL`.
5. Result `> RATE_CEILING_BPS` (C-01, 10 GiB/s) → clip to the ceiling and log `rate_clamped` (E-12).

**What this metric does and does not measure.** It measures traffic that reached the block device. Reads
served from the page cache generate no device traffic, so a program reading the same 500 MiB file twice will
show a burst and then near-zero — correct behavior, and a good report point about caching. It also includes
traffic from other users and from the kernel itself.

**Excluded:** per-disk breakdown and IOPS. Both are additive later; neither is required.

**macOS:** `disk_io_counters()` is not implemented (L-06). The collector catches `NotImplementedError`,
stores `NULL`, and records `disk_io = "unavailable"` with reason `platform_unsupported` (RC-11).

### 2.4 Disk space — `disk_space_used_bytes`, `disk_space_total_bytes`

| Property | Value |
|---|---|
| Requirement | FR-04 |
| psutil call | `psutil.disk_usage(path)` |
| Path | P-31: the volume containing the database by default, configurable via `collector.disk_space_path` |
| Storage columns | `disk_space_used_bytes`, `disk_space_total_bytes` — `INTEGER` bytes |
| Display | `13.2 / 476.9 GiB used` + a thin occupancy bar, **not** a time-series chart |
| Semantics | Filesystem occupancy. Changes slowly, so it is context for "why did writes fail", not a live graph |

`free` is not stored: `used + free ≈ total` but the relationship is not exact (reserved blocks), so storing
two numbers and deriving is more honest than storing three.

If the configured path does not exist (external drive unplugged), the columns are `NULL` and a
`path_unavailable` warning is logged once per run; the collector does not crash.

### 2.5 Network throughput — `net_sent_bps`, `net_recv_bps`

| Property | Value |
|---|---|
| Requirement | FR-05 |
| psutil call | `psutil.net_io_counters(pernic=False)` |
| Storage columns | `net_sent_bps REAL`, `net_recv_bps REAL` — **bytes per second** |
| Display | `MiB/s` (binary), one decimal place |
| Meaning | Aggregate bytes sent/received across all interfaces the OS reports, averaged over the interval |
| Formula | Identical to disk rates: delta of cumulative counters ÷ monotonic `dt_s`, same five guards |

**Interface scope caveat (L-04, re-measured in v1.0).** The Windows aggregate covers every adapter the OS
reports — Wi-Fi/Ethernet, `Bluetooth Network Connection`, VPN adapters, and WSL/Hyper-V virtual adapters. The
original claim that loopback is included was **wrong for Windows 11**: `Loopback Pseudo-Interface 1` is
listed, but 100 MiB of loopback TCP added 0.01 MiB to the counters (`docs/evidence/measurements.md`, L-04
row) — Windows short-circuits loopback below the interface statistics. On Linux, `lo` *is* counted.
Consequences to state in the report and README:

- On Windows, localhost traffic (including the dashboard's own polling) never appears in the numbers; on
  Linux it can, at well under 0.1 MiB/s for one dashboard tab. The dashboard says "all interfaces as reported
  by the OS".
- A loopback transfer therefore cannot demonstrate or verify the network chart on Windows. The load generator
  and `scripts/measure.py` send UDP to TEST-NET-1 (`192.0.2.1`, RFC 5737), which leaves through the real
  adapter and is dropped by the router; measured accuracy of `net_sent_bps`: +0.3 % against the on-wire size.
- A VPN makes traffic potentially visible twice (once on the physical adapter, once on the tunnel).
- Filtering to a chosen interface is optional (OE-04), not required, and would still not capture all
  traffic types.

No **bandwidth utilization percentage** is computed, because link speed per interface is not reliably
available cross-platform. The dashboard shows throughput only. This avoids a fabricated "80 % of 1 Gbit"
figure.

### 2.6 Run and host metadata — `collector_runs`

| Property | Value |
|---|---|
| Requirement | FR-07 |
| psutil calls | `psutil.cpu_count(logical=True/False)`, `psutil.boot_time()` |
| Fields | `started_at_ms`, `ended_at_ms`, `host`, `platform`, `python_version`, `psutil_version`, `app_version`, `sample_interval_ms`, `exit_reason` |
| Purpose | Explains gaps ("the app was not running from 14:03 to 14:11") and makes any exported data self-describing |

`boot_time()` distinguishes "collector was down" from "the machine rebooted".

### 2.7 Live breakdowns — per volume and per adapter (v2 Phase 5, not stored)

| Property | Volumes | Adapters |
|---|---|---|
| Requirement | OE-04 / ROADMAP_V2 §7 | OE-04 / ROADMAP_V2 §7 |
| psutil calls | `disk_partitions(all=False)`, then `disk_usage(mountpoint)` per mount | `net_io_counters(pernic=True)` |
| Formula | `used_percent = used / total × 100`, one decimal; `available_bytes = free` | `(bytes_now − bytes_prev) / dt`, per adapter name |
| Cadence | Every C-03 stride (30 × interval), own thread | Every collector interval, own thread |
| Guards | Optical (`cdrom` in `opts`) skipped unread; a failing or zero-size mount is skipped and counted; a failing partition list → `state` error/access_denied | First reading or a new adapter → `null`; `dt <= 0` or `dt > gap_factor × interval` → `null` (gap); negative delta → `0.0` (counter reset); a failing call → `state` error/access_denied |
| Stored | No | No |

Caveats: `free` on Linux excludes root-reserved blocks, so `used + available` can be less than `total`.
Adapter rates include virtual adapters (VPN, WSL/Hyper-V, Bluetooth), so a VPN tunnel and the physical adapter can
both count the same bytes. Windows does not count loopback traffic (L-04), so `Loopback Pseudo-Interface 1` reads
`0 B/s`. On Windows the per-adapter call costs about 4.7 ms, which dominates this feature's CPU time.

---

### 2.8 Container-aware CPU and memory (v2 Phase 9, Linux cgroups)

`collector.container_mode = "auto"` (default; `RESMON_CONTAINER_MODE`) wraps the psutil source in
`resmon/collector/container.py` on Linux when a cgroup limit applies. `"off"` keeps the host view everywhere.

| Property | CPU | Memory |
|---|---|---|
| cgroup v2 files | `cpu.max` (`quota period` or `max`), `cpu.stat` `usage_usec` | `memory.max`, `memory.current`, `memory.stat` `inactive_file`, `memory.swap.current` |
| cgroup v1 (best effort) | `cpu.cfs_quota_us` / `cpu.cfs_period_us`, `cpuacct.usage` | `memory.limit_in_bytes`, `memory.usage_in_bytes`, `memory.stat` `total_inactive_file` |
| Directory | v2: the `0::/path` line of `/proc/self/cgroup` under `/sys/fs/cgroup`, else the mount root (cgroup namespace) | same |
| Applies when | quota is numeric and below the host logical CPU count | limit is numeric and below host RAM |
| Formula | `Δusage / (Δmonotonic × quota_cores) × 100`, one decimal, clamped to 0–100 | `used = current − inactive_file` (≥ 0, ≤ limit); `total = limit`; `available = limit − used` |
| Swap | — | v2 `memory.swap.current` when present, else the existing host swap value |

- 100 % CPU means the full container allowance (e.g. 0.5 CPU). Short bursts above the quota are clamped. A counter
  that goes backwards gives `null` for one tick, never `0`.
- Memory "used" excludes inactive file cache, which the kernel reclaims before the limit is reached; this is the
  working set that `docker stats` and Kubernetes show.
- Per-core CPU (heatmap), kernel counters, disk I/O, disk space and network stay the counters visible inside the
  container; cgroup disk or network limits are out of scope.
- A missing file, a permission error or an unexpected format during detection keeps that metric on the host view
  (`reason` says why). The same during a run switches it to the host value for the rest of the run, logs one
  warning, and shows in `/api/v1/health` warnings and `/api/v1/system` `container.fallbacks`.
- Windows, macOS, and Linux without a cgroup limit behave exactly as v1 (the source is not wrapped).
- The sample schema is unchanged: the same columns hold container-aware values. A database that mixes rows from
  host mode and container mode compares different denominators; start a fresh database when switching mode.

Measured: the extra reads cost about 0.46 ms per tick on Windows test files (about 0.009 % of one core at 5 s).
On a real WSL2 kernel (cgroup v2) under a systemd scope with `CPUQuota=50%` / `MemoryMax=512M`, detection reported
0.5 CPU and 512 MiB from the nested `/proc/self/cgroup` path, and one busy thread read 96–100 %; with
`CPUQuota=200%` it read 49–53 % (`docs/evidence/measurements.md`).

## 3. Sampling cadence

| Rule | Value / behavior |
|---|---|
| Interval | P-01, default **5000 ms** (D-026); 1000 ms supported for demonstrations; valid 500–10000 ms; values outside are rejected at startup with a clear error |
| Cadence | Absolute deadlines from `time.monotonic_ns()`, not `sleep(interval)`; drift does not accumulate |
| Ticks missed while behind | Skipped, not burst-replayed. Skipping produces a gap-detection decision on the next successful tick (RC-08) rather than a burst of near-zero-interval samples that would inflate rates |
| Measured interval | `interval_ms = round((monotonic_now − monotonic_prev) / 1e6)`, stored per row, even when it differs from the request |
| Timer resolution | Python 3.11+ uses high-resolution waitable timers on Windows, so the historical ~15.6 ms `time.sleep` quantization does **not** apply to this project's supported interpreters. Measured on the reference machine (Python 3.13.5): a 1 ms sleep overshoots by 0.61 ms median and 1.14 ms max. Tick jitter is therefore sub-millisecond to low-millisecond, dominated by scheduler noise and psutil call cost rather than the timer — which is why cadence still uses absolute deadlines (a small per-tick error would otherwise accumulate) rather than assuming precision |
| Max drift tolerated | If a tick lands more than one full interval late, the loop resets its deadline to now and continues (§4.1 of `SYSTEM_ARCHITECTURE.md`) |
| Collect ordering | CPU → memory → disk I/O → disk space → network, all within one tick, `ts_ms` taken **after** the last read (specification §7.1) |

**Why 5 s by default, and why not faster than 500 ms?** Windows counters are snapshot-based (L-02); at short
intervals the quantization noise grows relative to the signal, and psutil's own documentation warns about short
intervals. A 5 s default also keeps the sample count (and therefore storage, WAL churn, and chart points) modest
— 17 280 rows/day instead of 86 400 — while a dashboard does not need sub-second resolution to answer "is this
machine struggling?". The 500 ms floor protects the counters; 1 s is supported and is what the controlled
demonstrations and benchmarks use. NFR-01 is measured at both the default and 1 s.

**Disk space is read on a slower cadence.** Occupancy changes on human timescales. It is read every 30th
tick (C-03, ≈150 s at the 5 s default, ≈30 s at 1 s) and the last known value is repeated in intervening rows, so
every row is self-contained for charting and export. Rationale: `disk_usage` stats the filesystem, which is more
expensive than reading counters.

---

## 4. The `Reading` object

A single immutable value object is the only channel between psutil and the rest of the system. It carries
values **and** the reason a value is missing, so `NULL` is never ambiguous.

```
@dataclass(frozen=True)
class Reading:
    ts_ms: int
    interval_ms: int
    cpu_percent: float | None
    mem_total_bytes: int | None
    mem_used_bytes: int | None
    mem_available_bytes: int | None
    swap_used_bytes: int | None
    disk_read_bps: float | None
    disk_write_bps: float | None
    disk_space_used_bytes: int | None
    disk_space_total_bytes: int | None
    net_sent_bps: float | None
    net_recv_bps: float | None
    is_gap: bool
    availability: dict[str, str]      # metric → ok | unavailable | unsupported | access_denied | error
    errors: list[str]                 # e.g. ["disk_io:NotImplementedError"]
```

`availability` is what lets the API answer "why is disk I/O `null`?" with
`{"metric": "disk_io", "status": "unavailable", "reason": "platform_unsupported"}` instead of leaving the
user to guess (FR-16). The dict is **not** stored per row (it would bloat the table); the API derives the
current state from the latest row plus the run's platform, and the collector logs transitions.

---

## 5. Overhead accounting (NFR-01)

The monitoring tool must be able to report its own cost, otherwise "the tool is light" is an unverified
claim.

- The collector records `time.process_time_ns()` at the start and end of each sampling cycle and keeps a
  rolling mean.
- Every 60 samples (≈5 min at the default interval) it logs one line:
  `sample_overhead_ms_mean=…, cpu_share_pct_of_one_core=…` where the share is
  `mean_cycle_cpu_time / interval × 100`.
- Phase 2 acceptance requires that number ≤ 1.0 % at P-01 on the reference machine (NFR-01). The measurement
  method and its one weakness — `process_time` includes FastAPI/JSON work when running in combined mode —
  are recorded in `TESTING_PLAN.md` (T-PERF-01 measures in `collect` mode to isolate the collector).

---

## 6. What this design deliberately does not do

| Not done | Reason |
|---|---|
| Report `free` memory as "available" | Misleading (cache accounting); would show permanent "RAM critical" |
| Report CPU "per core busy count" as utilization | Not the same quantity; per-core is OE-03 |
| Compute network utilization % | Link speed is not reliably known cross-platform; would be fabricated |
| Store cumulative counters | Restart/overflow semantics; rates are what the charts and rules need |
| Pool or average away short spikes in storage | Storage must preserve what happened; smoothing belongs to the chart query (`bucket`) |
| Sample per-process data every tick | Cost scales with process count (typically 150–250 processes on a desktop system); OE-01 would use a 1 s cache and is off by default |
| Report temperature/GPU/fans | Not portable; not in scope |
| Treat "disk I/O = 0" as a fault | Page cache makes it normal, not an error |

---

## 7. Collection rules (normative, referenced by ID)

**RC-01 — One tick, one row.** Every completed tick produces exactly one `samples` row, even if some metrics
are `NULL`. A tick is never split or merged.

**RC-02 — `ts_ms` is taken after the last read.** It is wall-clock UTC epoch milliseconds (P-27), truncated
(not rounded) to ms.

**RC-03 — `interval_ms` is the measured monotonic delta**, not the configured interval, except on the very
first tick where it equals the configured interval.

**RC-04 — Rates require a previous snapshot.** With no previous counters, all `*_bps` values are `NULL` and
`is_gap = 0`.

**RC-05 — Rates use monotonic time only.** `time.monotonic_ns()` deltas. `ts_ms` (wall clock) is never used
in rate arithmetic. This is what makes rates survive an NTP correction (L-10).

**RC-06 — Values are clipped to physical bounds.** Percent values to `[0, 100]`; rates to
`[0, RATE_CEILING_BPS]` with `RATE_CEILING_BPS` = C-01 (10 GiB/s). Clipping logs `rate_clamped` at
`DEBUG` and increments `sample_clamps`. A value outside these bounds indicates a broken counter, and storing
it would corrupt averages and z-scores.

**RC-07 — CPU is primed once at startup**, before the first tick, and the priming value is discarded (L-01).
The first tick must then be scheduled at least ~one interval after priming: `cpu_percent(interval=None)`
called microseconds after the priming call measures a near-zero window and returns `0.0` again (measured on
the reference machine), so priming followed by an immediate read is indistinguishable from not priming at all.
In the sampling loop this is automatic (the first deadline is one interval away); in `resmon probe` it means
the first row is printed after one interval, not at t=0.

**RC-08 — Gaps are explicit.** If `dt > P-11` (the gap threshold, i.e. `gap_factor × configured_interval`,
15 s by default at a 5 s interval) or `dt <= 0`:
`is_gap = 1`, all `*_bps` are `NULL`, CPU and memory are still stored (they are state, not deltas), the
detector is told `gap` (closing open episodes with `end_reason = "collector_gap"`), and the collector logs
`collection_gap` with the measured duration. Charts render a break at a gap; they must not draw a line across
it.

**RC-09 — Counter resets are healed, not propagated.** A negative delta yields `0.0` for that rate (a
counter that restarted means "we cannot know the rate this tick"), logs `counter_reset` with the metric name,
and increments `sample_counter_resets`. The *next* tick computes normally from the new baseline. Storing a
negative rate or a huge positive one (from unsigned underflow) is a defect.

**RC-10 — A missing metric never fails the tick (NFR-07).** Each psutil call is wrapped individually. An
exception affects only its own columns. The sample is still written. `availability[metric]` records the
reason and the error is logged once per transition (not once per second, to avoid a 86,400-line log).

**RC-11 — Unsupported is distinguishable from broken.** macOS disk I/O
(`NotImplementedError`) → `unsupported`; permission errors → `access_denied`; other exceptions → `error`.
Only `error` is treated as a degraded health condition in the UI; `unsupported` is shown as a stable,
expected "unavailable on this platform".

**RC-12 — Collection is read-only with respect to the system.** No process signals, no priority changes, no
`psutil.Process.nice()`, no filesystem writes outside `data/` and `logs/`. The tool observes; it does not
tune. This is both an ethics and a safety rule for a tool that may run on someone else's laptop.

**RC-13 — Clocks and psutil are injectable.** `metrics.py` accepts a source object and `rates.py` accepts an
explicit `(now_ns, prev_ns)` pair, so tests never depend on real time or real load (NFR-13).

---

## 8. Worked examples

### 8.1 Disk rate with a counter reset

```
t=0.0 s   read_bytes = 1_048_576_000   (baseline, no row yet)
t=1.0 s   read_bytes = 1_048_576_000   delta 0          → 0.0 B/s
t=2.0 s   read_bytes = 1_050_000_000   delta 1_424_000  → 1_424_000 B/s ≈ 1.36 MiB/s
t=3.0 s   read_bytes = 2_048            delta negative  → 0.0 B/s + counter_reset
t=4.0 s   read_bytes = 4_294_967_296   delta 4.29 GB    → 4.0 GiB/s (under ceiling)
```

### 8.2 Gap after laptop sleep

```
configured interval = 5000 ms, gap_factor = 3  → threshold 15 000 ms
t=10.000 s  sample written normally
   ... laptop sleeps 20 minutes ...
t=1210.000 s  dt ≈ 1_200_000 ms > 15 000 ms
              → is_gap = 1, disk/net rates NULL, CPU/RAM stored, episodes closed with
                end_reason="collector_gap", log collection_gap duration=1200.0 s
```

The chart shows a break; the anomaly timeline shows the episode ending at the last good sample, not a spike
or a 20-minute "anomaly".

### 8.3 CPU on a 12-logical-core machine

```
one process spinning one thread  → ≈ 8.3 % (1/12 of capacity)
six threads spinning             → ≈ 50 %
all 12 threads spinning          → ≈ 100 %
```

The report must state that this normalization is "share of the whole machine", not "share of one core",
which is why the threshold P-12 (85 %) is meaningful for *machine-level* saturation but says nothing about a
single-process hot loop — that is what OE-01's per-process view would add.

---

## 9. Traceability

| Requirement | Section | Primary code | Test |
|---|---|---|---|
| FR-01 | §2.1 | `collector/metrics.py`, `rates.py` | T-COL-01, T-COL-02, T-MET-01 |
| FR-02 | §2.2 | `collector/metrics.py` | T-MET-02 |
| FR-03 | §2.3 | `collector/metrics.py`, `rates.py` | T-RATE-01…T-RATE-05 |
| FR-04 | §2.4 | `collector/metrics.py` | T-MET-03 |
| FR-05 | §2.5 | `collector/metrics.py`, `rates.py` | T-RATE-04, T-RATE-05 |
| FR-06 | §3 | `collector/runner.py`, `storage/repository.py` | T-COL-01 |
| FR-07 | §2.6 | `collector/runner.py`, `storage/repository.py` | T-COL-04 |
| NFR-01 | §5 | `collector/runner.py` | T-PERF-01 |
| NFR-02 | §2.3, §2.5 | `rates.py` | T-ACC-01 |
| NFR-07 | RC-10 | `collector/metrics.py` | T-ROB-01 |
| NFR-13 | RC-13 | all of `collector/` | All unit tests |
