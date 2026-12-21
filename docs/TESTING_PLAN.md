# Testing Plan

| Field | Value |
|---|---|
| Document status | Draft for review |
| Version | 0.1.0 |
| Depends on | `PROJECT_SPECIFICATION.md` §5/§8, `RESOURCE_COLLECTION.md` §7, `DATABASE_DESIGN.md` §10, `ANOMALY_DETECTION.md` §9, `API_SPECIFICATION.md` §5, `DASHBOARD_SPECIFICATION.md` §5/§10 |
| Last updated | 2026-10-25 |

**Status of all cases: not yet run.** Results are recorded in §7 as implementation proceeds. A case without a
recorded result is not a pass.

---

## 1. Strategy

| Level | Scope | Tool | Runs |
|---|---|---|---|
| Unit | Rate math, gap/reset handling, detector state machine, formatters, bucket selection | pytest | Every change (seconds) |
| Integration | Repository ↔ real SQLite file, collector loop ↔ repository, startup repair, pruning | pytest + `tmp_path` | Every change |
| API contract | Every endpoint's shape, `null` semantics, error envelope, bucketing, degradation | `TestClient` (in-process ASGI) | Every change |
| Static/UI assets | Assets served locally, no CDN, expected structure present | pytest (file + HTML assertions) | Every change |
| System/E2E | Real psutil, real SQLite, real HTTP, real browser | Manual checklist + `curl` + scripted load | Phase gates |
| Performance | Overhead, latency, growth, startup | Instruments in the app + timing scripts | Phase 2/4/7 |
| Platform | Windows acceptance, Linux secondary, macOS degradation | Manual on available hosts | Phase 1/5/7 |

Non-negotiable test properties:

1. **No test depends on real time or real system load.** Clocks, monotonic deltas, and psutil snapshots are
   injected (RC-13, NFR-13). A test that sleeps is a design defect.
2. **No test depends on the developer's DB.** Every DB test uses `tmp_path` with its own schema.
3. **`null` is asserted explicitly.** Tests check `is None`, not falsiness: a `0.0` regression must fail.
4. **Every acceptance criterion (AC-01…AC-12) maps to at least one case** (§7).
5. **Failures are recorded, not deleted.** A flaky or failing case is reported with its output.

### 1.1 Commands

```bash
pytest -q                                   # full suite
pytest tests/test_rates.py -q               # one module
pytest --cov=resmon --cov-report=term-missing
ruff check . && ruff format --check .
```

Coverage gate: **≥ 70 %** lines on `resmon/collector/`, `resmon/storage/`, `resmon/anomaly/` (NFR-12). The
dashboard JS is excluded from the numeric gate and covered by E2E cases (§6).

### 1.2 Fixtures (`tests/conftest.py`)

| Fixture | Provides | Used by |
|---|---|---|
| `fake_clock` | `now_ns()` / `now_ms()` controlled manually; no real sleep | rates, runner, detector |
| `fake_counters` | Mutable cumulative counter objects to produce deltas and resets | rates |
| `fake_source` | psutil-like source returning scripted `Reading`s; can raise per metric | metrics, runner, collector tests |
| `temp_db` | Initialised SQLite file in `tmp_path`, write connection | repository, API, DB tests |
| `seeded_db` | `temp_db` pre-filled with N synthetic samples (configurable interval, gaps, nulls) | API, repository, summary |
| `client` | FastAPI `TestClient` bound to a `seeded_db` | all API tests |
| `config` | `Config` object with test-friendly paths/intervals | all |

---

## 2. Test case catalogue

Each case names its expected result so it can fail. IDs are referenced by `IMPLEMENTATION_PLAN.md` phases.

### 2.1 Value correctness — `T-ACC`, `T-MET`, `T-PERM`

| ID | Case | Expected |
|---|---|---|
| T-MET-01 | CPU reading with a fake source returning `42.0` | `Reading.cpu_percent == 42.0`; percent kept as float, no rounding in the collector |
| T-MET-02 | Memory reading | `total`, `used`, `available`, `swap_used` mapped to the exact `Reading` fields; no percent stored |
| T-MET-03 | Disk-space reading for a path | Bytes mapped; `disk_space_used_bytes <= disk_space_total_bytes` |
| T-MET-04 | Disk I/O raises `NotImplementedError` | `disk_read_bps`/`disk_write_bps` are `None`; `availability["disk_io"] == "unsupported"`; other fields populated |
| T-MET-05 | psutil raises `AccessDenied` for a metric | `availability` reason is `access_denied`, distinct from `unsupported` |
| T-PERM-01 | Run on Windows without elevation | CPU/memory/disk/network populate; no admin prompt; documented in results |
| T-ACC-01 | Write a known 512 MiB file in a measured interval | Reported disk write rate within ±10 % of `bytes / elapsed` (NFR-02) |
| T-ACC-02 | Known-size network transfer: UDP to TEST-NET-1 (`192.0.2.1`) on Windows, loopback on Linux | `net_sent_bps` within ±10 % of the on-wire size over the window. Received bytes need a second host and are not verifiable offline (L-04, D-033) |
| T-ACC-03 | Compare idle CPU with Task Manager (30 s average) | Values within 5 percentage points of each other; discrepancy recorded either way |

`T-ACC-*` are manual and machine-dependent. They are documented as **comparison checks**, not absolute truths:
Task Manager and psutil sample on different cadences, so a small difference is expected and explained.

### 2.2 Rate derivation — `T-RATE`

| ID | Case | Expected |
|---|---|---|
| T-RATE-01 | Normal delta: +10 MiB over 1 s | `10 MiB/s` exactly (±1e-6) |
| T-RATE-02 | First snapshot (no previous) | All rates `None`; `is_gap is False`; CPU/memory populated (RC-04) |
| T-RATE-03 | Counter reset (delta < 0) | Rate `0.0`; `counter_reset` logged; no negative or huge value; next tick normal (T-COL-04, RC-09) |
| T-RATE-04 | Gap: delta = 5 × interval | `is_gap is True`; rates `None`; CPU/memory populated (RC-08) |
| T-RATE-05 | Non-positive or tiny delta (`dt = 0`) | No division by zero; `is_gap True`; rates `None` |
| T-RATE-06 | Absurd delta producing > 10 GiB/s | Clipped to the ceiling; `rate_clamped` logged; no `inf`/`nan` reaches storage (E-12, RC-06) |
| T-RATE-07 | Percent value out of range (e.g. 100.4) | Clipped into `[0, 100]` |
| T-RATE-08 | Wall clock steps backwards between samples; monotonic advances | Rate computed from monotonic dt, unaffected by the wall-clock step (RC-05) |

### 2.3 Collector loop — `T-COL`

| ID | Case | Expected |
|---|---|---|
| T-COL-01 | Runner driven by a fake clock: 12 ticks at 5000 ms, then the same with 60 ticks at 1000 ms | 12 rows (60), strictly increasing `ts_ms`, `interval_ms` equal to the driven delta within ±1 ms (AC-01) |
| T-COL-02 | First stored sample after priming | `cpu_percent` is not the discarded priming `0.0`; disk/net rates `None` (L-01, RC-07) |
| T-COL-03 | Stop for longer than 3 × interval (≥15 s at the default; note that a 5 s stop is **not** a gap at 5 s sampling) then resume | First row after restart has `is_gap = 1` and `null` rates; no spike (AC-07) |
| T-COL-04 | Run record lifecycle | One `collector_runs` row per start with versions and interval; closed on graceful stop with `exit_reason` |
| T-COL-05 | Overhead accounting | Logged rolling overhead appears every 60 samples; value is plausible (0–50 ms) |
| T-COL-06 | Graceful stop | Thread stops within one interval; buffer flushed; run row closed; no exception traceback |
| T-COL-07 | Database write raises `OperationalError` | Sample skipped, `write_errors` incremented, loop continues (E-07) |
| T-COL-08 | Wall clock regresses 5 s between two ticks | Stored `ts_ms` is clamped to `last_ts_ms + 1` and stays monotonically increasing (AC-01); `clock_regression` logged with the step; rates computed from monotonic time are unaffected (E-19, D-024) |

### 2.4 Database and repository — `T-DB`, `T-REPO`

| ID | Case | Expected |
|---|---|---|
| T-DB-01 | Fresh DB init | `user_version = 1`; three tables; the partial unique index exists |
| T-DB-02 | Migration path | A v1 DB opens with newer code: additive column added, old rows `NULL`, `user_version` bumped; a **newer** `user_version` refuses to start |
| T-DB-03 | `taskkill /F` mid-write, then reopen | `quick_check` ok; committed rows present; collector restarts (NFR-08, AC-06) |
| T-DB-04 | 10-minute run growth at the 5 s default and at 1 s | Measured bytes/row extrapolates under **40 MB** at 7 days at the default and under **150 MB** at 1 s; `DATABASE_DESIGN.md` §8 updated with both numbers (NFR-06) |
| T-DB-05 | Prune with samples/events/runs older than retention | Old samples and **closed** events deleted; open events and recent rows survive (AC-09) |
| T-DB-06 | Duplicate open episode insert (same rule+metric) | `IntegrityError` from `uq_events_open`; detector logs and re-syncs; only one open row remains (FR-11) |
| T-DB-07 | Startup repair | Orphan run closed with `shutdown_unknown` and `ended_at_ms = MAX(samples.ts_ms)`; orphan episodes closed (FR-21) |
| T-DB-08 | Read-only connection | A write through the read-only URI fails; reads succeed (the connection must be opened with `uri=True`, otherwise the mode is ignored) |
| T-DB-09 | Orphan episode whose samples were already pruned | Startup repair closes it at `started_at_ms` with `shutdown_unknown`, the `CHECK (ended_at_ms >= started_at_ms)` is not violated, and startup completes (FR-21) |
| T-REPO-01 | Bucketed series: 300 rows, bucket 5000 ms | 3 points; each is the exact mean of its rows; `sample_count` sums to 300; timestamps are bucket starts |
| T-REPO-02 | Bucket containing only `null` disk values | Point's disk field is `None`, not `0` |
| T-REPO-03 | `MAX(is_gap)` propagation | A bucket with one gap row reports `any_gap: true` |
| T-REPO-04 | Summary percentiles | `p95` equals the nearest-rank 95th value of the fixture (checked against a hand-computed expectation) |
| T-REPO-05 | Events overlap query | An episode spanning the range boundary is included; one entirely before the range is excluded |
| T-REPO-06 | Query plans | `EXPLAIN QUERY PLAN` shows PK range scan for `samples` and index use for events as data grows |

### 2.5 Anomaly detection — `T-ANOM`

| ID | Case | Expected |
|---|---|---|
| T-ANOM-01 | Calibration load on all four dimensions | One episode per dimension (or documented threshold-specific subset); peaks near observed maxima |
| T-ANOM-02 | Sustained CPU saturation above 85 % (≥ 3 intervals) | Exactly one episode; opens after 3 breaching samples (≈15 s at the default) and closes after 5 clearing samples (≈25 s); `severity = critical` if ≥ 95 % (AC-05) |
| T-ANOM-03 | Values oscillating 84/86/84/86 % around the 85 % threshold | At most one episode; no flapping (E-11) |
| T-ANOM-04 | 300 idle samples then 20 spike samples (z-score) | One `zscore` episode; `detail.trigger` contains `z`, `mean`, `stddev`; peak recorded |
| T-ANOM-05 | Gap while an episode is open | Episode closed with `collector_gap`, `ended_at_ms` = last abnormal sample; z-score window cleared |
| T-ANOM-06 | Restart while an episode is open | On next start it is closed with `shutdown_unknown`, never duplicated (T-DB-06/07 related) |
| T-ANOM-07 | Floor boundary (idle 3 % baseline, then a single spike) | 24 % spike → no episode (below the 25 % floor); 26 % spike → eligible (subject to the 3-sample trigger). Floor comparison is `>=` |
| T-ANOM-08 | Warmup | No z-score episode before 60 evaluated samples |
| T-ANOM-09 | Rate-metric clear margin | A rate episode does not clear at 95 % of the threshold; clears at 79 % (20 % margin) |
| T-ANOM-10 | `NULL` metric during an open episode | Does not close the episode and does not reset the clear counter |
| T-ANOM-12 | Deterministic synthetic sequences for **all four** static rules (CPU, memory, disk write, net recv) | Each produces exactly one episode with the documented unit and threshold (`%`, `%`, bytes/s, bytes/s); no episode below threshold; no real system load or memory exhaustion is used (D-028) |

### 2.6 API contract — `T-API`

| ID | Case | Expected |
|---|---|---|
| T-API-01 | `/health` on a healthy fixture | `status: ok`; all documented keys present including `thresholds`; `last_sample_age_ms` numeric |
| T-API-02 | `/samples/latest` with a seeded DB | Field-for-field match with the `Sample` schema; `mem_percent` equals the formula from the seeded bytes |
| T-API-03 | `/samples/latest` on an empty DB | `404` with the error envelope and message "no samples recorded yet" |
| T-API-04 | `null` semantics | For a seeded row with `disk_read_bps = NULL`, the response contains `"disk_read_bps": null` (key present) and `"disk_space_percent"` correctly derived or `null` |
| T-API-05 | Bucketing | 24 h request returns ≤ 1200 points; `bucket_applied_ms` ≥ `interval_ms`; `point_count` matches length (P-10) |
| T-API-06 | Degradation | Collector stopped beyond 3 intervals → `status: stalled`; `write_errors > 0` → `degraded`; `unsupported` metric → still `ok` with a warning |
| T-API-07 | Events filters | `status` (`open` / `closed` / `all`), `metric`, `rule`, and `limit` clamp behave as documented; ordering is newest-first |
| T-API-08 | Invalid parameters | `from >= to` → `400 invalid_range`; `metric=bogus` → `400/422 invalid_parameter`; unknown event id → `404`; no response is a 500 |
| T-API-09 | Contract vs. OpenAPI | `/openapi.json` contains all documented paths; required fields of `Sample` and `Event` are present; response headers include JSON content type |
| T-API-10 | Bounds | `limit=5000` clamps to 1000; unknown query parameter is ignored (not an error); `to` in the future is clamped |
| T-API-11 | Static assets | `/` serves HTML; `/static/app.js` and vendor Chart.js return 200; `index.html` has no `http://`/`https://` asset references |
| T-API-12 | Empty range | `200` with `points: []`, `point_count: 0`; `retention_limited` true only when `from` predates the cutoff |
| T-API-13 | `serve`-mode health | `collector.state: stopped`, `run_id: null`, all counters `0`, and `status` is `ok`/`degraded` but **never** `stalled` — an expected stop must not be reported as an alarm (API §4.1) |

### 2.7 Dashboard / UI — `T-UI`, `T-E2E`

| ID | Case | Expected |
|---|---|---|
| T-UI-01 | Initial load | Skeleton/"loading" state, then tiles and four charts; no console errors |
| T-UI-02 | Collecting state | Empty DB → "collecting…" text in tiles, not `0 %` |
| T-UI-03 | Metric unavailable | `availability.disk_io = unsupported` → disk chart shows "unavailable" + reason; other charts normal (AC-08) |
| T-UI-04 | Stalled collector | Collector stopped → amber status dot, "no sample for N s", last data retained |
| T-UI-05 | Storage degraded | `storage.writable = false` → red banner; history still readable |
| T-UI-06 | Empty range | Window with no rows → "no data in this range", not a zero line |
| T-UI-07 | Disconnected | Server killed → disconnected state, backoff notice; restart → automatic recovery |
| T-UI-08 | Anomaly rendering | Open CPU episode → banner text with severity word, band on CPU chart, list row with same id |
| T-UI-09 | Gap rendering | Gap rows produce a break in the line (`spanGaps: false`), not a bridging line |
| T-UI-10 | Window + refresh controls | Selecting 1 h reloads all charts and the list; refresh selector changes cadence; 24 h enforces its 5 s floor |
| T-UI-11 | Units | Tiles show GiB/percent/MiB/s while the API returns bytes/percent/bytes-per-second |
| T-UI-12 | Accessibility basics | Tab reaches all controls; each canvas has an `aria-label` and a text summary element |
| T-UI-13 | Collector stopped (`resmon serve`) | Grey status dot and "collector not running — showing stored history"; no amber/red alarm styling and no banner; window switching still loads history |
| T-E2E-01 | Offline operation | With networking disabled (adapter off), the dashboard still loads and updates from localhost; no external requests (NFR-10) |
| T-E2E-02 | Freshness | At the defaults (5 s sampling, 5 s refresh) the newest displayed point is ≤ 7.5 s old at p95 over 5 min, i.e. ≤ 1.5 × max(refresh, interval); repeat at a 1 s interval (NFR-03, AC-03) |
| T-E2E-03 | History survives restart | Stop app, restart, select 1 h → rows written before the restart are displayed (AC-04) |
| T-E2E-04 | Idle resource cost | App running but idle: total process CPU ≤ 2 % of one core on the reference machine (collector + server) |
| T-E2E-05 | Multiple tabs | Two tabs polling simultaneously cause no errors and no duplicate collection |

### 2.8 Performance, startup, robustness — `T-PERF`, `T-START`, `T-ROB`, `T-SETUP`

| ID | Case | Expected |
|---|---|---|
| T-PERF-01 | Collector overhead in `collect` mode at the 5 s default and at 1 s | Mean cycle CPU ≤ 1.0 % of one core at both intervals (NFR-01); both values recorded |
| T-PERF-02 | API latency, 1 h window at 1 s (3600 rows; 720 at the default), 20 requests | p95 ≤ 150 ms (NFR-04) |
| T-PERF-03 | Client update cost | Main-thread update < 30 ms for 1200 points on the reference machine |
| T-START-01 | First sample after start | Available within one interval + 1 s (≈6 s at the default, ≤3 s at 1 s) (NFR-05) |
| T-ROB-01 | Inject a psutil exception for one metric | Sample still stored; other metrics correct; loop continues; log rate-limited (NFR-07) |
| T-SETUP-01 | Clean-environment setup following `README.md` | Works in ≤ 10 min; no missing step (AC-10) |
| T-ROB-02 | Database file locked by another process | `busy_timeout` honoured; on failure the sample is skipped and counted; app does not crash (E-07) |
| T-ROB-03 | Disk full simulation (small temp volume or quota) | App stops collection with a clear health state; API stays responsive for history reads (E-06) |
| T-ROB-04 | Two instances | Second instance refuses to start the collector with a clear message (E-09, A-06) |

### 2.9 Platform — `T-PLAT`

| ID | Case | Expected |
|---|---|---|
| T-PLAT-01 | Windows 11 acceptance run | All metrics populate; identifiers match L-03/L-04 notes |
| T-PLAT-02 | macOS (or simulated `NotImplementedError`) | Disk I/O `unsupported`, disk space and others work, UI shows the state (AC-08) |
| T-PLAT-03 | Linux (best effort) | CPU/RAM/disk/net populate from `/proc` backends; no code change required |

Simulating macOS on Windows is explicitly allowed for T-PLAT-02: the fake source raises `NotImplementedError`
for `disk_io_counters`, which is the same code path a real Mac takes.

### 2.10 Optional-feature cases (run only if the feature is implemented)

These are gated: the core project must pass without them (D-027, D-029). If the feature is not built, the row
stays `not implemented` in `README.md` and no result is recorded.

| ID | Case | Expected |
|---|---|---|
| T-PROC-01 | OE-01: process list where one process raises `AccessDenied` and another exits mid-enumeration | Inaccessible and vanished processes are skipped, the list is still returned, the sampler is unaffected, and no elevation is requested (L-08, D-027) |
| T-EXP-01 | OE-02: CSV export of a bounded range | Headers include timestamp, metric, value and unit; timestamps are ISO-8601 UTC agreeing with `ts_ms`; `null` becomes a consistent empty field; an empty range yields a header-only file; `from >= to` is rejected; the collector keeps sampling during the export (D-029) |

---

## 3. Test design details worth stating

### 3.1 Deterministic timing

The runner reads time through an injected clock object. Tests advance it explicitly:

```python
clock.advance_ms(1000)
runner.tick_once()          # no sleeping
```

Tests that would need "one minute of data" build the ticks they need — 60 at a 1 s interval, 12 at the 5 s
default — and never wait.

### 3.2 Synthetic load (manual/system tests)

`scripts/generate_load.py` supports:

| Flag | Effect | Used by |
|---|---|---|
| `--cpu <percent> --seconds N` | Spawns worker threads spinning for the target share, then stops | T-ANOM-01/02, demo |
| `--memory <MiB> --seconds N` | Allocates and touches memory, then releases | T-ANOM-01 |
| `--disk <MiB> --seconds N` | Writes a temporary file with fsync cadence | T-ACC-01, T-ANOM-01 |
| `net --mib M --seconds N [--via testnet\|loopback]` | Network transfer (TEST-NET-1 UDP default on Windows) | T-ACC-02 |

It must clean up its temporary files and exit non-zero on unexpected failure, so a CI-style script can rely on
it. It is **not** shipped as part of the application package.

### 3.3 What cannot be tested automatically

| Behavior | Reason | Handling |
|---|---|---|
| Sleep/hibernate gap | Requires suspending the machine | Manual procedure in §5; the code path is unit-tested with a fake clock (T-RATE-04) |
| Real macOS disk limitation | Hardware/platform availability | Simulated `NotImplementedError` (T-PLAT-02) plus documentation |
| Visual layout quality | Subjective | Screenshots in the report; structural assertions in T-UI-* |
| Long-term retention (7 days) | Time | Pruning tested with synthetic old timestamps (T-DB-05); growth extrapolated (T-DB-04) |
| Threshold tuning for "normal use" | Depends on the user's workload | Calibration procedure (`ANOMALY_DETECTION.md` §9), recorded results |

Stating these explicitly prevents the false impression that the suite proves everything.

### 3.4 Manual procedures

**Suspend/resume gap (T-COL-03, AC-07)**

1. Start `resmon run`; confirm rows are arriving.
2. Close the laptop lid for ~2 minutes (or use sleep).
3. Wake it; query `/api/v1/samples?from=<before-sleep>&to=<now>`.
4. Expect: first row after wake has `is_gap: true`, `disk_read_bps: null`, `net_recv_bps: null`; the chart
   shows a break, no spike; any open episode closed with `collector_gap`.

**Hard kill (T-DB-03, AC-06)**

1. Start `resmon run`; wait 30 s.
2. `taskkill /F /PID <pid>` (or kill -9).
3. Reopen: `resmon db check`, then `resmon db stats`.
4. Expect: `quick_check ok`; last rows present; next start closes the run with `shutdown_unknown`.

**Freshness (T-E2E-02)**

1. Run with 1 s refresh and the 5 m window.
2. In DevTools, record the network timings for 60 ticks.
3. Compute p95 of `(client receive time − latest sample ts_ms)`; expect ≤ 1500 ms.

---

## 4. Coverage targets and rationale

| Area | Target | Why |
|---|---|---|
| `collector/rates.py` | 100 % branches | Every guard is a correctness rule (RC-04…RC-09) |
| `collector/metrics.py` | ≥ 90 % | Failure paths matter as much as the happy path |
| `anomaly/` | ≥ 90 % | State machine transitions are the feature |
| `storage/` | ≥ 80 % | SQL paths are exercised through the repository |
| `api/` | ≥ 80 % | Contract cases cover all documented endpoints |
| Dashboard JS | Not numerically gated | Verified by T-UI/T-E2E; a JS test runner would add a toolchain the project deliberately avoids |

Overall numeric gate: **≥ 70 %** on core modules (NFR-12). Coverage is a floor, not evidence of quality:
`T-ACC`, `T-E2E`, and `T-PERF` are what prove the tool is right.

---

## 5. Environment and prerequisites

| Item | Value |
|---|---|
| Python | 3.11–3.13 (acceptance run on 3.13.5) |
| OS | Windows 11 (acceptance), Linux (best effort), macOS (degraded disk I/O) |
| Commands | Git Bash on Windows; POSIX shell on Linux/macOS |
| Network | Not required at runtime; loopback only |
| Elevation | Not required |
| Cleanup | Tests use `tmp_path`; the manual procedures may leave `data/` and `logs/` — documented, not committed |

Test execution is serial by default. Parallel execution (`pytest-xdist`) is not configured: the suite is small,
and shared-file tests would need extra isolation for no real gain.

---

## 6. Results log

Filled in during Phases 1–7. Format: one row per case, with the evidence location. "—" means not run yet.

| Case | Phase | Result | Evidence (command / test / screenshot) | Notes |
|---|---|---|---|---|
| T-MET-01…05 | 1 | Pass | `tests/test_metrics.py` (capture: ok / unsupported / access_denied / error), `test_kernel_and_calibrate.py::test_real_source_reports_kernel_group` | `unsupported` and `access_denied` are distinct statuses |
| T-RATE-01…08 | 1 | Pass | `tests/test_rates.py` (first tick, gap, dt ≤ 0, counter reset, ceiling, non-finite), kernel-counter rates in `test_kernel_and_calibrate.py` | |
| T-COL-01…08 | 1–2 | Pass | `tests/test_collector.py` (rows per tick, monotonic `ts_ms`, run record, shutdown, restart gap row) | AC-07 across restarts added in v1.0 (D-034) |
| T-PERM-01 | 1 | Pass | Every run in `docs/evidence/measurements.md` was made from a **non-elevated** shell (`IsUserAnAdmin() == False`); all metric groups `ok`, process table read | |
| T-ACC-01 | 1–3 | Pass | `docs/evidence/measurements.md`: 512 MiB written + fsync → 512.3 MiB integrated (+0.1 %) | Background writes subtracted using the median of the preceding 9 s |
| T-ACC-02 | 1–3 | Pass (sent) / not verifiable (received) | `docs/evidence/measurements.md`: 200.0 MiB UDP to TEST-NET-1 → 206.1 MiB vs. 206.0 MiB on the wire (+0.0 %) | Loopback is invisible on Windows 11 (L-04 corrected, D-033); received bytes need a second host |
| T-ACC-03 | 1–3 | Pass | `docs/evidence/measurements.md`: CPU 30 s average psutil 6.0 % vs. typeperf `% Processor Time` 6.1 % (Task Manager's `% Processor Utility` 3.7 %); available RAM 2.81 vs. 2.81 GiB | typeperf used as the scriptable stand-in for Task Manager (same counters) |
| T-DB-01…09 | 2 | Pass | `tests/test_storage.py`, `test_kernel_and_calibrate.py` (v2→v3 migration); T-DB-03 hard kill and T-DB-04 size in `docs/evidence/measurements.md` | |
| T-REPO-01…06 | 2 | Pass | `tests/test_storage.py` (bucketing, NULL stays NULL, overlap filters, guarded close, p95 nearest rank) | |
| T-ANOM-01…12 | 3 | Pass | `tests/test_anomaly.py` (20 deterministic sequences incl. "one injected overload → exactly one episode"), `test_collector.py::test_injected_cpu_overload_becomes_one_persisted_episode` | Live: 25 s all-core load → exactly one critical CPU episode |
| T-API-01…13 | 4 | Pass | `tests/test_api.py`, `tests/test_export.py`, `test_kernel_and_calibrate.py::test_cores_endpoint` | Error envelope, 404/503 paths, ≤ 1200 points, OpenAPI lists all endpoints |
| T-UI-01, 08, 09, 10, 11, 12 | 5 | Pass (manual) | Headless Edge screenshots during development; `docs/images/` | Live data, threshold lines, anomaly bands + banner, line breaks at gaps, window switching, binary units, `aria-label` on every canvas |
| T-UI-02, 03, 06, 13 | 5 | See `docs/evidence/ui-states.md` | Headless screenshots of each state | |
| T-UI-04, 05, 07 | 5 | Not run as a recorded case | — | 07 (disconnected → automatic recovery) is step 10–11 of `docs/DEMO.md`; 04/05 need a stalled/unwritable collector |
| T-E2E-01 | 5–7 | Pass (review) | `landing.html`/`docs.html`/`index.html` load only `/static/...`; Chart.js vendored | Swagger UI at `/api/docs` uses a CDN and is not part of the dashboard or documentation page |
| T-E2E-02 | 5–7 | Pass | `docs/evidence/measurements.md`: p95 age when a 5 s poller first sees a sample 4831 ms (18 polls) | target 7500 ms |
| T-E2E-03 | 5–7 | Pass | `docs/evidence/measurements.md` hard-kill case: rows before the kill are still present after restart (129 → 129) | |
| T-E2E-04 | 5–7 | Pass | `docs/evidence/measurements.md`: whole app 0.664 % of one core while polled | |
| T-E2E-05 | 5–7 | Pass (by design) | The collector is independent of HTTP clients; each request opens a read-only connection | |
| T-PERF-01 | 2/4/5 | Pass | `docs/evidence/measurements.md`: 0.182 % at 5 s, 0.572 % at 1 s (whole process CPU) | |
| T-PERF-02 | 2/4/5 | Pass | `docs/evidence/measurements.md`: `/samples` 1 h at 1 s p95 77.1 ms | |
| T-PERF-03 | 2/4/5 | Not run | — | Client-side timing not instrumented |
| T-START-01 | 4 | Pass | `docs/evidence/measurements.md`: 5.88 s at 5 s, 1.66 s at 1 s | |
| T-ROB-01 | 2–7 | Pass | `tests/test_robustness.py::test_failing_metric_does_not_stop_collection` | |
| T-ROB-02, 03 | 2–7 | Not run | — | Locked DB / disk full: write-error path exists (`write_errors`, health `degraded`) but no recorded case |
| T-ROB-04 | 2–7 | Pass | `tests/test_robustness.py` (refusal with exit code 3; stale run repaired) | Implemented in v1.0 with a correction to D-023 |
| T-SETUP-01 | 7 | Not run (pip install needs network; README steps exercised on this machine) | Fresh virtual environment, `pip install -r requirements.txt`, `resmon probe` | |
| T-PLAT-01 | 1/5 | Pass | Windows 11 26300, all groups `ok`; L-04 re-measured and corrected | |
| T-PLAT-02 | 1/5 | Pass (simulated) | `tests/test_metrics.py` `NotImplementedError` → `unsupported`; UI state in `docs/evidence/ui-states.md` | No macOS machine available |
| T-PLAT-03 | 1/5 | Not run | — | Linux not re-measured for v1.0 |
| T-PROC-01, T-EXP-01 | 6 | Pass | `tests/test_processes.py`, `tests/test_export.py` | |

**Recorded measurements (must be filled with real values, not plans):**

| Metric | Target | Measured | Date |
|---|---|---|---|
| Collector overhead (T-PERF-01) | ≤ 1.0 % of one core | 0.182 % at 5 s; 0.572 % at 1 s | 2026-11-04 |
| DB growth (T-DB-04) | < 40 MB at 7 days at the default; < 150 MB at 1 s | 218.3 B/row → 25.2 MiB at 5 s; 125.9 MiB at 1 s | 2026-11-04 |
| API p95, 1 h window (T-PERF-02) | ≤ 150 ms | 77.1 ms | 2026-11-04 |
| First sample (T-START-01) | ≤ one interval + 1 s (≈6 s at the default) | 5.88 s | 2026-11-04 |
| UI freshness p95 (T-E2E-02) | ≤ 1.5 × refresh | 4831 ms | 2026-11-04 |
| Idle app CPU (T-E2E-04) | ≤ 2 % of one core | 0.664 % | 2026-11-04 |

---

## 7. Acceptance criteria traceability

| AC (specification §8) | Cases |
|---|---|
| AC-01 rows at the configured interval, monotonic `ts_ms` | T-COL-01, T-COL-08, T-REPO-01 |
| AC-02 plausible/accurate values | T-ACC-01, T-ACC-02, T-ACC-03, T-MET-01…03 |
| AC-03 live charts update, freshness | T-E2E-02, T-UI-01 |
| AC-04 history survives restart | T-E2E-03, T-UI-10 |
| AC-05 one episode per sustained overload | T-ANOM-02, T-UI-08 |
| AC-06 kill/restart without loss or corruption | T-DB-03, T-DB-07 |
| AC-07 gap handling | T-RATE-04, T-COL-03 (manual suspend) |
| AC-08 macOS/degraded metric | T-MET-04, T-UI-03, T-PLAT-02 |
| AC-09 pruning, open episodes survive | T-DB-05 |
| AC-10 clean setup ≤ 10 min | T-SETUP-01 |
| AC-11 lint + tests + coverage | `ruff`, `pytest`, `--cov` at each gate |
| AC-12 documentation consistency | `IMPLEMENTATION_PLAN.md` §11 checklist |

---

## 8. Reporting a failed case

A failed case is reported with: case id, command, expected vs. observed, raw output, and one of three
resolutions — **fixed**, **documented limitation** (with the reason and the affected requirement), or
**deferred** (with the phase it will be addressed in). A test is never deleted, weakened, or marked skipped to
make a phase gate pass; if a failing behavior is acceptable, the *requirement* and this plan are changed
together and the change is recorded in `DECISIONS.md`.

This plan is also the evidence source for the course report's results section: every number quoted there must
appear in §6 with a date.
