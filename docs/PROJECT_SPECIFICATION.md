# Project Specification — Real-Time System Resource Monitoring and Performance Visualization

| Field | Value |
|---|---|
| Document status | **Draft for review** (documentation phase complete, implementation not started) |
| Document version | 0.1.0 |
| Application version at target | 0.1.0 (Phase 1) → 1.0.0 (Phase 7, course deliverable) |
| Owner | Project author (single developer) |
| Master source of truth | **This document.** All other documents must agree with it. |
| Last updated | 2026-12-22 |

> **Rule of precedence:** if another document contradicts this one, this document wins and the other
> document has a defect. Changes to scope, units, defaults, or interfaces must be made here first, then
> propagated, then recorded in `DECISIONS.md` (decision log) and `CHANGELOG.md`.

---

## 1. Problem statement

Modern operating systems multiplex CPU, memory, block-storage, and network devices across many
processes. Users and operators see only aggregate symptoms ("the machine is slow") and have no evidence
about *which* resource saturated, *when* it started, or *whether* the current reading is normal for this
machine.

The project builds a local, Observable-by-design monitoring tool for a single machine that:

1. Samples four resource dimensions continuously — **CPU utilization, RAM usage, disk I/O throughput,
   network throughput** — plus static disk-space occupancy as supporting context.
2. **Persists every sample** so that the recent past can be replayed and graphed, not just the instant.
3. **Visualizes** the live and historical behavior in a browser dashboard.
4. **Flags abnormal consumption** deterministically, using rules that a reader of the report can audit.

The project is an Operating Systems course project, so the deliverable must also make the OS-level
mechanism visible: where each metric comes from (kernel counters vs. sampled deltas vs. derived
percentages), why rate metrics must be computed between two samples, and why counter resets, clock
adjustments, and sleep/hibernate create gaps that a naive implementation reports as spikes.

### 1.1 Refined problem statement (one paragraph)

> Build a single-machine, self-hosted monitoring agent and dashboard that samples CPU, memory, disk I/O,
> and network throughput at a configurable fixed interval, stores each sample in a local SQLite database
> with a UTC millisecond timestamp, serves the stored series and the live reading over a small HTTP API,
> renders live and historical charts in a browser without any cloud dependency, and detects sustained
> abnormal consumption as explicit episodes with a start, an end, and a peak value.

## 2. Objectives

| ID | Objective | How it is demonstrated |
|---|---|---|
| OBJ-1 | Collect four resource dimensions reliably at a fixed sampling interval | `resmon probe` output + `samples` rows at the configured interval (5 s default) |
| OBJ-2 | Preserve history with a defined schema, units, and retention policy | SQLite file; range queries return contiguous series |
| OBJ-3 | Visualize live and historical utilization | Dashboard with four charts, window selector, KPI tiles |
| OBJ-4 | Detect abnormal consumption deterministically and explainably | Anomaly episodes with rule, threshold, peak, duration |
| OBJ-5 | Account for OS-specific behavior and its limits explicitly | Platform matrix + degraded states in UI and API |
| OBJ-6 | Remain a course-appropriate engineering artifact | Small dependency set, one process, tests, documented decisions |

### 2.1 Learning outcomes (why the OS course cares)

- User-space vs. kernel-space data sources: Windows PDH/`NtQuerySystemInformation` counters vs. Linux
  `/proc/stat`, `/proc/meminfo`, `/proc/diskstats`, `/proc/net/dev`.
- Why utilization is **derived**, not read: percentages and rates are computed from cumulative counters
  over an interval, therefore interval length and clock behavior directly affect accuracy.
- Memory semantics: `used` vs. `available` vs. `free`; page cache and standby lists make "free" a poor
  health indicator.
- I/O scheduling and caching: block-device counters measure device traffic, not application intent; page
  cache absorbs reads, so a "slow disk" may show near-zero I/O.
- Interrupt/DPC time on Windows (`cpu_times_percent` exposes `interrupt` and `dpc`) as evidence that not
  all CPU time is attributable to user processes.
- Concurrency: a sampling thread, a web server's event loop, and a database writer sharing one process
  without blocking each other or corrupting state.

## 3. Scope

### 3.1 In scope

- A single monitored machine (localhost). No agents on other hosts, no central server.
- Windows 10/11 as the **primary and acceptance-tested** platform.
- Linux as a **supported secondary** platform (same code path, different psutil backend).
- macOS as **best-effort / partially supported** (disk I/O unavailable — see §7).
- Four live metric groups (CPU, RAM, disk I/O, network I/O) + disk-space context.
- Historical storage with configurable retention; query-time downsampling for charts.
- Rule-based anomaly detection producing persisted episodes.
- A local browser dashboard served by the same application process.
- Documentation set (this document plus the thirteen companion documents).

### 3.2 Out of scope (explicit non-goals)

| Out of scope | Reason |
|---|---|
| Multi-host / distributed monitoring, central aggregation | Contradicts "single machine" scope; needs service discovery and auth |
| Authentication, TLS, multi-user accounts | Tool binds to `127.0.0.1` by default; a course demo does not justify an auth system |
| Per-process disk and network attribution | Not available portably without ETW/eBPF; see §7 |
| GPU, temperature, fan, battery telemetry | `psutil.sensors_*` is absent or unreliable on Windows |
| Alert delivery (email, Slack, SMS, desktop notifications) | Detection is in scope. v2 Phase 2 adds optional webhook (generic, Slack, Discord) and email delivery, off by default; SMS and desktop delivery remain optional (OE-05) |
| Cloud/remote storage, ELK integration | Unnecessary infrastructure for a single-machine course project. v2 Phase 4 adds an optional Prometheus `/metrics` endpoint (off by default) so existing tools can scrape current values; resmon does not push to remote storage |
| Long-term capacity planning, forecasting, ML anomaly models | Out of objective OBJ-4's deterministic, auditable definition (a plain linear disk-space trend was added in v2 Phase 6, §6.7) |
| Mobile app, user accounts, RBAC | Not related to the objectives |
| Log ingestion other than the application's own samples/events | Not a log management product |

> **v2 note (2026-12-22):** [`ROADMAP_V2.md`](ROADMAP_V2.md) plans the v2 work. **Phase 1 is implemented:** owner
login (`RESMON_AUTH_PASSWORD`), signed sessions, and public sample demo mode (`api.public_demo = "sample"`).
**Phase 2 is implemented:** optional webhook and email alert delivery (`[alerts]`, schema v4), off by default.
**Phase 3 is implemented:** the dashboard threshold editor with saved overrides in `app_settings` (schema v5),
source reporting, history replay preview, and live application without a restart. **Phase 4 is implemented:** an
optional Prometheus `GET /metrics` endpoint (`[metrics] enabled`, `RESMON_METRICS_TOKEN`), off by default.
**Phase 5 is implemented:** live per-volume storage and per-adapter network tables (OE-04), in memory only.
**Phase 6 is implemented:** a linear disk-space trend (`GET /api/v1/forecast`) and standalone HTML reports
(`GET /api/v1/report`, `resmon report`), both read-only (§6.7). **Phase 7 is implemented:** `resmon watch`, a
read-only terminal view of the local database (§6.8). **Phase 8 is implemented:** `resmon init`, a guided
config file wizard (§6.9). **Phase 9 is implemented:** container-aware CPU and memory from Linux cgroups
(§6.10). These
are additive and stay off unless configured, so the **v1.0.0** scope and defaults above still describe local use.
The later phases (
`resmon init`, container-aware metrics, multi-host) are **not implemented yet**. When a later v2 phase lands,
update this specification first.

### 3.3 Essential vs. optional features

**Essential (required for a passing deliverable).** FR-01 … FR-19 in §5.1.

**Optional enhancements (only after all essential features and tests pass).** OE-01 … OE-09 in §5.3.
Each optional item names the phase in which it may be attempted and the risk it adds. Any optional item
that is not completed must be listed as "not implemented" in `README.md`, not silently omitted.

## 4. Target operating system and platform limitations

### 4.1 Target matrix

| Platform | Role | Support level |
|---|---|---|
| Windows 11 (x86-64) | **Primary development and acceptance platform** | Fully supported and tested |
| Windows 10 (x86-64) | Same backends as 11 | Supported (not part of the acceptance run) |
| Linux (x86-64, `/proc` available) | Secondary | Supported; disk I/O works via `/proc/diskstats` |
| macOS (Apple silicon / Intel) | Best effort | CPU/RAM/network supported; **disk I/O unavailable** |
| WSL2 / containers | Self-hosted demo only | Metrics reflect the VM/container view; cgroup-aware collection is out of scope (OE-09) |

The reference machine used for all performance targets in this document is the development machine
reported by `resmon probe`:

| Property | Value |
|---|---|
| OS | Windows 11, AMD64 |
| Python | 3.13.5 |
| psutil | 7.2.2 |
| Logical / physical cores | 12 / 8 |

Performance numbers in §6 are **targets and estimates**, not measurements. Any number that has not been
measured is labelled `(estimate)` or `(target)`. Phase 2 of `IMPLEMENTATION_PLAN.md` replaces the
estimates with measurements in `TESTING_PLAN.md` results.

### 4.2 Platform-specific limitations that the design must handle

These were verified against psutil 7.2.2 on the reference machine unless marked "(documented)".

| ID | Limitation | Impact | Mitigation (normative) |
|---|---|---|---|
| L-01 | `psutil.cpu_percent(interval=None)` returns `0.0` on the first call because it needs a previous reading to diff against (verified) | First sample would show a fake 0% CPU | Prime every `cpu_percent` handle once at startup and discard that value (RC-07) |
| L-02 | Windows has no `/proc`; CPU time comes from PDH/`NtQuerySystemInformation` counters with snapshot granularity | Very short intervals are less stable and quantize | Minimum sampling interval enforced at 500 ms; default 5000 ms (D-026) |
| L-03 | Windows `disk_io_counters(perdisk=True)` reports physical drives (e.g. `PhysicalDrive0`), not mount points (verified) | Display names differ from `C:\`; no per-partition I/O | Label disk I/O as system-wide block-device throughput; map names as reported |
| L-04 | Windows `net_io_counters` *lists* `Loopback Pseudo-Interface 1` and includes virtual adapters (VPN, Bluetooth, WSL/Hyper-V). **Corrected in v1.0 by measurement:** loopback TCP traffic is *not* counted on Windows 11 (100 MiB sent → 0.01 MiB counted, `docs/evidence/measurements.md`); on Linux `lo` is counted | Virtual adapters can duplicate traffic (e.g. VPN tunnel + physical NIC); localhost traffic is invisible on Windows and visible on Linux | Totals are documented as "all interfaces as reported by the OS"; the network demo/accuracy check uses UDP to TEST-NET-1 instead of loopback (D-033); per-interface breakdown is optional (OE-04) |
| L-05 | Windows `getloadavg()` returns `(0.0, 0.0, 0.0)` on the reference machine (verified) | Load average is meaningless on Windows | Load average is **not** a dashboard metric and is not stored |
| L-06 | macOS: `psutil.disk_io_counters()` is not implemented (documented) | Disk I/O panel cannot show data | Metric marked `unavailable`; UI and API expose a degraded state, no crash (FR-16) |
| L-07 | Per-process disk/network I/O is not portable without eBPF/ETW | Cannot attribute I/O to a process | Explicit non-goal; process attribution limited to CPU/RSS (OE-01) |
| L-08 | Per-process properties (`cpu_percent`, `exe`, `cmdline`) can raise `AccessDenied` for protected processes | Optional process list could crash the sampler | Exceptions are caught per process and the process is skipped |
| L-09 | System counters can reset (adapter re-enable, VPN reconnect, device reinstall, container restart) | Negative deltas produce nonsense rates | Negative delta → rate recorded as `0` and a `counter_reset` warning is logged (RC-09) |
| L-10 | Wall clock can move (NTP step, manual change); sleep/hibernate freezes the sampler | A long gap would be divided by a small interval and reported as a spike | Rates use monotonic time; a gap > 3 × interval marks the sample `is_gap=1`, stores `NULL` rates, and closes open episodes (RC-08) |
| L-11 | Reading counters itself costs CPU time | Monitoring overhead distorts the measurement | Overhead target NFR-01; overhead is measured and reported, not claimed |
| L-12 | Virtualized/cloud machines expose synthetic devices and shared CPUs | Absolute values are host-dependent | Thresholds are configurable per machine (AD-06); defaults are documented as generic. **v2 Phase 9:** inside a Linux container with a cgroup CPU quota or memory limit, CPU and memory are reported against that limit (§6.10) |

## 5. Requirements

Identifiers are stable and referenced by `SYSTEM_ARCHITECTURE.md`, `API_SPECIFICATION.md`,
`IMPLEMENTATION_PLAN.md`, and `TESTING_PLAN.md`.

### 5.1 Functional requirements

| ID | Requirement | Priority | Phase |
|---|---|---|---|
| FR-01 | Sample CPU utilization as a percentage of total logical capacity at the configured interval, with a valid first sample after priming | Must | 1 |
| FR-02 | Sample memory `used`, `available`, `total`, and swap `used` in bytes | Must | 1 |
| FR-03 | Sample system-wide disk read/write throughput in bytes per second, derived from counter deltas | Must | 1 |
| FR-04 | Sample disk-space occupancy (used/total bytes) for one configured path (default: the volume containing the database) | Must | 1 |
| FR-05 | Sample system-wide network sent/received throughput in bytes per second, derived from counter deltas | Must | 1 |
| FR-06 | Persist every accepted sample to SQLite with a UTC epoch-millisecond timestamp and the interval actually used | Must | 2 |
| FR-07 | Record each collector run (start, end, host, platform, app/psutil versions, interval, exit reason) so gaps are explainable | Must | 2 |
| FR-08 | Serve the most recent sample over HTTP for live display | Must | 4 |
| FR-09 | Serve a historical series for a requested range, downsampling server-side to a bounded number of points | Must | 4 |
| FR-10 | Detect sustained abnormal consumption using static thresholds and a rolling z-score, producing episodes with `started_at_ms`, `ended_at_ms`, `peak_value`, and the rule that fired | Must | 3 |
| FR-11 | Persist anomaly episodes and never duplicate an open episode for the same rule | Must | 3 |
| FR-12 | Serve anomaly episodes filtered by time range, metric, and open/closed status | Must | 4 |
| FR-13 | Render live CPU, RAM, disk I/O, and network charts plus KPI tiles, updating at the configured refresh interval | Must | 5 |
| FR-14 | Let the user switch the displayed window (5 m / 15 m / 1 h / 6 h / 24 h) and show the stored history for that window | Must | 5 |
| FR-15 | Show currently active anomalies prominently and mark anomalies on the timeline and in a list | Must | 5 |
| FR-16 | Display a metric as `unavailable` (with a reason) instead of a broken or empty chart when the platform cannot supply it | Must | 5 |
| FR-17 | Prune rows older than the configured retention period, on a schedule and on demand | Must | 2 |
| FR-18 | Read configuration from a TOML file with documented defaults; allow environment overrides for DB path and bind address | Must | 1 |
| FR-19 | Provide a CLI: `probe`, `run`, `collect`, `serve`, `db init`, `db prune`, `db stats`, `db check` | Must | 1–2 |
| FR-20 | Report collector health (last sample age, running/paused, DB writable) via the API and status bar | Should | 4 |
| FR-21 | Recover from an unclean shutdown: open episodes from the previous run are closed with `end_reason = "shutdown_unknown"` at startup | Should | 3 |

### 5.2 Non-functional requirements

| ID | Requirement | Verification |
|---|---|---|
| NFR-01 | Collector overhead ≤ **1.0 % of one logical core on average** at the default 5 s interval on the reference machine; also measured at the supported 1 s interval | Measured in Phase 2 (see `TESTING_PLAN.md` T-PERF-01); the collector's own CPU time is recorded |
| NFR-02 | Rate accuracy within **±10 %** of a known injected load (e.g. writing a fixed-size file, known-duration transfer) | Controlled test T-ACC-01 |
| NFR-03 | Live display latency: the newest stored sample is on screen within **1.5 × max(refresh interval, sampling interval)** at p95 — 7.5 s at the defaults. The status bar always states the sample's age in words | T-E2E-02 |
| NFR-04 | API p95 latency ≤ **150 ms** for a 1-hour window (720 rows at the 5 s default, 3600 at 1 s; ≤ 1200 returned points after bucketing) on the reference machine | T-PERF-02 |
| NFR-05 | First sample available within **one interval + 1 s** of process start (≈6 s at the default, ≤3 s at 1 s sampling) | T-START-01 |
| NFR-06 | Storage bounded: with 7-day retention at the **5 s default** the database stays under **40 MB** (≈2.4 MB/day); at the supported 1 s interval it stays under **150 MB** (≈12 MB/day). Both to be measured | T-DB-04 |
| NFR-07 | Collector survives a `psutil` exception for one metric: the sample is stored with that metric `NULL`, other metrics continue, and the failure is counted | T-ROB-01 |
| NFR-08 | Abrupt termination (`SIGKILL`/`taskkill /F`) does not corrupt the database; it reopens cleanly | T-DB-03 |
| NFR-09 | Runs without administrative elevation for all system-level metrics | T-PERM-01 |
| NFR-10 | No outbound network access by default; all UI assets served locally so the demo works offline. Outbound HTTP/SMTP happens only for enabled alert delivery (v2 Phase 2, V2-D06) | Review + T-E2E-01 |
| NFR-11 | Startup from a clean environment (Python 3.11+ present) in ≤ 10 minutes following `README.md` | T-SETUP-01 |
| NFR-12 | Typed, lint-clean code (`ruff`), ≥ 70 % line coverage on `collector/`, `storage/`, and `anomaly/` | Phase gates |
| NFR-13 | Deterministic tests: no test depends on real elapsed time or the host's real load; clocks and psutil snapshots are injected | Test design rule |

### 5.3 Optional enhancements

| ID | Enhancement | Value | Risk if attempted | Earliest phase |
|---|---|---|---|---|
| OE-01 | Top-5 processes by CPU and by RSS with share of total (CPU/RSS only) | Turns "which resource" into "which process" | Process enumeration cost and `AccessDenied` handling | 6 |
| OE-02 | CSV/JSON export of a time range for the course report | Reusable evidence in the report | Low | 6 |
| OE-03 | Per-core CPU breakdown (stacked or small multiples) | Shows imbalance the total hides | Adds payload size and chart count | 6 |
| OE-04 | Per-interface network breakdown | Explains loopback/virtual-adapter inflation (L-04) | Naming/duplication confusing | 6 — **done in v2 Phase 5** as a live view (§6.6), no per-interface history |
| OE-05 | Threshold-only alert delivery (desktop notification or webhook) | Demonstrates eventing | Introduces outbound network + secrets | 7 |
| OE-06 | Pause/resume collection from the dashboard | Convenient demo control | Needs a state endpoint + UI state | 7 |
| OE-07 | Adaptive sampling (fast when anomalies are active) | Interesting scheduling trade-off | Makes intervals irregular → complicates rates and bucketing | 7 |
| OE-08 | Container/cgroup-aware collection | Correct metrics inside containers | Requires platform-specific code paths | **Done in v2 Phase 9** for CPU and memory (§6.10); disk/network limits out of scope |
| OE-09 | Multi-host aggregation | — | Violates scope §3.2 | Not planned |

Optional items may be attempted **only** after the current phase's completion criteria are met, and must
not change any essential interface.

---

## 6. Normative parameters (defaults)

These values are normative. Any document or code that uses a different value is wrong. Every value is
configurable; the configuration key is given so `TECH_STACK.md`, `DATABASE_DESIGN.md`,
`ANOMALY_DETECTION.md`, and `API_SPECIFICATION.md` can refer to it.

| ID | Parameter | Default | Config key | Notes |
|---|---|---|---|---|
| P-01 | Sampling interval | **5000 ms** | `collector.interval_ms` | **Default changed to 5 s (D-026):** keeps collection overhead and growth modest while staying responsive on a dashboard. **1000 ms is supported** for controlled demonstrations; allowed 500–10000 ms; the measured value is stored per sample |
| P-02 | Database file | `data/resmon.db` | `storage.path` | Override: `RESMON_DB_PATH` |
| P-03 | HTTP bind | `127.0.0.1:8000` | `api.host`, `api.port` | Loopback only by default |
| P-04 | Live refresh interval (UI) | **5000 ms** | `api.ui_refresh_ms` | User-selectable 1000/2000/5000 ms. The effective poll rate is never faster than the sampling interval (P-01), so at the defaults a poll returns a new sample each time |
| P-05 | Default dashboard window | 5 minutes | — | UI state only, not stored |
| P-06 | Sample retention | **7 days** (168 h) | `storage.retention_days.samples` | Pruned hourly and on demand |
| P-07 | Anomaly event retention | **90 days** | `storage.retention_days.events` | Separate from samples |
| P-08 | Collector run retention | **90 days** | `storage.retention_days.runs` | |
| P-09 | Prune interval | 3600 s | `storage.prune_interval_s` | Plus a prune at startup |
| P-10 | Max points per chart series | **1200** | `api.max_points` | Exceeding it triggers auto-bucketing |
| P-11 | Rate baseline gap threshold | **3 × interval** | `collector.gap_factor` | Larger gap ⇒ `is_gap = 1`, rates `NULL` (15 s at the 5 s default) |
| P-12 | Static CPU threshold | **85 %** | `anomaly.cpu.threshold_pct` | |
| P-13 | Static RAM threshold | **90 %** | `anomaly.memory.threshold_pct` | |
| P-14 | Static disk read threshold | **20 MiB/s** | `anomaly.disk.read_threshold_bps` | Per direction |
| P-15 | Static disk write threshold | **20 MiB/s** | `anomaly.disk.write_threshold_bps` | Per direction |
| P-16 | Static network sent threshold | **5 MiB/s** | `anomaly.network.sent_threshold_bps` | Calibrate per machine |
| P-17 | Static network received threshold | **5 MiB/s** | `anomaly.network.recv_threshold_bps` | Calibrate per machine |
| P-18 | Trigger persistence | **3 consecutive samples** | `anomaly.trigger_samples` | ≈15 s at the 5 s default (≈3 s at 1 s) |
| P-19 | Clear persistence | **5 consecutive samples** | `anomaly.clear_samples` | Hysteresis; ≈25 s at the default |
| P-20 | Clear margin (percent metrics) | **5 percentage points** | `anomaly.clear_margin_pct` | value < threshold − 5 |
| P-21 | Clear margin (rate metrics) | **20 %** of threshold | `anomaly.clear_margin_ratio` | value < threshold × 0.8 |
| P-22 | Z-score window | **300 samples** (25 min at the 5 s default; 5 min at 1 s) | `anomaly.zscore.window` | |
| P-23 | Z-score multiplier | **3.0** | `anomaly.zscore.k` | |
| P-24 | Z-score minimum samples | **60** | `anomaly.zscore.min_samples` | ≈5 min at the default before any z-score episode can fire |
| P-25 | Z-score evaluation warmup | **60 samples** for evaluation; **300** for a full baseline | implied by P-22/P-24 | No `zscore` episode before P-24 samples (≈5 min at 5 s); statistics stabilise once the window is full (≈25 min) |
| P-26 | Severity: critical | static rule exceeded by **≥ 10 points** (percent) or **≥ 2 ×** threshold (rates) | fixed | Otherwise `warning` |
| P-27 | UTC storage precision | epoch **milliseconds** | — | One sample per `ts_ms` |
| P-28 | Byte-unit display | **binary** (KiB/MiB/GiB, 1024-based) | — | Stored as bytes, always |
| P-29 | API base path | `/api/v1` | — | |
| P-30 | Log file | `logs/resmon.log` | `logging.path` | Rotating, 5 × 2 MiB |
| P-31 | Disk-space path monitored | volume containing the database file (e.g. `D:\` when the DB is on `D:`) | `collector.disk_space_path` | One path; full disk-space table is out of scope |
| P-32 | Z-score meaningful-value floor (per metric) | CPU 25 %, RAM 70 %, disk read/write 5 MiB/s, net sent/recv 2 MiB/s | `anomaly.zscore.min_value.<metric>` | Prevents z-score alerts on trivially small values in very stable series |
| P-33 | Public demo mode (v2 Phase 1) | **`"off"`** | `api.public_demo` (`"off"` or `"sample"`) | `"sample"` serves fixed sample data to logged-out visitors and is active only when `RESMON_AUTH_PASSWORD` is set. Env override: `RESMON_PUBLIC_DEMO` |
| P-34 | Alert delivery master switch (v2 Phase 2) | **`false`** | `alerts.enabled` | Off means no transport is created and no outbound call happens |
| P-35 | Alert cooldown | **15 min** | `alerts.cooldown_minutes` | `0` or more; applies to repeated `open` alerts per rule, metric, and channel |
| P-36 | Alert minimum severity | **`"warning"`** | `alerts.min_severity` | `"warning"` or `"critical"` |
| P-37 | Notify on close | **`false`** | `alerts.notify_on_close` | Optional `closed` delivery |
| P-38 | Webhook channel | **disabled**, `kind = "generic"`, 5 s timeout | `alerts.webhook.enabled`, `.kind`, `.timeout_s` | `kind` is `generic`, `slack`, or `discord`; URL from `RESMON_ALERT_WEBHOOK_URL` only |
| P-39 | Email channel | **disabled**, port 587, `use_tls = true` | `alerts.email.enabled`, `.host`, `.port`, `.username`, `.from`, `.to`, `.use_tls` | Password from `RESMON_SMTP_PASSWORD` only; port 465 uses implicit TLS |
| P-40 | Alert retry policy | **4 total attempts**; backoff **10, 60, 300 s** | fixed (`resmon/alerts.py`) | Initial attempt plus 3 retries; after the last failure the row stays `failed` |

### 6.1 Fixed guard constants (not configurable in v1)

These are correctness guards, not tuning knobs: a wrong value produces nonsense numbers rather than different
behaviour. They are named constants in code, deliberately absent from `config.toml` so that a typo cannot
silently corrupt the arithmetic. Changing one requires a decision record (D-020).

| ID | Constant | Value | Lives in | Why fixed at this value |
|---|---|---|---|---|
| C-01 | Rate ceiling | 10 GiB/s (`10 × 1024³` bytes/s) | `collector/rates.py` (`RATE_CEILING_BPS`) | Above any real single-machine device. A computed rate beyond it means a broken counter, not a burst, so it is clipped and logged (RC-06, E-12) |
| C-02 | Z-score σ floor | 0.5 percentage points (percent metrics), 4096 bytes/s (rate metrics), and never below 1 % of the window mean | `anomaly/rules.py` (`SIGMA_FLOOR`) | A near-constant series has σ ≈ 0, which would turn a trivial blip into `z = inf`. The additional 1 %-of-mean term stops the guard from hiding genuine variance on wide-range metrics (§6.1 of `ANOMALY_DETECTION.md`) |
| C-03 | Disk-space sampling stride | every 30th tick (≈150 s at the 5 s default) | `collector/runner.py` (`DISK_SPACE_EVERY_N_TICKS`) | `disk_usage` stats the filesystem, and occupancy moves on human timescales. Intervening rows repeat the last known value so every row stays self-describing (`RESOURCE_COLLECTION.md` §3) |
| C-04 | Saved threshold validation bounds (v2 Phase 3) | percent thresholds `> 0` and `<= 100`; rate thresholds `> 0` and `<= C-01`; trigger and clear samples `1..100`; clear margin percent `0..50` and below every percent threshold; clear margin ratio `0..0.99` | `resmon/thresholds.py`, `resmon/config.py` | The bounds keep saved rules inside the same arithmetic guards as the detector and reject values that would make clearing impossible or rates exceed the rate ceiling |

### 6.2 v2 Phase 1 authentication settings (environment-only)

These values are secrets or deployment switches. They are read from the environment, not from `config.toml`, and
never appear in API responses or logs.

| Setting | Default | Rule |
|---|---|---|
| `RESMON_AUTH_PASSWORD` | unset | Auth is off when unset. When set, minimum 8 characters. One shared owner password; sessions expire after 7 days. |
| `RESMON_SESSION_SECRET` | random per process | Minimum 32 characters when auth is on. If absent, a random secret is generated and sessions end on restart. |
| `api.public_demo` / `RESMON_PUBLIC_DEMO` | `"off"` | `"off"` or `"sample"`. Demo mode is active only when auth is on. |

Access modes are `open` (no password), `owner` (valid session), `demo` (guest, sample mode on), and `locked` (guest,
sample mode off). In `locked` mode, `/dashboard` redirects to `/login`, data APIs return `401 unauthorized`, and
`/api/v1/health` returns only `status` and `app_version`. Demo data is generated in a temporary SQLite database and
never reads the real database. Writes require an owner session and a matching `X-Resmon-CSRF` header.

### 6.3 v2 Phase 2 alert delivery settings

Outbound alert delivery is off by default (`[alerts] enabled = false`): no transport is created and no outbound
call can happen. The webhook URL and SMTP password are environment-only secrets. Treat the whole webhook URL as a
secret because it can contain a token; it never appears in API payloads, logs, error text, or the UI.

| Setting | Default | Rule |
|---|---|---|
| `alerts.enabled` | `false` | Master switch. When false, `POST /api/v1/alerts/test` returns `400 alerts_disabled` |
| `alerts.cooldown_minutes` | `15` | `0` or more. A repeated `open` alert inside the cooldown is recorded as `suppressed` with reason `cooldown` |
| `alerts.min_severity` | `"warning"` | `"warning"` or `"critical"`; lower-severity triggers are not planned |
| `alerts.notify_on_close` | `false` | When true, a closed episode also creates a `closed` delivery row |
| `alerts.webhook.enabled` | `false` | Enables the webhook channel |
| `alerts.webhook.kind` | `"generic"` | `generic` (full JSON payload), `slack` (`{"text": ...}`), or `discord` (`{"content": ...}`) |
| `alerts.webhook.timeout_s` | `5.0` | Greater than 0; HTTP socket timeout in seconds |
| `alerts.email.enabled` | `false` | Enables the email channel |
| `alerts.email.host` / `.port` | `""` / `587` | Host name and port 1–65535 |
| `alerts.email.username` | `""` | SMTP login name; when set, `RESMON_SMTP_PASSWORD` is required |
| `alerts.email.from` / `.to` | `""` / `[]` | Sender address and non-empty recipient list; TOML key is `from` |
| `alerts.email.use_tls` | `true` | STARTTLS on port 587; port 465 uses implicit TLS |
| `RESMON_ALERT_WEBHOOK_URL` | unset | Environment-only secret. Must be an `http` or `https` URL |
| `RESMON_SMTP_PASSWORD` | unset | Environment-only secret. Never stored or returned |

A mute (`POST /api/v1/alerts/mute`) suppresses all event triggers with reason `muted`; `test` bypasses cooldown and
mute. A separate dispatcher thread sends due rows in `run` and `collect` modes. `serve` has no dispatcher, so it can
show history and send a test message but creates no new event alerts.

### 6.4 v2 Phase 3 saved threshold overrides

The dashboard **Thresholds** panel edits the ten static/hysteresis values (CPU percent P-12, memory percent P-13,
disk read/write P-14/P-15, network sent/received P-16/P-17, trigger samples P-18, clear samples P-19, clear margin
percent P-20, clear margin ratio P-21). Z-score settings stay in `config.toml`. Effective precedence is:

**saved dashboard override > environment > `config.toml` > built-in default.**

The override is stored as one JSON row in `app_settings` under key `thresholds`; this table is schema v5 and is
available for later settings. `GET /api/v1/thresholds` reports the effective values, configured base values, the
source of each value (`ui`, `environment`, `config`, or `default`), and the validation bounds (C-04). Saving
validates the complete set first, writes the row and any manual closes in one transaction, then updates the live
detector on its next tick without a restart. When a static/hysteresis value changes, open `static_threshold`
episodes close with `end_reason = "manual"` and static trigger/clear counters reset; z-score windows and open
z-score episodes stay untouched. Saving a value that equals the configured base still records an override row,
so the source stays visible until Reset; saving identical effective values does not close episodes. Reset deletes
the row and restores the configured values (and applies the same manual-close/live rules when the values differ).

`POST /api/v1/thresholds/preview` replays stored samples for proposed values over `1h`, `6h`, `24h` (default), or
`7d` on a read-only connection using the same pure replay function as `resmon calibrate`; it returns current and
proposed episode counts per metric and changes nothing. `PUT`, `DELETE`, and preview are owner-only and need CSRF in
auth mode; `GET` is also owner-only in auth mode. Public demo guests get no real threshold values or replay data;
the demo health payload shows fixed built-in sample thresholds. The SQLite file on a free Render instance is
temporary: a saved override resets when Render restarts unless the disk is persistent or the values are copied to
`config.toml`/environment.

### 6.5 v2 Phase 4 Prometheus metrics endpoint

| Setting | Default | Rule |
|---|---|---|
| `metrics.enabled` | `false` | When false, `GET /metrics` returns `404` whatever the credentials |
| `RESMON_METRICS_TOKEN` | unset | Environment-only secret. Scrapers send it as `Authorization: Bearer <token>`; compared in constant time and never logged or returned |

Access when enabled: a matching bearer token always works; a wrong bearer token (or one sent while no token is
configured) is rejected; without a bearer, local auth-off mode is open only when no token is set, and auth-on mode
needs an owner session. Demo and locked guests always get `401`. The body uses the Prometheus text format
(`text/plain; version=0.0.4`), reports only current values from the newest sample, omits unavailable values instead
of writing `0`, and uses only the `version` and fixed `metric` group labels. NFR-10 is unchanged: the endpoint is
inbound only and makes no outbound call. Operator guide: [`PROMETHEUS.md`](PROMETHEUS.md).

### 6.6 v2 Phase 5 live per-volume and per-adapter views

No new config key. In `resmon run`, two daemon threads separate from the collector keep current snapshots:
adapter counters every `collector.interval_ms`, volumes every C-03 stride (30 intervals). A hung or slow mount can
delay only the volume list, never a sample. Nothing is stored: the sample schema (v5) and database size are
unchanged, and per-interface history stays out of scope until a measured storage plan exists. `resmon serve`
reports `state = "not_collecting"` because it may serve a database recorded on another machine. Demo guests get
fixed fictional volumes and adapters. Adapter rates follow the total-network guards (RC-04, RC-08, RC-09).
Measured extra CPU for the two threads: 0.04–0.09 % of one core at 5 s and about 0.5 % at 1 s, where most of the
cost is the Windows per-adapter counter call (`docs/evidence/measurements.md`).

### 6.7 v2 Phase 6 capacity forecast and HTML reports

| Key | Default | Meaning |
|---|---|---|
| `forecast.min_samples` | `12` | Fewest valid disk-space readings before a trend is fitted (must be ≥ 2) |
| `forecast.min_span_hours` | `1.0` | Shortest time between the first and last reading used (must be > 0) |

The forecast is an ordinary least-squares line through stored `disk_space_used_bytes` for the monitored path
(non-gap rows with the same `disk_space_total_bytes` as the newest reading). It reports `insufficient_data`,
`not_rising` (slope ≤ 0, no date) or `rising` with 90 % and 100 % dates; dates more than 10 years away are reported
as beyond the horizon. It describes recorded usage and is not a workload prediction; ML forecasting stays out of
scope (§3). Disk space is sampled at the C-03 stride, so a fresh install needs about an hour of data by default.

A report is one self-contained ASCII HTML file (inline CSS and SVG, no scripts or external references) with host
facts, summary statistics, charts, anomaly episodes, the forecast, effective thresholds and notes on unavailable
metrics and gaps. `resmon report` opens the database read-only and writes nothing to it; `--deliver webhook|email`
reuses the Phase 2 alert channels (email attaches the file, a generic webhook receives the HTML in its JSON, Slack
and Discord receive a text summary). The API and the CLI render identical bytes for the same range and clock.

### 6.8 v2 Phase 7 terminal view

No config key. `resmon watch` opens the configured database read-only and prints the newest sample every
`--refresh-ms` (default 2000, floor 500): local time, sample age, CPU %, memory %, disk read/write, disk space,
network sent/received (binary units, `n/a` when missing) and open anomaly episodes by severity. A sample older than
3 × its interval is marked `STALE` (the dashboard's rule). Escape codes are written only to a VT-capable terminal;
colour also respects `--no-color` and `NO_COLOR`. A missing, empty, locked or damaged database exits with code 2;
a failed open or read is retried once after 0.5 s. No HTTP server or network request is involved.

### 6.9 v2 Phase 8 setup wizard

No config key. `resmon init` writes `config.toml` (or `--config PATH`) with `api.host`, `api.port`,
`collector.interval_ms`, `storage.retention_days.samples`, the six static thresholds and `storage.path`. Defaults and
limits are taken from `Config` and `validate`, never copied. Secrets are never asked for. One probe reading with the
chosen settings is shown before writing; its failure is informational. The output is checked by `load_config` (no
warnings, every chosen value round-trips) and replaces the target atomically; `--force` keeps a timestamped backup.
`--non-interactive` uses the defaults. Exit `2` when nothing was written.

### 6.10 v2 Phase 9 container-aware metrics

| Key | Default | Meaning |
|---|---|---|
| `collector.container_mode` | `"auto"` | `auto`: on Linux, use cgroup v2 (v1 best effort) CPU quota and memory limit when they are below the host; `off`: host view (env `RESMON_CONTAINER_MODE`) |

CPU % is relative to the quota (100 % = the full allowance); memory uses the limit as total and usage minus inactive
file cache as used; cgroup v2 swap replaces host swap when present. Other metrics are unchanged. Any read problem
keeps or switches that metric to the host value with one warning. `/api/v1/system` reports a `container` object and
`/api/v1/health` a summary. Rows from host and container mode are not comparable; use a fresh database when the
mode changes. Formulas and guards: `RESOURCE_COLLECTION.md` §2.8.

### 6.11 v2 Phase 10 multiple hosts (server side)

| Key | Default | Meaning |
|---|---|---|
| `server.hosts_dir` | `"data/hosts"` | Directory for `registry.db` and one database per agent host (env `RESMON_HOSTS_DIR`) |

The server's own database is the host `local`. `resmon host add|list|remove` (or the `/api/v1/hosts` routes)
registers a host and prints its token once; only a SHA-256 hash is stored. Agents upload batches to
`POST /api/v1/ingest` with that token; every read route takes `?host=`. Removing a host revokes its token and keeps
its database renamed. Agent data follows this server's retention. Threshold editing, alert delivery, processes and
live breakdowns stay local-only. Use HTTPS for agents outside a trusted LAN. Details: `API_SPECIFICATION.md` §4.16,
`DATABASE_DESIGN.md` §12, D-044.

## 7. Units, timestamps, and data conventions

These conventions are mandatory in the database, the API, and the UI. Mismatches between them are a
defect.

| Quantity | Storage unit | API representation | Display |
|---|---|---|---|
| Timestamp | `INTEGER` epoch **milliseconds, UTC** (`ts_ms`) | ISO-8601 UTC string **and** `ts_ms` integer | Local time, 24 h clock, `HH:MM:SS` |
| CPU utilization | `REAL` percent of total logical capacity, 0–100 | number 0–100, rounded to 1 decimal | `57.5 %` |
| Memory / disk space | `INTEGER` bytes | integer bytes | `9.4 GiB` (binary, 1 decimal) |
| Disk / network throughput | `REAL` bytes per second | number, bytes/s | `12.3 MiB/s` |
| Interval | `INTEGER` milliseconds | integer ms | not shown |
| Anomaly threshold / peak | same unit as the metric | number | same as metric |
| Missing value | `NULL` in SQLite | `null` in JSON | `unavailable` (never `0`) |

Conventions:

- **Never store a percentage for memory or disk space.** Store bytes; compute the percentage at the
  presentation layer from the same two numbers, so the ratio is always internally consistent.
- **Never store a cumulative counter.** Store only rates (bytes/s) and instantaneous percentages.
  Cumulative values restart, overflow, and are meaningless to a reader.
- **`0` means measured zero. `NULL`/`null` means not measured.** The UI must not render `null` as `0`,
  because that would report "no disk I/O" on macOS where the metric does not exist.
- Averages over a bucket are arithmetic means **including** `NULL` exclusion (SQLite `AVG` ignores
  `NULL`); a bucket with no non-`NULL` values stays `NULL`.

### 7.1 Timestamp semantics

- `ts_ms` is the **wall-clock time at which the sample was completed** (after all counters were read),
  truncated to milliseconds, in UTC. It is used for storage and display.
- Rate computation uses `time.monotonic_ns()` deltas, never wall-clock deltas. This makes rates immune to
  NTP steps (L-10) while keeping the stored timeline human-readable.
- A run whose samples are separated by more than P-11 is treated as gapped: the row is stored with
  `is_gap = 1` and `NULL` rates rather than a fabricated spike.
- **Clock regression** — the wall clock moves backwards by more than one millisecond (manual change, VM
  resume, an NTP step). The sample is stored with `ts_ms = last_stored_ts_ms + 1` and a `clock_regression`
  warning records the size of the step. `ts_ms` is the primary key and the live query is
  `ORDER BY ts_ms DESC LIMIT 1`, so a regressed timestamp would both collide with an existing row and freeze
  the dashboard on an older sample. The clamp keeps the timeline monotonic (AC-01) at the cost of a bounded,
  logged distortion of at most the step size (E-19). Rates are unaffected because they use the monotonic
  clock (RC-05).
- Duplicate `ts_ms` is resolved by keeping the first row and logging a `duplicate_timestamp` warning; the
  second sample is counted as `sample_skipped`. After the regression clamp above, a duplicate can only arise
  from two samples completing inside the same millisecond, which the 500 ms interval floor makes impossible
  — the guard is retained as defence in depth for imported or hand-edited data.

### 7.2 Data retention rules

- Pruning deletes rows with `ts_ms < now_ms − retention_days × 86_400_000`.
- Anomaly episodes are pruned by `started_at_ms`; **open episodes are never pruned** (an open episode is
  live state, not history).
- Pruning runs at startup and every P-09 seconds; it runs in short chunked transactions under
  `busy_timeout` (see `DATABASE_DESIGN.md` §4/§7) and must not block sampling.
- Retention 0 disables pruning for that table. `db prune --dry-run` reports what would be deleted.
- Pruning is not VACUUM by default; `db prune --vacuum` optionally reclaims file space (documented as
  slow, offline operation).

## 8. Acceptance criteria

A criterion is only "met" with evidence (a test result, a command output, or a screenshot path recorded in
the test log). "It seemed to work" is not evidence.

| AC | Criterion | Evidence |
|---|---|---|
| AC-01 | After `resmon run`, a new row appears in `samples` every configured interval (5 s by default) and `ts_ms` increases monotonically | T-COL-01, T-COL-08 |
| AC-02 | CPU, RAM, disk, and network values are plausible against an independent reference (Task Manager / `typeperf` / `vmstat`) within the stated accuracy | T-ACC-01 |
| AC-03 | The dashboard shows all four live charts updating without a page reload; the newest point is ≤ 1.5 × max(refresh, sampling interval) old at p95 | T-E2E-02 |
| AC-04 | Selecting a window loads stored history for that range, including after a process restart (data survived) | T-E2E-03 |
| AC-05 | A sustained CPU load above the threshold creates exactly **one** episode, which closes after load stops | T-ANOM-02 |
| AC-06 | Killing and restarting the app loses no committed sample and corrupts no data | T-DB-03 |
| AC-07 | A collector gap (stop longer than 3 × interval — 15 s at the default — then restart) produces `is_gap = 1` rows with `NULL` rates, no spike in charts | T-COL-03 |
| AC-08 | On macOS, the disk chart shows `unavailable` with a reason and the rest of the dashboard works | T-PLAT-02 |
| AC-09 | Old rows are pruned per policy; open episodes survive pruning | T-DB-05 |
| AC-10 | `README.md` setup instructions work end-to-end on a clean machine within 10 minutes | T-SETUP-01 |
| AC-11 | Ruff and the documented test suite pass; coverage ≥ 70 % on core modules | Phase gates |
| AC-12 | Every document in this set is internally consistent with §6 and §7 | Documentation review (phase 0 gate) |

## 9. Edge cases

Each case has a defined behavior. Behavior not listed here must be decided and added, not improvised.

| ID | Edge case | Required behavior |
|---|---|---|
| E-01 | First sample after startup (no previous counters) | CPU primed (L-01); rates `NULL`; row stored with `is_gap = 0` |
| E-02 | Interval longer than requested (slow machine, GC pause) | Store the **actual** interval in `interval_ms`; rates use actual monotonic delta |
| E-03 | Counter reset / adapter reconnect (negative delta) | Rate `0`, log `counter_reset`, increment `metric_errors` |
| E-04 | System sleep/hibernate (gap > 3 × interval) | `is_gap = 1`, rates `NULL`, close open episodes with `end_reason = "collector_gap"` |
| E-05 | Disk I/O unsupported (macOS) | `NULL` disk rates forever on that platform; API reports `unavailable` + reason |
| E-06 | Database file unwritable / disk full | Log fatal, stop the collector, API `/health` returns `degraded`, UI shows an error banner; no retry loop that spams writes |
| E-07 | Database locked by another process | Respect `busy_timeout`; on final failure skip the sample and count it (never crash the loop) |
| E-08 | Clock step backwards | First row for a `ts_ms` wins; later duplicate skipped with a warning (E-02/§7.1) |
| E-09 | Two app instances on the same DB | Second instance detects the open run via lock/write check and refuses to start the collector (documented; not supported) |
| E-10 | Anomaly active when the app stops | Next start closes it with `end_reason = "shutdown_unknown"` (FR-21) |
| E-11 | Threshold held exactly at the boundary | `>=` triggers; clearing requires the margin (P-20/P-21), so a value oscillating at the threshold does not flap |
| E-12 | Extremely high values (counter underflow, division by tiny delta) | Values are clamped to a documented ceiling and logged; no `inf`/`NaN` reaches storage |
| E-13 | Window requested larger than retention | API returns available data plus `retention_limited: true`; no error |
| E-14 | Range with no data points | API returns `200` with an empty array and `bucket_applied`; UI shows "no data in range" |
| E-15 | `from > to` or invalid parameters | `400` with a structured error; never a 500 |
| E-16 | Browser tab hidden / laptop asleep (client side) | Charts resume on visibility; no unbounded request backlog |
| E-17 | Multiple browser tabs open | Each polls independently; server is read-only for these endpoints; no extra collector work |
| E-18 | Permissions denied for optional process info | Skip that process; never fail the sample (L-08) |
| E-19 | Wall clock steps backwards (manual change, VM resume, NTP step) | `ts_ms` clamped to `last_stored_ts_ms + 1`; `clock_regression` logged with the step size; rates still computed from monotonic time (§7.1, D-024) |

## 10. Risks

| ID | Risk | Likelihood | Impact | Mitigation | Owner action |
|---|---|---|---|---|---|
| R-01 | psutil behavior differs from documentation on the acceptance machine | Medium | Medium | `probe` command is the first deliverable; platform matrix is validated in Phase 1 | Run `probe` on the demo machine before Phase 2 |
| R-02 | Anomaly thresholds are miscalibrated for the demo machine and never fire (or fire constantly) | High | High | Configurable thresholds; a synthetic load script generates known load for the demo (T-ANOM-04); calibration step in Phase 3 | Calibrate and record values in `DECISIONS.md` |
| R-03 | Short-interval CPU measurement is noisy on Windows (L-02) | Medium | Medium | 5 s default, 1 s available for demos, minimum 500 ms, 3-sample trigger requirement | Document noise in the report |
| R-04 | Scope creep into multi-host/auth/alerting | Medium | High | §3.2 non-goals; optional items gated by phase | Refer to §3.2 when tempted |
| R-05 | Charts become slow with large ranges | Medium | Medium | Server-side bucketing (P-10), enforced point cap | Verify T-PERF-02 |
| R-06 | SQLite write contention between collector and API reads | Low | Medium | WAL mode, single writer thread, short transactions | Verify T-PERF-01 |
| R-07 | Demo fails because the machine is idle and nothing interesting is shown | Medium | Medium | Synthetic load script; replay of stored history; controlled anomaly demo script | Prepare demo script in Phase 7 |
| R-08 | Time spent on UI polish displaces core correctness | Medium | High | Phase order: collection → storage → detection → API → UI | Enforce phase gates |
| R-09 | macOS disk limitation discovered late during the demo | Low | Medium | Degraded state is a Phase 5 acceptance criterion, not an afterthought | T-PLAT-02 |
| R-10 | Course report needs numbers not yet measured | Medium | Low | `(estimate)` labels; measurements added in Phase 2 and 7 | Update docs with real values |

## 11. Expected outcomes / deliverables

1. A runnable local application (`python -m resmon run`) that starts collection and the dashboard.
2. A SQLite database containing at least one realistic recorded session with both normal and abnormal
   periods, usable as report evidence.
3. A dashboard demonstrating live gauges/charts, historical windows, and anomaly markers.
4. This documentation set, consistent and reviewed, with a decision log.
5. A test suite and a test log with the acceptance criteria results.
6. A short demonstration procedure (in `README.md`) that takes < 5 minutes.

## 12. Assumptions

| ID | Assumption | If false |
|---|---|---|
| A-01 | The evaluation machine is the developer's Windows 11 laptop (12 logical cores) | Re-run calibration; thresholds are configurable |
| A-02 | Python 3.11+ can be installed and packages installed from PyPI at setup time | Vendor wheels; document offline install |
| A-03 | No administrative privileges are available during the demo | All required metrics work unelevated (NFR-09); validate in Phase 1 |
| A-04 | A modern browser (Chromium/Firefox) is available for the dashboard | Charts require canvas + ES2020 |
| A-05 | The demo machine has at least 4 GB free disk for the database | Retention limits growth; lower retention if needed |
| A-06 | Only one instance of the application runs at a time | E-09: second instance refuses to start the collector |

## 13. Open decisions

Unresolved items are recorded here rather than silently assumed. **All six items below are closed** (2026-10-25);
the table is kept for traceability, and each row names the decision record. A new unresolved item must be added
here — with what it blocks and when it is needed — rather than assumed.

| ID | Question | Resolution | Blocks | Needed by |
|---|---|---|---|---|
| O-01 | Is per-process attribution (OE-01) required by the course rubric or a nice-to-have? | **Closed (D-027):** optional, Phase 6 only; CPU and RSS only, no administrator rights, inaccessible processes skipped. The project must pass all core requirements with it omitted | — | — |
| O-02 | Are 7-day sample retention and 1 Hz sampling acceptable, or does the report require multi-week history? | **Closed (D-026):** 7-day retention, **5 s default** interval, 1 s supported for demonstrations. Storage and query consequences documented (NFR-06, NFR-04) | — | — |
| O-03 | What counts as "abnormal" for grading — must every rule family fire in the demo? | **Closed (D-028):** all four static rules (CPU, memory, disk throughput, network throughput) plus a CPU z-score rule, verified with deterministic synthetic sequences; live natural anomalies are not required | — | — |
| O-04 | Should the deliverable include CSV export for the report (OE-02)? | **Closed (D-029):** desirable, time-permitting only; bounded ranges, consistent `null` handling, must not block the collector or API | — | — |
| O-05 | Is macOS support actually needed for the demo, or is Windows-only acceptable? | **Closed (D-025):** Windows is the acceptance platform; macOS remains best-effort with the documented degraded disk path. No additional macOS work is scheduled | — | — |
| O-06 | Which license applies to the repository? | **Closed (D-030):** MIT License; the copyright holder must be inserted by the project owner (`LICENSE` at the repository root). Any institution requirement takes precedence | — | — |

## 14. Definition of done (project level)

The project is done when: all Must requirements are implemented and demonstrated; all acceptance criteria
have recorded evidence; the test suite passes on the acceptance platform; every document reflects the
implemented behavior; open decisions are closed or explicitly deferred; and the README lets a stranger run
the app and reproduce the demo.

## 15. Document map

| Document | Purpose |
|---|---|
| `PROJECT_SPECIFICATION.md` | **Master.** Problem, scope, requirements, parameters, acceptance criteria |
| `TECH_STACK.md` | Evaluated alternatives and selected technologies, with reasons |
| `SYSTEM_ARCHITECTURE.md` | Components, responsibilities, concurrency model, data flow, failure behavior |
| `RESOURCE_COLLECTION.md` | Per-metric sources, formulas, units, priming, gaps, error handling |
| `DATABASE_DESIGN.md` | Schema, indexes, migrations, retention SQL, query patterns |
| `DASHBOARD_SPECIFICATION.md` | Screens, panels, states, interaction, accessibility, visual rules |
| `ANOMALY_DETECTION.md` | Rules, algorithm, state machine, severity, calibration, limitations |
| `API_SPECIFICATION.md` | REST endpoints, parameters, payloads, error format |
| `IMPLEMENTATION_PLAN.md` | Phases, dependencies, deliverables, completion criteria |
| `TESTING_PLAN.md` | Test levels, cases by ID, performance/accuracy methods, evidence log |
| `DEPLOYMENT.md` | Setup, run modes, configuration, packaging, operations runbook |
| `README.md` | Orientation, quickstart, doc index, status |
| `DECISIONS.md` | Decision log (ADR-lite) and resolved open questions |
| `CHANGELOG.md` | Version history of the application and the documentation set |
