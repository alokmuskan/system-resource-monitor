# Decision Log

| Field | Value |
|---|---|
| Document status | Living document (append-only for accepted decisions) |
| Version | 0.1.0 |
| Depends on | `PROJECT_SPECIFICATION.md` (master), all technical documents |
| Last updated | 2026-12-22 |

Format: ADR-lite. Each decision states the **context**, the **options considered**, the **decision**, the
**consequences** (including what it costs), and its **status**. A decision is only changed by adding a new
decision that supersedes it — never by editing history.

Status values: `Accepted` · `Pending` (chosen but not yet validated by implementation/calibration) ·
`Superseded by D-xxx` · `Deferred` (explicitly not decided).

---

## Index

| ID | Decision | Status |
|---|---|---|
| D-001 | Python 3.11–3.13 as the implementation language | Accepted |
| D-002 | psutil as the single metrics source | Accepted |
| D-003 | SQLite with WAL as the history store | Accepted |
| D-004 | HTTP polling instead of WebSocket/SSE | Accepted |
| D-005 | FastAPI + Uvicorn for the API | Accepted |
| D-006 | Vanilla JS + vendored Chart.js, no build step | Accepted |
| D-007 | TOML config via `tomllib`, with documented precedence | Accepted |
| D-008 | One process: collector thread + Uvicorn, split modes optional | Accepted |
| D-009 | Single wide `samples` table, no rollup tables | Accepted |
| D-010 | Query-time bucketing with a 1200-point cap | Accepted |
| D-011 | Deterministic threshold + z-score detection, no ML | Accepted |
| D-012 | Episode model with asymmetric hysteresis, no merging | Accepted |
| D-013 | Units: bytes / bytes-per-second stored, binary display, epoch-ms UTC | Accepted |
| D-014 | Threshold defaults and calibration procedure | Pending — `resmon calibrate` ready; record after a 30-min idle run on the demo machine |
| D-015 | Retention: 7 days samples, 90 days events/runs | Accepted |
| D-016 | Expose read-only thresholds in `/api/v1/health` | Accepted |
| D-017 | Disk-space amber/red levels are display-only | Accepted |
| D-018 | No ORM, no migration framework | Accepted |
| D-019 | Close orphan episodes at startup with `shutdown_unknown` | Accepted |
| D-020 | Documentation-first, spec-as-master workflow | Accepted |
| D-021 | Localhost-only, read-only API, no authentication | Accepted |
| D-022 | No z-score warmup indicator in the dashboard (v1) | Accepted |
| D-023 | Second-instance detection via the open `collector_runs` row | Accepted |
| D-024 | Clamp `ts_ms` when the wall clock regresses | Accepted |
| D-025 | macOS stays best-effort; no additional work (closes O-05) | Accepted |
| D-026 | Default sampling interval 5 s, 1 s supported for demonstrations (closes O-02) | Accepted |
| D-027 | Per-process attribution is optional, CPU and RSS only (closes O-01) | Accepted |
| D-028 | Verification scope: four static rules plus a CPU z-score, proved deterministically (closes O-03) | Accepted |
| D-029 | CSV export is a time-permitting enhancement (closes O-04) | Accepted |
| D-030 | MIT License (closes O-06) | Accepted (LICENSE added 2026-11-04) |
| D-031 | Kernel activity metrics and per-core CPU (schema v3); per-core stored as one byte per core | Accepted |
| D-032 | v1.0 scope extended beyond the two Phase 6 items, at the owner's request | Accepted |
| D-033 | Verify the network rate with UDP to TEST-NET-1; L-04 corrected (no loopback on Windows) | Accepted |
| D-034 | A restart after downtime > gap threshold writes a gap row | Accepted |
| D-035 | Windows process table read in one `NtQuerySystemInformation` call (OE-01) | Accepted |
| D-036 | v2 alert delivery: schema v4, separate dispatcher, suppression reasons, 4 total attempts | Accepted |

---

## D-001 — Python 3.11–3.13 as the implementation language

**Date.** 2026-10-25 · **Status.** Accepted

**Context.** A single student must deliver correct, cross-platform system metrics, durable history, and a
dashboard within one course timeline.

**Options.** Python; C/C++; Go; Node/TypeScript; Java; Rust.

**Decision.** Python, floor 3.11 (for stdlib `tomllib`), reference 3.13.5.

**Consequences.** (+) Fastest route to correct metrics; `psutil` maps directly to kernel counters; stdlib covers
storage, config, threading. (−) Higher memory footprint and less precise sub-second timing than C; the GIL
prevents parallel sampling, which is irrelevant because one sampling thread is used. Measured overhead targets
(NFR-01) exist so the cost is quantified rather than asserted.

**Related.** `TECH_STACK.md` §2.

---

## D-002 — psutil as the single metrics source

**Date.** 2026-10-25 · **Status.** Accepted

**Context.** Four metrics across Windows (primary), Linux, macOS. Per-OS counter APIs differ substantially.

**Options.** psutil; direct `/proc` parsing; `pywin32`/PDH; WMI; shelling out to `typeperf`/`wmic`.

**Decision.** psutil 7.x, with platform limitations documented (L-01…L-12) and verified on the reference
machine.

**Consequences.** (+) One API, cumulative counters that match the pedagogical model, no admin rights.
(−) macOS disk I/O unavailable; no per-process I/O; Windows reports physical drives rather than mount points.
These are handled as explicit degraded states, not hidden.

**Related.** `RESOURCE_COLLECTION.md`, specification §4.2.

---

## D-003 — SQLite with WAL as the history store

**Date.** 2026-10-25 · **Status.** Accepted

**Context.** ~17 280 rows/day at the 5 s default (86 400 at 1 s), single writer, several local readers,
zero-install requirement.

**Options.** SQLite; PostgreSQL; InfluxDB/TimescaleDB; CSV/JSON files; DuckDB/Parquet; in-memory only.

**Decision.** SQLite through stdlib `sqlite3`, `journal_mode=WAL`, `synchronous=NORMAL`, `busy_timeout=5000`.

**Consequences.** (+) No server, transactional, indexed ranges, backup = copy a file. (−) Single writer (accepted:
one collector); `synchronous=NORMAL` may lose the last transactions on power loss (documented trade-off).
Retention is application-enforced, not a database feature.

**Related.** `DATABASE_DESIGN.md` §4.

---

## D-004 — HTTP polling instead of WebSocket/SSE

**Date.** 2026-10-25 · **Status.** Accepted

**Context.** The dashboard must show live values at ~1 s granularity and load history for a chosen window.

**Options.** Polling; WebSocket; SSE; long polling.

**Decision.** Polling at the configured refresh interval (P-04), with server-side bucketing so each poll returns
a bounded series.

**Consequences.** (+) Stateless, resumable after sleep, one code path for live and history, testable with `curl`,
no per-client state. (−) Higher request count than push and slightly higher latency; at the default cadence this is
negligible on loopback. If sub-second updates are ever needed, an SSE endpoint can reuse the same serializer.

**Related.** `TECH_STACK.md` §6.3, `API_SPECIFICATION.md`, `DASHBOARD_SPECIFICATION.md` §4.

---

## D-005 — FastAPI + Uvicorn for the API

**Date.** 2026-10-25 · **Status.** Accepted

**Context.** Seven read-only endpoints, strong need for a documented contract and deterministic tests.

**Options.** FastAPI+Uvicorn; Flask; Django; stdlib `http.server`; gRPC.

**Decision.** FastAPI with Pydantic models and a single Uvicorn worker.

**Consequences.** (+) Generated OpenAPI document cross-checks this documentation; validation errors mapped to one
envelope; `TestClient` enables in-process tests. (−) Three dependencies and async concepts; blocking SQLite calls
run in handlers (deliberate at this scale, with `anyio.to_thread` as the documented escape hatch). One worker only,
because the collector lives in the process.

**Related.** `TECH_STACK.md` §5, `API_SPECIFICATION.md`.

---

## D-006 — Vanilla JS + vendored Chart.js, no build step

**Date.** 2026-10-25 · **Status.** Accepted

**Context.** Four live charts, four KPI tiles, event list; must work offline; must be explainable in a viva.

**Options.** Vanilla + Chart.js; React/Vue + bundler; Streamlit; Plotly Dash; Grafana; matplotlib; hand-drawn SVG.

**Decision.** Static HTML/CSS/ES modules, Chart.js 4 pinned and committed under
`resmon/api/static/vendor/`.

**Consequences.** (+) No Node toolchain, offline by construction, source readable as served. (−) More manual DOM
code; no component model; UI tests are structural/E2E rather than unit-tested JS.

**Related.** `TECH_STACK.md` §6, `DASHBOARD_SPECIFICATION.md`.

---

## D-007 — TOML config via `tomllib`, with documented precedence

**Date.** 2026-10-25 · **Status.** Accepted

**Context.** ~30 parameters; users must be able to see and change thresholds; the app must not rewrite config.

**Options.** TOML; YAML; JSON; `.env`; CLI-only.

**Decision.** `config.toml` read with stdlib `tomllib`; precedence CLI > env > file > default; only four env
overrides (`RESMON_DB_PATH`, `RESMON_HOST`, `RESMON_PORT`, `RESMON_LOG_LEVEL`).

**Consequences.** (+) No dependency, comments allowed, typed values, one obvious place to look. (−) TOML is
read-only in stdlib, so the app cannot generate or edit config — acceptable, since it never should.

**Related.** `TECH_STACK.md` §7, `DEPLOYMENT.md` §3.

---

## D-008 — One process: collector thread + Uvicorn, split modes optional

**Date.** 2026-10-25 · **Status.** Accepted

**Context.** Two responsibilities (sampling, serving) that could be separate processes or services.

**Options.** Single process with a thread; two processes sharing SQLite; broker + workers; cron sampling.

**Decision.** One process by default (`resmon run`), with `collect` and `serve` available for debugging and
overhead measurement.

**Consequences.** (+) One command, one log, one shutdown path; the thread boundary is the only concurrency the
report must explain. (−) A server crash stops collection; restarting the API requires stopping the collector.
Documented and accepted for a single-user demo.

**Related.** `SYSTEM_ARCHITECTURE.md` §4/§7, `TECH_STACK.md` §11.

---

## D-009 — Single wide `samples` table, no rollup tables

**Date.** 2026-10-25 · **Status.** Accepted

**Context.** All four metric groups share one timeline; every chart shows them together.

**Options.** Wide table; per-metric tables; EAV; raw + materialized rollups.

**Decision.** One wide table, one row per sample, one insert per tick. Percentages for memory/disk space are not
stored.

**Consequences.** (+) One insert, one query, no joins on the hot path, every row self-describing for export.
(−) Adding a metric means a schema migration (`ALTER TABLE … ADD COLUMN`), which is additive and safe. Rollups
would reduce query cost that is already negligible (720 rows/hour at the default, 3600 at 1 s).

**Related.** `DATABASE_DESIGN.md` §1/§3.

---

## D-010 — Query-time bucketing with a 1200-point cap

**Date.** 2026-10-25 · **Status.** Accepted

**Context.** A 24 h window is 17 280 points at the 5 s default and 86 400 at 1 s — too many to draw or transfer.

**Options.** Server-side `GROUP BY` bucketing; materialized rollup tables; client-side decimation; Chart.js
built-in decimation.

**Decision.** Bucket in SQL by integer division on `ts_ms`; raise the bucket so points ≤ 1200 (P-10); report
`bucket_applied_ms`; averages ignore `NULL`; propagate `any_gap`.

**Consequences.** (+) No background aggregation job, correct `NULL` handling, bounded payloads and memory.
(−) Each request rescans the range (cheap at this scale); a `GROUP BY` over 86 400 rows (1 s interval) costs
milliseconds but is measurable — a revisit point if retention were extended far beyond 7 days.

**Related.** `DATABASE_DESIGN.md` §6.3, `API_SPECIFICATION.md` §4.4.

---

## D-011 — Deterministic threshold + z-score detection, no ML

**Date.** 2026-10-25 · **Status.** Accepted

**Context.** FR-10 requires identifying abnormal resource consumption with start/end/peak, and the report must
justify each finding.

**Options.** Static thresholds only; z-score only; hybrid; supervised/unsupervised ML; fixed-band rules.

**Decision.** Hybrid: sustained static thresholds plus a rolling z-score (300 samples, k=3, meaningful-value
floor), with 3-sample trigger and 5-sample clear hysteresis.

**Consequences.** (+) Deterministic, testable, explainable with a unit; both families cover each other's blind
spots. (−) Requires calibration per machine; no seasonality; false positives on legitimate bursts are expected and
treated as tuning, not failure. ML was rejected for lack of labelled data and explainability.

**Related.** `ANOMALY_DETECTION.md` §1/§6.

---

## D-012 — Episode model with asymmetric hysteresis, no merging

**Date.** 2026-10-25 · **Status.** Accepted

**Context.** A naive `if value > threshold` produces dozens of events per minute on a noisy metric.

**Options.** One row per breach; sliding-window aggregation; episodes with trigger/clear debounce; merge close
episodes into incidents.

**Decision.** Episodes with 3-sample trigger, 5-sample clear, clear margins (5 points / 20 %), `ended_at_ms` = last
abnormal sample. Close-then-retrigger creates a new episode.

**Consequences.** (+) Stable, auditable incidents; `peak_value` is meaningful. (−) A load that dips for 6 s splits
into two episodes; merging was rejected as extra semantics with no requirement, and the demo reports episodes, not
"incidents".

**Related.** `ANOMALY_DETECTION.md` §3/§4.

---

## D-013 — Units: bytes / bytes-per-second stored, binary display, epoch-ms UTC

**Date.** 2026-10-25 · **Status.** Accepted

**Context.** Unit drift (MB vs MiB, stored percentages vs derived) is the most common way for such projects to
display contradictory numbers.

**Options.** Store percentages; store decimal MB; store ISO strings; use local timestamps.

**Decision.** Store bytes, bytes/s, percent only for CPU; epoch milliseconds UTC; display binary units
(KiB/MiB/GiB); derive `mem_percent` and `disk_space_percent` server-side from stored bytes.

**Consequences.** (+) One formula per quantity, no rounding drift, timezone-free storage, CSV-safe. (−) Every
consumer must handle `null` for missing values, and the UI must not confuse "unavailable" with 0.

**Related.** specification §7, `RESOURCE_COLLECTION.md` §2.

---

## D-014 — Threshold defaults and calibration procedure

**Date.** 2026-10-25 · **Status.** **Pending** — defaults accepted provisionally, calibrated in Phase 3

**Context.** Default thresholds (CPU 85 %, RAM 90 %, disk 20 MiB/s, network 5 MiB/s) are generic; the acceptance
machine is a 12-logical-core laptop whose idle network traffic and disk bursts are unknown.

**Options.** Ship generic defaults; ship nothing until measured; derive automatically from a baseline.

**Decision.** Ship the P-12…P-17 defaults, then calibrate with `scripts/generate_load.py` per
`ANOMALY_DETECTION.md` §9 and record the final values here before the demo (closes O-03). Automatic derivation is
deferred: it would make behavior depend on startup conditions, which is harder to explain.

**Consequences.** Until calibration runs, "no anomalies on an idle machine" is not evidence of a working detector.
The load generator therefore is a completion criterion of Phase 3, not a demo nicety.

**Update 2026-11-04.** Step 7 is now a command: `resmon calibrate --window 30m` computes p50/p95/p99/max per
metric over a window of normal use, suggests limits (percent: p99 + 5 points, capped at 99; rates: 2 × p99
rounded to 1/2/2.5/5 × 10ⁿ MiB/s; never below the default), and **replays the window through the real
detector** to show how many episodes the current and the suggested limits would have raised. On the
development laptop RAM idles at 84–95 %, so the 90 % default raises memory episodes during normal use — the
reason this record must be filled from an idle run on the demo machine, not guessed.

**Calibration record (fill in from `resmon calibrate` after a 30-min idle run):**

| Metric | Default | Calibrated | Basis |
|---|---|---|---|
| CPU | 85 % | — | — |
| Memory | 90 % | — | — |
| Disk read / write | 20 MiB/s | — | — |
| Network sent / recv | 5 MiB/s | — | — |

**Related.** `ANOMALY_DETECTION.md` §9, O-03.

---

## D-015 — Retention: 7 days samples, 90 days events/runs

**Date.** 2026-10-25 · **Status.** Accepted

**Context.** NFR-06 bounds storage; the report needs at most a few days of history; a course project runs on one
laptop.

**Options.** Keep everything; 24 h; 7 days; 30 days.

**Decision.** 7 days raw samples (≈ 17 MB at the 5 s default, ≈ 85 MB at 1 s — estimates), 90 days for events
and runs, prune hourly and at startup; open episodes never pruned; retention 0 disables pruning.

**Consequences.** (+) Bounded storage with room for a multi-day report dataset. (−) A demo might want older data;
export or a longer retention setting (costing disk) is the answer, and this is the reason O-02 remains open until
the report's requirements are known.

**Related.** specification §7.2, `DATABASE_DESIGN.md` §7.

---

## D-016 — Expose read-only thresholds in `/api/v1/health`

**Date.** 2026-10-25 · **Status.** Accepted

**Context.** The dashboard's empty-state line should state which thresholds are in force, but thresholds were not
part of any endpoint; hardcoding them in JS would duplicate configuration.

**Options.** Hardcode in JS; add a `/config` endpoint; add `thresholds` to `/health`.

**Decision.** Add a read-only `thresholds` object to `/health`.

**Consequences.** (+) One place for calibrated values; no writable config API; the UI stays honest. (−) A slightly
larger health payload; the field must be kept consistent with `config.toml` by construction (it serializes the live
rule set).

**Related.** `API_SPECIFICATION.md` §4.1, `DASHBOARD_SPECIFICATION.md` §3.5.

---

## D-017 — Disk-space amber/red levels are display-only

**Date.** 2026-10-25 · **Status.** Accepted

**Context.** Disk space is shown as a KPI; users expect it to visually warn.

**Options.** Make it an anomaly metric; make the visual levels configurable; fixed display thresholds.

**Decision.** Fixed display affordances (amber ≥ 85 %, red ≥ 95 %) that never create events and are not part of
the rule set.

**Consequences.** (+) Avoids inventing a capacity-alert subsystem and keeps `anomaly_events.metric` limited to the
six rate/percent metrics. (−) A nearly full disk does not appear in the events list; this is documented as a
non-goal, not a bug.

**Related.** `DASHBOARD_SPECIFICATION.md` §3.2; see the resolved-items table at the end of this document.

---

## D-018 — No ORM, no migration framework

**Date.** 2026-10-25 · **Status.** Accepted

**Context.** Three tables, hand-written SQL, forward-only schema evolution.

**Options.** SQLAlchemy + Alembic; plain `sqlite3` + `user_version`; raw SQL with ad-hoc scripts.

**Decision.** A thin repository module with parameterised SQL and ordered migration functions keyed on
`PRAGMA user_version`.

**Consequences.** (+) The SQL is visible and explainable; no dependencies; no configuration layer. (−) Manual
migration code (small: additive `ALTER TABLE`); no autogenerated diffing. Accepted because the schema is tiny and
the report benefits from readable queries.

**Related.** `DATABASE_DESIGN.md` §9.

---

## D-019 — Close orphan episodes at startup with `shutdown_unknown`

**Date.** 2026-10-25 · **Status.** Accepted

**Context.** An episode can be open when the process is killed; the tool cannot know what happened during the
downtime.

**Options.** Reopen and continue the episode; close at the last known sample; leave it open.

**Decision.** On startup, close every open episode with `ended_at_ms = MAX(samples.ts_ms)` and
`end_reason = 'shutdown_unknown'`; start fresh with windows seeded from history.

**Consequences.** (+) No fabricated continuity, no duplicate open rows, deterministic reports. (−) A genuine
incident that spanned a restart appears as two episodes; accepted and documented rather than silently joined.

**Related.** `ANOMALY_DETECTION.md` §7, FR-21, E-10.

---

## D-020 — Documentation-first, spec-as-master workflow

**Date.** 2026-10-25 · **Status.** Accepted

**Context.** The project phases produce many documents that can drift from the code and from each other.

**Options.** Document after implementing; document every detail up front; document the decisions and contracts up
front, then keep them in sync at each phase gate.

**Decision.** `PROJECT_SPECIFICATION.md` is the master; other documents must agree with it; changes flow
spec → implementation → affected documents → `DECISIONS.md` → `CHANGELOG.md`; phase gates include a consistency
check (`IMPLEMENTATION_PLAN.md` §11).

**Consequences.** (+) No silent assumptions, testable acceptance criteria, a report skeleton that is already
written. (−) Documentation effort is front-loaded and must be maintained; a behavior change costs up to five
edits. Accepted as the point of this exercise.

**Related.** `PROJECT_SPECIFICATION.md` preamble, `IMPLEMENTATION_PLAN.md` §1.2.

---

## D-021 — Localhost-only, read-only API, no authentication

**Date.** 2026-10-25 · **Status.** Accepted

**Context.** The tool exposes machine telemetry; adding auth/TLS/multi-user would be a large scope increase.

**Options.** No auth on loopback; token auth; full user accounts; mTLS.

**Decision.** Bind `127.0.0.1` by default, `GET`-only API, no authentication, no CORS; remote access is documented
as an SSH tunnel rather than an exposed port.

**Consequences.** (+) Minimal code and no secret management; the demo works offline. (−) Not safe to expose on a
network; not multi-user. Documented in `DEPLOYMENT.md` §7 and specification §3.2 as an explicit limitation.

**Related.** `API_SPECIFICATION.md` §1, `SYSTEM_ARCHITECTURE.md` §9.

---

## D-022 — No z-score warmup indicator in the dashboard (v1)

**Date.** 2026-10-25 · **Status.** Accepted

**Context.** `ANOMALY_DETECTION.md` §6.1 claimed the UI shows "warming up (n/300)" while the dashboard marked it
optional and `/api/v1/health` had no field for it. The fill level lives in detector memory; the API reads the
database only, and in `serve` mode there is no detector at all.

**Options.** Add a warmup field to `/health` fed from collector memory; derive a count from stored samples; show
nothing in v1.

**Decision.** Show nothing in v1. The claim is removed from `ANOMALY_DETECTION.md`; `resmon db stats` reports how
many samples exist per metric, which is what calibration needs.

**Consequences.** (+) No endpoint that lies in `serve` mode and no new API surface for a cosmetic gain. (−) A
quiet first minute is not explained in the UI; a viewer may briefly think the detector is dead. Adding it later
requires an in-process probe plus a null-valued fallback in `serve` mode.

**Related.** `ANOMALY_DETECTION.md` §6.1, `DASHBOARD_SPECIFICATION.md` §5/§11.

---

## D-023 — Second-instance detection via the open `collector_runs` row

**Date.** 2026-10-25 · **Status.** Accepted

**Context.** E-09 and A-06 promise that a second instance refuses to start the collector, but no mechanism was
specified, leaving implementation to guess. Two collectors on one database would double the sampling and race on
the partial unique index.

**Options.** An OS-level file lock (`msvcrt.locking`/`fcntl.flock`, platform-specific); holding an exclusive
SQLite transaction for the process lifetime (blocks all writes, including pruning); probing whether the HTTP port
is bound (only meaningful in `run` mode); an open-run row with a freshness test.

**Decision.** At startup, *after* repairing orphan rows, the collector looks for another `collector_runs` row that
is still open **and** whose newest sample is within 3 × interval. If one exists it exits with code 3 and a message
naming the running instance. `serve` mode is exempt (it writes nothing).

**Consequences.** (+) Cross-platform, no new dependency, reuses data the schema already stores, and a run left open
by a killed process cannot block startup (repair closes it first, and a stale row fails the freshness test). (−) A
simultaneous cold start can race through the check; both processes may sample until the next start. Accepted as a
single-user tool, and documented in E-09 rather than papered over.

**Implemented 2026-11-04, with one correction.** As written, the check ran *after* orphan repair — but repair
closes every open run, so a live instance would already have been "repaired" and could never be detected. The
code checks **before** repair: an open run whose newest sample is within 3 × max(its interval, ours) makes the
collector exit with code 3 and a message naming the run and host; otherwise repair proceeds. A killed
collector therefore blocks a restart for at most 3 × interval. Tests: `tests/test_robustness.py`.

**Related.** E-09, A-06, `DATABASE_DESIGN.md` §5.4, T-ROB-04.

---

## D-024 — Clamp `ts_ms` when the wall clock regresses

**Date.** 2026-10-25 · **Status.** Accepted

**Context.** AC-01 requires monotonically increasing `ts_ms`; the column is the primary key and the live query is
`ORDER BY ts_ms DESC LIMIT 1`. A manual clock change, VM resume, or NTP step moves the wall clock backwards.
Dedup only covered identical timestamps, not regression.

**Options.** Store the regressed timestamp and accept out-of-order rows (breaks the PK and freezes `latest` on an
older row); skip samples until the clock catches up (loses hours of data silently); clamp to the last timestamp
plus one.

**Decision.** Clamp: `ts_ms = last_stored_ts_ms + 1`, and log `clock_regression` with the measured step size.
Rates are unaffected because they use `time.monotonic_ns()` (RC-05).

**Consequences.** (+) The timeline stays monotonic, no PK collision, the dashboard keeps advancing. (−) During the
skew the stored timestamps are shifted by at most the step size, so a 5-minute regression labels 5 minutes of
samples up to 5 minutes late. The distortion is bounded, logged, and the alternative is worse; it is stated in the
report rather than hidden.

**Related.** `PROJECT_SPECIFICATION.md` §7.1, E-19, RC-05, T-COL-08.

---

## D-025 — macOS stays best-effort; no additional work (closes O-05)

**Date.** 2026-10-25 · **Status.** Accepted

**Context.** O-05 asked whether macOS support is actually needed for the demo or whether Windows-only is
acceptable. The design already requires an honest degraded state (FR-16) regardless of platform.

**Options.** Diligence: build and test on macOS (needs hardware); drop macOS from the matrix entirely; keep it
best-effort with the documented degraded disk path.

**Decision.** Windows 10/11 is the acceptance platform; Linux is supported through the same code path; macOS
remains best-effort with CPU/RAM/network working and disk I/O reported `unsupported`. No macOS-specific work is
scheduled and no macOS acceptance run is planned.

**Consequences.** (+) No scope increase and no unverifiable claims. (−) macOS support is documented, not proven;
AC-08/T-PLAT-02 are satisfied by the simulated `NotImplementedError`, which exercises the same code path but not a
real Mac. Risk R-09 states this.

**Related.** O-05, `PROJECT_SPECIFICATION.md` §4.1, L-06, `TESTING_PLAN.md` T-PLAT-02.

---

## D-026 — Default sampling interval 5 s, 1 s supported for demonstrations (closes O-02)

**Date.** 2026-10-25 · **Status.** Accepted

**Context.** The earlier draft defaulted to a 1 s interval. At 1 s the database grows ~12 MB/day and the collector
runs 86 400 cycles/day; the dashboard cannot usefully refresh faster than data arrives, and the course demo does
not need sub-second resolution. O-02 asked whether 7 days at 1 Hz was the right operating point.

**Options.** Keep 1 s as the default; make 5 s the default with 1 s available; go coarser (10 s).

**Decision.** **5 s default** (`collector.interval_ms = 5000`), with **1 s supported** for controlled
demonstrations and benchmarks; 7-day retention unchanged; timestamps stored in UTC and displayed locally.

**Consequences.** Every time-derived value scales with the interval and all documents were updated together:

| Quantity | At the 5 s default | At 1 s |
|---|---|---|
| Samples/day | 17 280 | 86 400 |
| Growth at 7 days | ≈ 17 MB (NFR-06 bound 40 MB) | ≈ 85 MB (bound 150 MB) |
| Gap threshold (3 × interval) | 15 s | 3 s |
| Trigger / clear (3 / 5 samples) | 15 s / 25 s | 3 s / 5 s |
| Z-score window (300 samples) | 25 min (evaluates at 5 min) | 5 min (evaluates at 1 min) |
| First sample after start | ≈ 6 s (NFR-05) | ≈ 2 s |

(+) Five times less WAL churn, disk growth, and polling load for the same week of history; the dashboard polls at
most as fast as data arrives. (−) The detection timescale becomes coarser: a burst shorter than ~15 s cannot
produce an episode, and a 5 s restart is no longer long enough to be recorded as a gap. Both are documented
(ANOMALY §10, AC-07) and mitigated by running the demo at 1 s when short events are the subject.

**Related.** P-01, P-04, P-11, P-18…P-25, NFR-01/03/04/05/06, AC-01/03/07, specification §13, `ANOMALY_DETECTION.md` §10.

---

## D-027 — Per-process attribution is optional, CPU and RSS only (closes O-01)

**Date.** 2026-10-25 · **Status.** Accepted

**Context.** O-01 asked whether per-process attribution is required. It is the natural next question a viewer asks
("which process?"), but it is also the feature most likely to blow the schedule and the overhead budget.

**Options.** Make it a core requirement; optional with CPU/RSS only; optional including per-process disk/network
I/O.

**Decision.** **Optional enhancement (OE-01), Phase 6 only**, and only CPU and RSS — with share of total, a
cached snapshot (1 s TTL), **no administrator rights required by default**, and inaccessible or terminated
processes skipped rather than failing the sample. Per-process disk and network I/O are explicitly excluded: they
are not portable without ETW/eBPF (L-07) and would add Windows-specific code with no corresponding portability.

**Consequences.** (+) The core project is unaffected if the feature is never built, and the acceptance criterion
is simply that everything else works without it. (−) The v1 answer to "which process?" remains "not shown"; the
episode `detail` object is shaped so an attribution field can be added later without a schema change. Enumeration
cost is the main risk to NFR-01 and is why the snapshot is cached.

**Related.** OE-01, L-07, L-08, NFR-01, `SYSTEM_ARCHITECTURE.md` §9 (privacy), `IMPLEMENTATION_PLAN.md` Phase 6.

---

## D-028 — Verification scope: four static rules plus a CPU z-score, proved deterministically (closes O-03)

**Date.** 2026-10-25 · **Status.** Accepted

**Context.** O-03 asked what the demo must prove about "abnormal". Relying on naturally occurring overload would
make the result depend on the machine's mood, and forcing a real memory exhaustion or network disruption to
trigger an alert is both risky and unrepeatable.

**Options.** Demonstrate only what happens to occur; script real resource exhaustion; use thresholds for all four
metrics plus one statistical rule, verified with synthetic sequences.

**Decision.** Demonstrate and verify **all four static rules** — CPU %, memory %, disk throughput, network
throughput — with explicit units and configurable thresholds, plus a **CPU-only** rolling z-score with a
documented baseline, safe handling of near-zero σ, and a minimum-observation guard. Evidence comes from
**deterministic synthetic metric sequences**, not from real load; a live natural anomaly is explicitly not
required. Every alert must show metric, observed value, threshold or z-score, timestamp, and reason.

**Consequences.** (+) Repeatable, fast, CI-friendly, and safe — no need to exhaust the machine to test the
detector. (−) A live demo of a genuine anomaly is not evidence in itself; the load generator is used for
calibration and showmanship, and the report cites the deterministic tests. Disk/network z-score detection is not
required, though the rule implementation supports any metric.

**Related.** FR-10, FR-15, `ANOMALY_DETECTION.md` §2/§5/§6/§9, T-ANOM-02/04/12, R-02.

---

## D-029 — CSV export is a time-permitting enhancement (closes O-04)

**Date.** 2026-10-25 · **Status.** Accepted

**Context.** O-04 asked whether the deliverable needs CSV export for the course report.

**Options.** Require it; drop it; implement it only after the core path is green.

**Decision.** Optional (OE-02), Phase 6 at the earliest. If built: export a **user-selected bounded range** with
timestamp, metric name, value and unit per row; unavailable values handled consistently (empty field, never
`0`); invalid ranges rejected; and the export must not block the collector or the API while it runs.

**Consequences.** (+) The critical path loses nothing if it is skipped. (−) Until it exists the documented
workaround is a `sqlite3 … -csv` query (`DATABASE_DESIGN.md` §9.3). Export reuses the same range query as the
charts, so a CSV cannot disagree with a screenshot.

**Related.** OE-02, `DATABASE_DESIGN.md` §9.3, `IMPLEMENTATION_PLAN.md` Phase 6, T-EXP-01.

---

## D-030 — MIT License (closes O-06)

**Date.** 2026-10-25 · **Status.** Accepted

**Context.** O-06 asked which licence applies. The repository is intended to be publicly available on GitHub as a
course project.

**Options.** MIT; Apache-2.0; no licence; whatever the institution requires.

**Decision.** **MIT**, with the standard text in a root-level `LICENSE` file. The copyright year and holder must be
filled in **by the project owner** — this document does not invent a legal name. Third-party licences are
respected: psutil is BSD-3-Clause, Chart.js is MIT, and both are compatible; vendoring Chart.js keeps its licence
notice with it. If the institution specifies a different licence, that requirement takes precedence.

**Consequences.** (+) Simple, permissive, and compatible with the dependencies and with public hosting. (−) No
legal review has been performed and none is claimed; the `LICENSE` file cannot be generated correctly until the
owner supplies a name, so it is tracked as a Phase 0 deliverable rather than silently stubbed with a placeholder.

**Related.** O-06, `README.md` §License, `TECH_STACK.md` §9 (dependency policy), `IMPLEMENTATION_PLAN.md` Phase 0.

**Fulfilled 2026-11-04.** `LICENSE` added: MIT, "Copyright (c) 2026 Alok Raj and Ansh Shukla", names supplied
by the project owner.

---

## D-031 — Kernel activity metrics and per-core CPU (schema v3)

**Date.** 2026-11-04 · **Status.** Accepted

**Context.** The essential metrics (CPU %, RAM, disk, network) say *how much* is used, not *what the kernel is
doing*. For an Operating Systems course the scheduler and interrupt layer are the subject itself, and a single
CPU % hides how work is spread over cores.

**Decision.** Collect, per tick, `psutil.cpu_stats()` (context switches, interrupts, soft interrupts, system
calls — cumulative counters turned into events/s with the same five rate guards as bytes), the process count,
and `cpu_percent(percpu=True)`. Values psutil documents as "always 0" on a platform (soft interrupts on
Windows, system calls on Linux) are stored as `NULL`, never as 0 (§7 of the specification). Schema v3 adds
the columns with `ALTER TABLE`; older rows keep `NULL`. Per-core CPU is stored as **one unsigned byte per
logical CPU** (whole percent): the first implementation stored JSON text, and the measurement run showed it
pushed 7 days at the 1 s interval to 159 MiB, over NFR-06's 150 MiB; the byte form measures 126 MiB.

**Consequences.** (+) A kernel-activity chart and a per-core heatmap (Windows core parking and single-thread
hot spots are visible). (+) Collection cost +0.8 ms per tick. (−) Per-core resolution is 1 %; the heatmap
cannot show finer differences anyway. (−) A third schema version.

**Related.** NFR-06, `DATABASE_DESIGN.md`, `docs/evidence/measurements.md`, OE-03 (per-core CPU).

---

## D-032 — v1.0 scope extended beyond the two Phase 6 items

**Date.** 2026-11-04 · **Status.** Accepted

**Context.** `IMPLEMENTATION_PLAN.md` §8 limits Phase 6 to at most two optional items (OE-01 and OE-02 were
done). After the essential path passed, the project owner asked for further features "to make the project
stand out".

**Decision.** Add, each with its own tests: kernel activity metrics and the per-core heatmap (D-031; covers
OE-03), `resmon calibrate` (D-014), browser notifications for new anomalies (a local subset of OE-05: the
browser's Notification API, no outbound network, off by default), a light/dark theme toggle, threshold
reference lines on the charts, and a printable report layout. OE-04, OE-06 and OE-07 remain not implemented.

**Consequences.** (+) Every essential test and measurement was re-run after the additions and still passes. (−)
The "at most two" rule of the plan is knowingly exceeded; this entry is the record of why.

**Related.** `IMPLEMENTATION_PLAN.md` §8, `CHANGELOG.md` 1.0.0.

---

## D-033 — Network verification via TEST-NET-1; L-04 corrected

**Date.** 2026-11-04 · **Status.** Accepted

**Context.** L-04 stated (as "verified") that Windows counts loopback traffic, and the calibration and test
plans used a loopback transfer for the network accuracy check (T-ACC-02). Measured on Windows 11: 100 MiB of
loopback TCP added 0.01 MiB to `net_io_counters` — `Loopback Pseudo-Interface 1` is listed but not counted.

**Options.** Drop the network accuracy check; transfer to a real host (violates the offline demo, needs a second
machine); send to an address that leaves the adapter but reaches no host.

**Decision.** Send UDP datagrams to `192.0.2.1` (RFC 5737 TEST-NET-1, reserved for documentation): they leave
through the real adapter and are dropped by the first router. The expected count is the on-wire size
(payload + 42 header bytes per datagram). `generate_load.py net` uses this by default on Windows (loopback
elsewhere). Measured accuracy of `net_sent_bps`: +0.3 %. Received bytes need a second host and are recorded
as *not verifiable offline*, not as passed.

**Consequences.** (+) The network chart can be demonstrated and verified on Windows. (−) A test utility (not the
application) sends traffic onto the local network; it is bounded, documented, and opt-in by running the script.

**Related.** L-04, T-ACC-02, NFR-02, NFR-10 (applies to the application, which still sends nothing).

---

## D-034 — Restart after downtime writes a gap row

**Date.** 2026-11-04 · **Status.** Accepted

**Context.** AC-07 expects `is_gap = 1` after the collector was stopped longer than 3 × interval. `is_gap` was
derived only from the monotonic clock inside one run, so the first row after a restart had `NULL` rates (RC-04,
no spike) but `is_gap = 0`.

**Decision.** On the first tick of a run, if the previous stored sample is older than `gap_factor ×
interval_ms` (wall clock), the row is written with `is_gap = 1`. The detector then resets counters and the
z-score baseline exactly as after a suspend.

**Consequences.** (+) AC-07 holds across restarts; charts break the line at downtime. (−) A wall-clock jump at
startup could mark one extra gap row — harmless, and visible.

**Related.** AC-07, RC-04, RC-08, `ANOMALY_DETECTION.md` §6.2.

---

## D-035 — Windows process table in one kernel call (OE-01)

**Date.** 2026-11-04 · **Status.** Accepted

**Context.** psutil's per-process path on Windows falls back to a whole-table query for every process it cannot
open (services, other users). Measured: 375 processes cost ~1.5 s of CPU per scan — ~75 % of a core at a 2 s
refresh, far outside NFR-01.

**Decision.** Read the whole table with one `NtQuerySystemInformation(SystemProcessInformation)` call via
`ctypes` (the structure psutil itself uses), compute per-process CPU % from two scans keyed by `(pid,
create_time)`. Validated against psutil for 373 processes; other platforms keep psutil.

**Consequences.** (+) ~11–19 ms per scan, no per-process access rights needed. (−) Undocumented-but-stable
structure layout, 64-bit only; the code falls back to psutil if the call fails.

**Related.** D-027, OE-01, NFR-01, L-08.

---

## D-036 — v2 alert delivery: schema v4, separate dispatcher, suppression reasons

**Date.** 2026-12-22 · **Status.** Accepted

**Context.** v2 Phase 2 adds outbound webhook and email delivery. The roadmap left a few details open: how to
record why a delivery was suppressed, the exact retry policy, and how the dispatcher runs beside the collector.
The delivery path must not block sampling, and secrets must stay out of stored data, logs, API responses, and the
UI.

**Decision.** Schema v4 adds `alert_deliveries` and `alert_state`; existing tables and rows stay unchanged. The
delivery table includes a nullable `reason` column (`muted` or `cooldown`) that the roadmap's column list did not
name, so suppressed history is readable. The collector and detector only plan delivery rows inside the database
write; a separate daemon dispatcher thread sends due rows in `run` and `collect` modes. Retry allows 4 total
attempts (initial + 3 retries) with backoff 10, 60, and 300 s; `GET /api/v1/alerts` reports this policy. The test
route is synchronous, rate-limited to 5 per client per 60 s, and accepts an optional JSON body. Secrets stay in
environment variables only: the full webhook URL and SMTP password are never stored in the database or returned.
The `alert_deliveries` unique key covers `(event_id, trigger, channel)` where `event_id` is not null; test rows
use a null event id so repeated tests are allowed.

**Consequences.** (+) Sampling latency is unaffected by slow or failing channels. (+) Every suppression and retry
is visible in history and the dashboard. (+) Old databases migrate in place with no row changes. (−) One more
schema version and one more background thread in `run`/`collect`. (−) `serve` creates no event alerts because it
has no dispatcher thread.

**Related.** V2-D05, V2-D06, `ROADMAP_V2.md` Phase 2, `DATABASE_DESIGN.md` §3, `API_SPECIFICATION.md` §4.10.

---

## D-037 — v2 threshold editor: schema v5, source tracking, live apply, shared replay

**Date.** 2026-12-22 · **Status.** Accepted

**Context.** v2 Phase 3 lets the owner edit the ten static/hysteresis thresholds in the dashboard. The roadmap
left the data format, source reporting, live-apply mechanism, preview response shape, and reset side effects open.
An invalid save must not partially change stored settings or live rules, and the preview must match the replay
behind `resmon calibrate`.

**Decision.** Schema v5 adds `app_settings (key TEXT PRIMARY KEY, value TEXT JSON, updated_at_ms INTEGER)`; the
editable override uses key `thresholds` and stores one JSON object with all ten values in API units. Effective
precedence is saved UI override > environment > `config.toml` > default; `load_config_with_sources` reports
base sources and `GET /api/v1/thresholds` labels overridden values `ui`. Validation bounds reuse the config rules
and add C-04; `validate()` now enforces the same bounds at startup. `PUT /api/v1/thresholds` accepts `{"values":
{...}}`, merges over the current effective values, validates the full set first, and writes the complete merged
override plus any manual episode closes in one transaction (`repository.apply_thresholds_update`). `DELETE`
removes the row and restores configured values. Both return the `GET` payload plus `ok` and `closed_events`.

When effective values change, open `static_threshold` episodes close with `end_reason = "manual"` at the newest
sample time (or request time on an empty DB), and static counters reset. Z-score windows and open z-score
episodes stay untouched. The collector owns the detector; a shared thread-safe `ThresholdManager` increments a
version only when effective values change, and the collector applies the new rules before its next detection
step. `Detector.apply_static_config` performs the in-memory close/reset; the older `DatabaseSink.closed` update is
guarded and cannot double-close a row. `serve` mode has no detector, so saving only updates DB settings and open
static rows.

`POST /api/v1/thresholds/preview` accepts `{"values": ..., "window": "1h"|"6h"|"24h"|"7d"}` (default
`24h`), uses a read-only connection, and calls the replay code extracted to `resmon/replay.py` (shared with
`resmon calibrate`). It returns current vs. proposed static episode counts per metric plus the actual window
and sample count, and changes no data or detector state. All threshold routes are owner-only in auth mode
(including GET and preview). Demo health keeps fixed built-in sample thresholds so a guest never sees owner
settings. `config.validate` now also rejects out-of-bounds threshold values at startup.

**Consequences.** (+) No restart or file edit is needed after a valid save. (+) Preview and calibration share one
replay implementation. (+) Old databases migrate in place with no row changes. (+) Invalid input changes nothing.
(−) One more schema version; on a free Render instance the SQLite override resets on restart. (−) The UI shows
rate thresholds in MiB/s, so an API-set byte value that is not a clean MiB/s multiple may round slightly when
saved from the form.

**Related.** V2-D05, `ROADMAP_V2.md` Phase 3, `DATABASE_DESIGN.md` §3.2, `API_SPECIFICATION.md` §4.11,
`DASHBOARD_SPECIFICATION.md` §15, C-04.

---

## D-038 — v2 Prometheus endpoint: root path, strict bearer rule, omitted values

**Date.** 2026-12-22 · **Status.** Accepted

**Context.** v2 Phase 4 exposes current readings to Prometheus without new dependencies. The roadmap left the
route location, the behavior of a wrong bearer token sent with a valid session, the response when the database is
missing, and how kernel metrics without an availability group are treated.

**Decision.** The route is `GET /metrics` at the root, outside the versioned JSON contract and hidden from
OpenAPI, because the Prometheus convention is `/metrics`. The text is rendered by hand (no `prometheus_client`,
V2-D05); a test parses it strictly, and it was also checked once with the official parser outside the project.
A presented `Authorization: Bearer` header is decisive: it must equal `RESMON_METRICS_TOKEN`, and a wrong token is
rejected even with an owner cookie, so a misconfigured scraper fails loudly. Other schemes are ignored and fall to
the session rules. Bearer access always reads the real database, never the demo sample. If the database cannot be
opened the scrape still returns `200` with `resmon_storage_writable 0` and the counts omitted, so Prometheus records
the failure instead of marking the target down. A group with availability other than `ok` has all of its values
omitted; kernel metrics have no group and are omitted only when `NULL`. All metrics are gauges, including rates,
because the collector already stores per-interval averages. Demo cleanup moved to a FastAPI `lifespan` handler in
the same change, because Starlette 1.x (allowed by `fastapi<1.0`) removed `add_event_handler`.

**Consequences.** (+) No new dependency; scrape cost is three indexed or bounded queries. (+) No fake zeros, and
labels cannot leak host details. (−) Values are current only; no histograms or history over `/metrics`. (−) The
token is static; rotating it means changing the environment variable and restarting.

**Related.** V2-D04, V2-D05, `ROADMAP_V2.md` Phase 4, `API_SPECIFICATION.md` §4.12, `PROMETHEUS.md`.

---

## D-039 — v2 live breakdowns: helper threads, no storage, `serve` reports not collecting

**Date.** 2026-12-22 · **Status.** Accepted

**Context.** v2 Phase 5 shows each volume and network adapter separately. The roadmap required that a slow mount
never blocks sampling and that nothing grows the database. It left open whether to run the breakdowns inside the
collector tick or separately, and what `serve` mode should return.

**Decision.** `BreakdownMonitor` owns two daemon threads, separate from the collector thread. Adapters are read
every interval, and volumes are scanned every C-03 stride (30 intervals). With separate threads, a hung network
mount stalls only the volume list; with a single helper thread it would also freeze adapter rates. Snapshots stay in
memory and are replaced whole, so readers never see half a list. Adapter rates reuse `rates._rate` and the
total-network gap rule, so a reset, gap, or first reading behaves exactly like the totals. Optical drives are
skipped without being read, because a read can spin up or block the drive. `resmon serve` returns
`state = "not_collecting"` instead of scanning on request: `serve` can show a database copied from another machine,
and listing the server's own disks next to that history would be misleading. Only `resmon run` starts the monitor.

**Consequences.** (+) No schema change and no database growth. (+) Sampling cadence is unaffected by mounts.
(+) Demo guests get only fictional names. (−) No history per volume or adapter; the totals stay the chart source.
(−) On Windows the per-adapter counter call costs about 4.7 ms, so at a 1 s interval the threads add about 0.5 % of
one core. NFR-01 sets its limit at the default 5 s interval, where they add 0.04–0.09 %.

**Related.** OE-04, L-04, C-03, NFR-01, `ROADMAP_V2.md` Phase 5, `API_SPECIFICATION.md` §4.13,
`RESOURCE_COLLECTION.md` §2.7, `DASHBOARD_SPECIFICATION.md` §16.

---

## D-040 — v2 forecast and reports: SQL least squares, one renderer, read-only delivery

**Date.** 2026-12-22 · **Status.** Accepted

**Context.** v2 Phase 6 needs a disk fill-up estimate and a shareable report, with no new dependency (V2-D05), the
same output from the API and the CLI, and no false dates. A 7-day window at 1 s is about 600 000 rows.

**Decision.** The forecast is ordinary least squares computed in one SQL aggregate, with x in days and y in bytes
relative to the newest reading, so the sums stay within double precision and no rows are loaded into Python.
Rows with another total size are excluded, so a resized or replaced volume does not create a fake trend. A slope
at or below zero, too few readings, or too short a span gives no date; a date beyond 10 years is reported as
beyond the horizon. The report is built by one pure function from an open connection, used by both
`GET /api/v1/report` and `resmon report`. Its output is ASCII with character references, inline CSS and SVG only,
times in UTC. `--deliver` reuses the Phase 2 transports but writes no delivery row, because the command opens the
database read-only so it can run beside a collector. Slack and Discord receive only a text summary, because their
incoming webhooks accept no file; email attaches the file and a generic webhook gets it in its JSON.

**Consequences.** (+) Same bytes from API and CLI for the same range and clock (tested). (+) Opens offline and
prints on A4; safe to email. (+) No schema change. (−) A linear trend ignores cycles (log rotation, cleanups), so
the panel and report say it is not a prediction. (−) Report deliveries do not appear in the delivery history.
(−) A Render Cron Job cannot read the web service's disk, so hosted reports are download-only.

**Related.** OE-02, P-31, C-03, V2-D05, `ROADMAP_V2.md` Phase 6, `API_SPECIFICATION.md` §4.14–4.15,
`PROJECT_SPECIFICATION.md` §6.7, `DASHBOARD_SPECIFICATION.md` §17.

---

## D-041 — `resmon watch`: database-only, plain output unless a VT terminal

**Date.** 2026-12-22 · **Status.** Accepted

**Context.** v2 Phase 7 adds a terminal view for SSH sessions. It could poll the HTTP API or read the database, and
it had to stay dependency-free and testable without sleeping.

**Decision.** Read the local SQLite file read-only, like `resmon report`. No server, port, token, or login is
needed, and the view works next to `resmon collect`. Output is plain `print`-style text. A clear-screen sequence is
added only when stdout is a terminal that accepts VT sequences (on Windows, enabled through `SetConsoleMode`), and
colour only when also not disabled by `--no-color` or `NO_COLOR`. No curses or other library is used. Clock,
sleeper, and opener are injected, so tests cover timing, Ctrl+C, and lock retries without real waits.

**Consequences.** (+) Works over SSH with nothing but Python. (+) Piped output is greppable ASCII. (+) No load on
the web server. (−) It cannot watch a remote database across the network; that needs SSH. (−) It redraws the whole
frame each refresh instead of updating cells, which is fine at the 500 ms floor.

**Related.** `ROADMAP_V2.md` Phase 7, `PROJECT_SPECIFICATION.md` §6.8, D-040.

---

## D-042 — `resmon init`: defaults and limits from the real config, minimal output file

**Date.** 2026-12-22 · **Status.** Accepted

**Context.** v2 Phase 8 adds a setup wizard. A wizard with its own copy of the defaults and ranges would drift from
`config.py`; a wizard that writes every key would hide what the user actually chose.

**Decision.** Each question names a dotted config key. Its default is read from `Config()`, and an answer is accepted
only if `validate` accepts a config with that value set, so error messages are the loader's own. The output lists only
the chosen keys; everything else keeps its built-in default, and `config.example.toml` stays the full reference. The
file is checked by `load_config` from a temporary file in the target directory (no warnings, values round-trip) and
then moved into place with `os.replace`. `--force` copies the old file to a timestamped backup first. Secrets are never
asked for, because the config file must never hold them (D-034 and the Phase 2 rules). The probe is informational:
a machine where one metric is unsupported still gets a config.

**Consequences.** (+) A new default or limit in `config.py` reaches the wizard automatically. (+) No partial or invalid
file can be left behind. (−) Settings beyond the eleven questions still need manual editing. (−) Input via `input()`
is line-based; there is no arrow-key menu, which keeps it dependency-free and testable.

**Related.** `ROADMAP_V2.md` Phase 8, `PROJECT_SPECIFICATION.md` §6.9, `DEPLOYMENT.md` §3.1.

---

## D-043 — Container-aware CPU and memory: wrap the source, working-set memory, host fallback

**Date.** 2026-12-22 · **Status.** Accepted

**Context.** v2 Phase 9 (OE-08, L-12). Inside a container psutil reports the whole host or VM, so a container
capped at 0.5 CPU and 512 MiB can look idle while it is throttled or about to be killed. The roadmap fixed the
sources (cgroup v2 first, v1 best effort) but left the memory definition, burst handling, and the case of a limit
larger than the host open.

**Decision.** A `ContainerSource` wraps the psutil source and replaces only CPU, memory and swap, so the sampling
loop, rates, detector and schema are unchanged. CPU % is `Δusage / (Δtime × quota_cores)`, clamped to 100 because
the quota is enforced per period and short bursts would otherwise show above 100 %. Memory used is usage minus
inactive file cache (the working set `docker stats` and Kubernetes report), because the kernel reclaims that cache
before the limit is reached. A quota or limit at or above the host's CPUs or RAM limits nothing, so the host view is
kept. Any read problem keeps or switches that metric to the host value with one warning and is visible in
`/api/v1/health` and `/api/v1/system`; a value is never invented. Per-core CPU and kernel counters stay host-wide.

**Consequences.** (+) Correct "how close to my limit" numbers in Docker, Kubernetes and Render with no setting.
(+) Windows, macOS and unlimited Linux run unchanged code paths. (−) A database mixing host-mode and container-mode
rows compares different denominators; documented, with a fresh database recommended. (−) cgroup v1 and namespaced
containers are covered by fake-tree tests only.

**Related.** OE-08, L-12, NFR-01, `ROADMAP_V2.md` Phase 9, `RESOURCE_COLLECTION.md` §2.8,
`PROJECT_SPECIFICATION.md` §6.10.

---

## D-044 — Multi-host: one SQLite file per host, hashed host tokens, idempotent batches

**Date.** 2026-12-22 · **Status.** Accepted

**Context.** v2 Phase 10 (server side). Several machines must report to one dashboard without changing the
`samples` table and without breaking single-host installs. Agents retry after outages, so the same batch can arrive
more than once.

**Decision.** The server's own database stays the host `local`. Each agent host gets its own SQLite file with the
normal schema in `server.hosts_dir`, listed in a small `registry.db` (id, name, SHA-256 of the token, created,
last seen, file name). Every existing repository query then works per host by choosing the file, so `?host=` is a
connection choice, not a schema change, and one busy host cannot lock another. Host tokens are random
(`rmh_` + 32 bytes), shown once, stored only as a hash and compared in constant time; `POST /api/v1/ingest` always
requires one, even with owner login off, and is exempt from the owner/CSRF gate because the token is the
credential. A batch is validated in full before one transaction writes it: samples are deduplicated by `ts_ms`,
events upserted by `(rule, metric, started_at_ms)` and runs by `started_at_ms`, so replays are harmless. Removing a
host revokes the token and renames its file `*.removed-<UTC stamp>`; nothing is deleted. Host management over HTTP
needs an owner session plus CSRF, or a loopback client when login is off, because a token grants write access.

**Consequences.** (+) v1 single-host behaviour, schema and tests are unchanged. (+) A host's data can be copied,
inspected or deleted as one file. (−) There is no cross-host query (each chart shows one host). (−) Agents' own
thresholds and system facts are shown as reported, not edited centrally; the threshold editor, alerts, processes and
live breakdowns stay local-only. (−) Plain HTTP would expose tokens and data; agents must use HTTPS off the LAN.

**Related.** `ROADMAP_V2.md` Phase 10, `API_SPECIFICATION.md` §4.16, `DATABASE_DESIGN.md` §12,
`PROJECT_SPECIFICATION.md` §6.11, D-021 (owner auth).

---

## Open decisions (none remaining)

All six items raised during the documentation phase are now closed. `PROJECT_SPECIFICATION.md` §13 keeps the
table for traceability; IDs remain aligned.

| ID | Question | Closed by | Status |
|---|---|---|---|
| O-01 | Is per-process attribution required? | D-027 — optional, CPU/RSS only | Closed |
| O-02 | Are 7-day retention and 1 s sampling right? | D-026 — 5 s default, 1 s supported | Closed |
| O-03 | What must the demo prove about "abnormal"? | D-028 — four static rules + CPU z-score, synthetic tests | Closed |
| O-04 | Is CSV export needed? | D-029 — optional, Phase 6 | Closed |
| O-05 | Is macOS support required? | D-025 — best-effort, no extra work | Closed |
| O-06 | Which licence applies? | D-030 — MIT, owner supplies the name | Closed |

One item remains **Pending** rather than closed, because only measurement can settle it: D-014's threshold
calibration, which is a Phase 3 completion criterion and does not block Phase 1.

Resolved during documentation review (previously open, now closed):

| Was | Resolution |
|---|---|
| Which sampling interval should be the default? (O-02) | D-026 — 5 s default, 1 s supported for demos |
| Is per-process attribution required? (O-01) | D-027 — optional, CPU and RSS only, Phase 6 |
| What must the demo prove? (O-03) | D-028 — four static rules plus CPU z-score, proved with synthetic sequences |
| Is CSV export needed? (O-04) | D-029 — optional, Phase 6 |
| Which licence applies? (O-06) | D-030 — MIT, copyright holder supplied by the owner |
| Is macOS support required? (O-05) | D-025 — Windows acceptance; macOS degraded path retained, no extra work |
| Should the UI show z-score warmup progress? | D-022 — not in v1; no honest API source |
| How is a second instance detected? (E-09) | D-023 — open run row plus sample freshness |
| What happens if the wall clock goes backwards? | D-024 — `ts_ms` clamped to last + 1, logged |
| How should the UI learn the active thresholds? | D-016 (read-only `thresholds` in `/health`) |
| Should disk-space warning colours be configurable? | D-017 (display-only constants) |
| Should a restart continue an open episode? | D-019 (close with `shutdown_unknown`) |
| Polling or WebSocket? | D-004 (polling) |
| Where should configuration live? | D-007 (TOML + four env overrides) |
