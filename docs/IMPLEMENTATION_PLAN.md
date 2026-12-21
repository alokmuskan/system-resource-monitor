# Implementation Plan

| Field | Value |
|---|---|
| Document status | Draft for review |
| Version | 0.1.0 |
| Depends on | All specification documents; `TESTING_PLAN.md` (case IDs) |
| Last updated | 2026-10-25 |

> **Status note (2026-12-22):** This is the historical v1 implementation plan. v1.0.0 is complete. Planned v2 work
> is in [`ROADMAP_V2.md`](ROADMAP_V2.md) and is not implemented yet.

**Nothing below was implemented when this v1 plan was written.** This plan exists so that implementation proceeds
in an order where every phase produces something verifiable, and so that visualization work cannot start before
the numbers behind it are correct.

---

## 1. Ordering principles

1. **Data correctness before presentation.** A chart of wrong numbers is worse than no chart, because it looks
   authoritative. Collection (Phase 1) and persistence (Phase 2) come first, in that order.
2. **Detection before visualization of detection.** Anomaly episodes must exist, be tested, and be persisted
   before the dashboard draws bands for them (Phase 3 → Phase 5).
3. **The API is the dashboard's only data source.** Building the UI against an unstable API wastes the largest
   single work item; the contract is frozen in Phase 4 first.
4. **Optional work is gated, not scheduled.** OE-* items can only start after their phase gate passes, and only
   if the essential path is green.
5. **Every phase ends with a runnable artifact and recorded evidence**, not just "code written". A phase with
   failing acceptance criteria is not finished, and starting the next phase does not make it finished.

### 1.1 Dependency graph

```mermaid
graph LR
    P0[Phase 0<br/>Documentation & scaffolding] --> P1[Phase 1<br/>Collection core]
    P1 --> P2[Phase 2<br/>Historical storage]
    P1 --> P3[Phase 3<br/>Anomaly detection]
    P2 --> P3
    P2 --> P4[Phase 4<br/>HTTP API]
    P3 --> P4
    P4 --> P5[Phase 5<br/>Dashboard]
    P5 --> P6[Phase 6<br/>Optional enhancements]
    P5 --> P7[Phase 7<br/>Hardening, docs sync, demo]
    P6 --> P7
```

`P3` depends on `P2` only for episode persistence and window seeding; its rule logic can be unit-tested before
the database exists, but its completion criteria include persisted episodes. `P4` depends on `P3` for the
`/events` endpoints.

### 1.2 Phase gates

A phase is **complete** when: its completion criteria are met with recorded evidence, `ruff` is clean, the
tests it introduced pass, and the documents it changed are updated. Then, and only then, mark it done in
`CHANGELOG.md` and start the next phase.

If a criterion cannot be met, the phase stays open and the reason is recorded in `DECISIONS.md` as a limitation
— not silently skipped. A late phase may be trimmed (optional items dropped), but a **phase gate may not be
reordered**: skipping storage to reach the charts is exactly the failure this plan is designed to prevent.

---

## 2. Phase 0 — Documentation and scaffolding

**Goal.** Freeze the project's direction before code accumulates decisions by accident.

**Dependencies.** None.

**Deliverables**

| Item | Detail |
|---|---|
| Documentation set | The 14 markdown files, reviewed for contradictions (`§6` of this document) |
| Repository skeleton | `resmon/` packages with `__init__.py`, `__main__.py`, empty module files with docstrings |
| Project metadata | `pyproject.toml` (name, version 0.1.0, requires-python, ruff config, pytest config) |
| Dependencies | `requirements.txt`, `requirements-dev.txt` per `TECH_STACK.md` §9 |
| Configuration template | `config.example.toml` with every P-* key and commented defaults |
| Hygiene | `.gitignore` (`data/`, `logs/`, `__pycache__/`, `.venv/`, `*.db-wal`, `*.db-shm`), `.gitkeep` files |
| Decision log | `DECISIONS.md` seeded with D-001…D-030 |
| Licence | `LICENSE` with the standard MIT text (D-030). The copyright holder line must be filled in by the project owner — it cannot be generated without a real name |

**Tasks**

1. Review every document against `PROJECT_SPECIFICATION.md` §6/§7; fix contradictions (§6 checklist).
2. Confirm the recorded closures of O-01 … O-06 (`DECISIONS.md`: D-025 for O-05, D-026…D-030 for the rest). No
   open decision remains, so this is a consistency check rather than a discussion.
3. Create the skeleton; ensure `python -m resmon --help` lists the commands with stubs that exit 0.
4. Add `config.example.toml` and confirm the default values match P-01…P-32 exactly.
5. Configure ruff (`line-length = 100`, target py311) and pytest (`testpaths = tests`).
6. Record the documentation review in `CHANGELOG.md` under 0.1.0.

**Completion criteria**

- [ ] All 14 documents exist and are mutually consistent; the §6 checklist has no open rows.
- [ ] `python -m resmon --help` runs and lists `probe`, `run`, `collect`, `serve`, `db` subcommands.
- [ ] `pytest` collects successfully (0 tests allowed at this point).
- [ ] `ruff check .` and `ruff format --check .` pass.
- [ ] `config.example.toml` values equal P-01…P-32.
- [ ] O-01 … O-06 are each recorded as closed with a decision ID; the specification (§13), this plan, and
      `DECISIONS.md` agree on the resolution.

**Read before starting:** `PROJECT_SPECIFICATION.md`, `TECH_STACK.md`, `DECISIONS.md`.
**Update after:** `README.md` (status), `CHANGELOG.md`.

**Effort (estimate).** 1–2 working sessions.

---

## 3. Phase 1 — Collection core

**Goal.** Produce correct, unit-consistent readings for CPU, memory, disk I/O, disk space, and network,
observable without any database or web layer.

**Dependencies.** Phase 0.

**Deliverables**

| File | Content |
|---|---|
| `resmon/config.py` | Dataclasses for every P-* key; TOML + env + CLI precedence (D-007); validation with actionable errors |
| `resmon/logging_setup.py` | Rotating file + console handler, `--log-level` |
| `resmon/collector/metrics.py` | psutil snapshot → `Reading`; per-metric `try/except`; `availability` reasons (RC-10/RC-11) |
| `resmon/collector/rates.py` | Monotonic delta math, gap detection, counter-reset healing, clipping (RC-04…RC-09) |
| `resmon/cli.py` | `probe` (prints N readings as a table) with `--interval-ms`, `--count`, `--json` |
| `tests/test_rates.py`, `tests/test_metrics.py`, `tests/conftest.py` | Fake clock + fake psutil source fixtures (RC-13) |

**Tasks**

1. Implement `Reading` exactly as `RESOURCE_COLLECTION.md` §4 defines it (field names are contract).
2. Implement priming (RC-07) and prove it with a test that fails if the priming call is removed. The test must
   also assert that the first tick occurs one interval *after* priming: an immediate read returns a second fake
   `0.0` (measured), so "prime then read straight away" is not priming.
3. Define C-01…C-03 as named constants with exactly the values in `PROJECT_SPECIFICATION.md` §6.1. They are
   deliberately **not** configuration keys; a typo must not be able to reach the arithmetic.
4. Implement the five rate guards in the documented order; each guard gets its own test case.
5. Implement `probe` so a human can eyeball units; compare against Task Manager / `typeperf` (§9 of
   `ANOMALY_DETECTION.md` steps 2–6 belong to Phase 3, but a first sanity check happens here).
6. Measure collection overhead per `RESOURCE_COLLECTION.md` §5; record the number in `TESTING_PLAN.md` results.
7. Verify on Windows that no elevation is required (NFR-09, T-PERM-01).

**Completion criteria**

- [ ] `resmon probe --count 5` prints five rows; CPU is not a fake `0.0` on the first row.
- [ ] Disk and network rates are `null` on the first row and numeric afterwards (RC-04).
- [ ] Injected counter reset → rate `0.0` + `counter_reset` logged, never a negative or absurd rate (T-RATE-03).
- [ ] Simulated 5-minute gap → `is_gap = true`, rates `null` (T-RATE-04, AC-07).
- [ ] Simulated `NotImplementedError` for disk I/O → `availability.disk_io = "unsupported"`, other metrics intact (T-MET-04, AC-08 precondition).
- [ ] Overhead ≤ 1.0 % of one core at the **default 5 s** interval, and measured again at 1 s (T-PERF-01,
      NFR-01) — measured, value recorded.
- [ ] 100 % test pass for `test_rates.py` and `test_metrics.py`; no test uses real `sleep` (NFR-13).
- [ ] `resmon probe --json` output uses the same field names as the API `Sample` (prevents two vocabularies).

**Risks.** psutil behavior differs from documentation (R-01) → resolve with `probe` on the demo machine before
proceeding. Windows timer granularity (L-02) → measure, do not assume.

**Read before starting:** `RESOURCE_COLLECTION.md` (whole), `PROJECT_SPECIFICATION.md` §4/§7,
`TECH_STACK.md` §3.
**Update after:** `RESOURCE_COLLECTION.md` if any measured behavior differs; `CHANGELOG.md`.

**Effort (estimate).** 2–3 working sessions.

---

## 4. Phase 2 — Historical storage

**Goal.** Every sample is durable, queryable, explainable, and bounded in size.

**Dependencies.** Phase 1.

**Deliverables**

| File | Content |
|---|---|
| `resmon/storage/db.py` | `connect()`, PRAGMAs (WAL, synchronous, busy_timeout), `init_schema()`, `migrate()`, `prune()`, `quick_check()`, run/event repair on startup |
| `resmon/storage/repository.py` | `insert_sample`, `latest`, `series(bucketed)`, `events`, `summary`, `open_run`/`close_run`, `close_open_events` |
| `resmon/collector/runner.py` | `SamplingLoop` thread: cadence, priming, flush, ring buffer, graceful stop, overhead accounting |
| `resmon/cli.py` | `run` (collector + server when Phase 4 lands; collector-only until then), `collect`, `db init/prune/stats/check` |
| `tests/test_db.py`, `tests/test_repository.py` | Temp-DB fixtures, retention, migration, concurrency |

**Tasks**

1. Implement the exact DDL from `DATABASE_DESIGN.md` §3; `user_version = 1`.
2. Implement chunked pruning (samples 7 d, events 90 d, runs 90 d), open episodes never pruned.
3. Wire the runner to write one row per tick, then verify `interval_ms` is the measured value, not the config.
4. Implement startup repair: close orphan runs and orphan episodes (`shutdown_unknown`), including an episode
   whose samples were already pruned, which must not violate the `ended_at_ms >= started_at_ms` CHECK (T-DB-09).
   In the same startup step, implement second-instance detection (D-023) so a second collector on the same
   database refuses to start instead of double-sampling (E-09, T-ROB-04).
5. Measure database growth over a 10-minute run and extrapolate; compare with the 12 MB/day estimate.
6. Run the hard-kill test (`taskkill /F`) mid-write and reopen (NFR-08).
7. Add `EXPLAIN QUERY PLAN` assertions for the range query and the events query.

**Completion criteria**

- [ ] A 10-minute `resmon collect` run produces ≈120 rows at the default 5 s interval (≈600 if run at 1 s), with
      monotonically increasing `ts_ms` (AC-01, T-COL-01).
- [ ] `resmon db stats` reports row counts, size, oldest/newest timestamps, and gaps.
- [ ] Throughput measured at both intervals: file growth extrapolates under NFR-06's **40 MB** at 7 days with the
      5 s default, and under **150 MB** at 1 s; the estimate table is corrected if it does not.
- [ ] `taskkill /F` during a run leaves a database that opens cleanly with no failed `quick_check` (T-DB-03, AC-06).
- [ ] Pruning deletes old samples and old **closed** events while keeping open ones (T-DB-05, AC-09).
- [ ] Stop for longer than 3 × interval (≥15 s at the default) and restart → gap rows with `is_gap = 1`,
      `null` rates, and a repaired run record (T-COL-03, AC-07).
- [ ] A second `resmon collect` against the same database exits with a clear message instead of sampling
      alongside the first (T-ROB-04, E-09).
- [ ] Repository query tests pass, including bucketed averages respecting `null` (T-REPO-01…03).
- [ ] The collector thread stops within one interval on `Ctrl-C`, flushing the last sample and closing the run.

**Risks.** SQLite contention (R-06) → the concurrency test in `DATABASE_DESIGN.md` §10 runs here. Growth
estimate wrong (NFR-06) → corrected, not ignored.

**Read before starting:** `DATABASE_DESIGN.md`, `SYSTEM_ARCHITECTURE.md` §4, `RESOURCE_COLLECTION.md` RC-01…03.
**Update after:** `DATABASE_DESIGN.md` §8 (measured numbers), `CHANGELOG.md`.

**Effort (estimate).** 2–3 working sessions.

---

## 5. Phase 3 — Anomaly detection

**Goal.** Deterministic episodes that open, escalate, and close correctly, persisted and auditable.

**Dependencies.** Phases 1 and 2.

**Deliverables**

| File | Content |
|---|---|
| `resmon/anomaly/rules.py` | Rule configuration objects, static rule, z-score rule, severity mapping, metric floor table |
| `resmon/anomaly/detector.py` | Per-`(rule, metric)` state machine, windows, trigger/clear counters, persistence calls |
| `resmon/cli.py` | `probe --anomaly` or equivalent debug output (optional but useful for calibration) |
| `scripts/generate_load.py` | CPU/memory/disk/network synthetic load for calibration and demos |
| `tests/test_detector.py` | Synthetic sample sequences: no flapping at the boundary, 3-sample trigger, 5-sample clear, warmup, gap clearing, severity upgrade |

**Tasks**

1. Implement the state machine exactly as `ANOMALY_DETECTION.md` §4 diagrams it; states are named in code.
2. Implement the z-score with the current sample **excluded** from the window and the `sd_floor` guard (§6.1).
3. Implement inclusive comparison and the clear margins, then test the oscillation case (E-11).
4. Implement episode persistence with `WHERE ended_at_ms IS NULL` idempotent close and the partial unique index.
5. Calibrate per `ANOMALY_DETECTION.md` §9 using the load generator, including the bytes-÷-seconds arithmetic that
   shows whether a given load can cross a threshold at all; record the final thresholds and that arithmetic in
   `DECISIONS.md` (D-014).
6. Implement startup repair of open episodes.

**Completion criteria**

- [ ] A sustained CPU saturation produces exactly **one** episode, `critical`, opening about 3 × interval
      (15 s at the default) after the load starts and closing about 5 × interval (25 s) after it stops
      (AC-05, T-ANOM-02).
- [ ] All four static rules and the CPU z-score rule fire on deterministic synthetic sequences with unit-correct
      thresholds (T-ANOM-02/04/12, D-028); a live natural anomaly is not required for the gate.
- [ ] Values oscillating ±1 around the threshold produce at most one episode (no flapping) (T-ANOM-03).
- [ ] 300 samples of idle data followed by a 20-sample spike produce one `zscore` episode whose `detail`
      contains `z`, `mean`, `stddev`, and `samples_in_window` (T-ANOM-04).
- [ ] An episode open when the process is killed is closed with `shutdown_unknown` on restart, not duplicated
      (T-ANOM-06, T-DB-07, FR-21).
- [ ] A gap closes an open episode with `collector_gap` and clears z-score windows (T-ANOM-05).
- [ ] Injected load is detected on **all four dimensions** at calibrated thresholds (T-ANOM-01).
- [ ] Detector unit tests are deterministic (injected clock), and run in < 2 s total (NFR-13).
- [ ] `scripts/generate_load.py` stops cleanly and leaves no large temporary files behind.

**Risks.** Miscalibrated thresholds (R-02) → calibration is a completion criterion, not an afterthought. False
positives from z-score on stable series → P-32 floor tested explicitly.

**Read before starting:** `ANOMALY_DETECTION.md` (whole), `DATABASE_DESIGN.md` §5.2/5.3.
**Update after:** `DECISIONS.md` (calibration values), `ANOMALY_DETECTION.md` if rule behavior changes,
`CHANGELOG.md`.

**Effort (estimate).** 2–3 working sessions.

---

## 6. Phase 4 — HTTP API

**Goal.** The dashboard's entire data contract, implemented and tested before any UI work.

**Dependencies.** Phases 2 and 3.

**Deliverables**

| File | Content |
|---|---|
| `resmon/api/schemas.py` | Pydantic models: `Sample`, `SeriesPoint`, `Event`, `EventDetail`, `Health`, `SystemInfo`, `Summary`, `ErrorOut` |
| `resmon/api/routes.py` | The seven endpoints of `API_SPECIFICATION.md` §2 |
| `resmon/api/app.py` | App factory, exception handlers (error envelope), static mount |
| `resmon/cli.py` | `serve`, and `run` = collector + server |
| `tests/test_api.py` | `TestClient` against a temp DB; contract, validation, degradation |

**Tasks**

1. Implement the error envelope for **both** `HTTPException` and `RequestValidationError` (API-07).
2. Implement auto-bucketing exactly per `DATABASE_DESIGN.md` §6.3 and return `bucket_applied_ms`.
3. Implement `/health` including `state` derivation (`ok`/`degraded`/`stalled`) and `thresholds`.
4. Seed the DB via the repository (not psutil) in tests; assert field presence and `null` semantics (API-02).
5. Raise the uvicorn server correctly with one worker and ordered shutdown.
6. Measure p95 latency for a 1-hour window (NFR-04) and record it.

**Completion criteria**

- [ ] All endpoints return the documented shapes; contract test T-API-09 passes against `/openapi.json`.
- [ ] `null` fields are present, never omitted; `mem_percent` and `disk_space_percent` match the documented
      formula for random fixtures (T-API-04).
- [ ] Invalid ranges/params return the error envelope with `400`/`422`, never a 500 (E-15, T-API-08).
- [ ] A 24 h request is auto-bucketed to ≤ 1200 points and reports `bucket_applied_ms` (T-API-05).
- [ ] `/health` reports `stalled` when the collector stops and `degraded` when writes fail (T-API-06).
- [ ] `/samples/latest` returns 404 with the documented message on an empty DB.
- [ ] p95 ≤ 150 ms for the 1-hour window on the reference machine; the measured value is recorded (NFR-04).
- [ ] `resmon run` starts the collector and server together; `Ctrl-C` shuts both down in the documented order.

**Risks.** Blocking SQLite calls in async handlers (TECH_STACK §5.3) → if NFR-04 is missed, switch that
handler to `anyio.to_thread.run_sync`, then re-measure.

**Read before starting:** `API_SPECIFICATION.md`, `SYSTEM_ARCHITECTURE.md` §4/§7.
**Update after:** `API_SPECIFICATION.md` only if the contract changed (then re-run T-API-09), `CHANGELOG.md`.

**Effort (estimate).** 2–3 working sessions.

---

## 7. Phase 5 — Dashboard

**Goal.** A live, honest visualization of the stored data, with every degraded state visible.

**Dependencies.** Phase 4.

**Deliverables**

| File | Content |
|---|---|
| `resmon/api/static/index.html` | Structure per `DASHBOARD_SPECIFICATION.md` §2 |
| `resmon/api/static/styles.css` | Grid, tiles, banner, list, states, contrast rules |
| `resmon/api/static/app.js` | Fetch loop, state machine, formatters, Chart.js config, band plugin, events list |
| `resmon/api/static/vendor/chart.umd.min.js` | Pinned Chart.js 4.x, committed |
| `tests/test_static.py` | Assets are served, `index.html` references local assets only (no CDN), vendor file present |

**Tasks**

1. Build the layout with the four KPI tiles and four charts; wire the window and refresh selectors.
2. Implement the polling loop with in-flight guards, visibility pausing, and backoff.
3. Implement the state matrix (`DASHBOARD_SPECIFICATION.md` §5) — every row is a deliberate rendering path.
4. Implement formatting helpers (binary units, durations, local time) and use them everywhere.
5. Implement anomaly bands and the events list with the detail panel.
6. Verify against a real run: normal, injected load, stopped collector, server killed, empty range, forced
   `null` disk metric (simulated via a fixture or config).
7. Check the browser console is clean on load, during polling, and after reconnect.

**Completion criteria**

- [ ] Four live charts update without reload; the newest value is ≤ 1.5 × max(refresh, sampling interval) old at
      p95 — 7.5 s at the defaults (AC-03, NFR-03).
- [ ] Window switching loads stored history that predates the current process (AC-04).
- [ ] Injected CPU load shows banner + band + one list row referencing the same event id (AC-05, FR-15).
- [ ] Null disk I/O renders "unavailable" with the reason; other panels unaffected (AC-08, FR-16).
- [ ] Gaps render as breaks; empty ranges render a placeholder, never `0 %` (E-14).
- [ ] Stopping the collector marks the UI stale in words within ~3 intervals; killing the server shows the
      disconnected state and auto-recovers.
- [ ] No network requests leave localhost; no CDN references (NFR-10, T-E2E-01).
- [ ] Keyboard tab order reaches all controls; each chart has a text summary (accessibility §7.4).
- [ ] Console is free of errors during a 10-minute session.

**Risks.** UI polish displacing correctness (R-08) → the size budget in §8 of the dashboard spec and this
phase's criteria are the guard. Chart performance with 1200 points (R-05) → measured during this phase.

**Read before starting:** `DASHBOARD_SPECIFICATION.md`, `API_SPECIFICATION.md` §3.
**Update after:** `DASHBOARD_SPECIFICATION.md` if a rendering decision changed, `CHANGELOG.md`.

**Effort (estimate).** 3–4 working sessions — the largest single phase.

---

## 8. Phase 6 — Optional enhancements (gated)

**Goal.** Add depth only where the essential path is already green and the course report benefits.

**Dependencies.** Phase 5 gate passed and all Must requirements verified.

| Item | Work | Extra risk | Acceptance |
|---|---|---|---|
| OE-01 Top processes | CPU and RSS only (D-027) — `psutil.process_iter` snapshot with 1 s TTL, normalized percent, top 5 by CPU and RSS, in `/health` or a new `/processes`; a small dashboard table. Per-process disk/network attribution stays out of scope (L-07) | Cost and `AccessDenied` (L-08) | Stays within NFR-01; no elevation required; inaccessible or vanished processes skipped, never fatal; core requirements pass with the feature absent |
| OE-02 Export | `resmon db export --from --to --format csv` reusing the series query (D-029) | Low | Bounded range required; headers include timestamp, metric, value, unit; `null` exported as an empty field consistently; large exports do not block the collector or API; invalid ranges rejected |
| OE-03 Per-core CPU | New column via migration v2 + small-multiples chart | Chart clutter, payload size | Migration keeps old rows `NULL`; chart optional to view |
| OE-04 Per-interface network | New `net_interfaces` JSON column or secondary table | Payload growth | Documented that it can double-count VPN traffic |
| OE-05 Alert delivery | Threshold-only desktop/webhook notification | Outbound network, secrets (NFR-10 conflict) | Must be disabled by default and off for the demo |
| OE-06 Pause/resume | `POST /collector/pause` and `POST /collector/resume` + UI button | Mutable API, run/gap semantics | Pausing closes open episodes with a documented reason |
| OE-07 Adaptive sampling | Interval changes when episodes are active | Irregular intervals complicate rates and buckets | Only if `interval_ms` is honoured everywhere first |

**Rule.** Each optional item is a separate small change with its own tests and its own `CHANGELOG` entry. If an
item destabilizes an essential test, it is reverted rather than "fixed later".

**Completion criteria.** At most two optional items are attempted; whatever is not attempted is listed as "not
implemented" in `README.md`.

---

## 9. Phase 7 — Hardening, documentation sync, demo

**Goal.** Turn a working prototype into a defensible submission.

**Dependencies.** Phase 5 (and whatever of Phase 6 survived).

**Tasks**

1. Full test suite + coverage report; close any NFR-12 gap in the core modules.
2. Run every acceptance criterion in `PROJECT_SPECIFICATION.md` §8 and record evidence (command output,
   screenshot path, or test name) in `TESTING_PLAN.md` §6.
3. Re-measure and update: overhead, DB growth, API latency, startup time, freshness.
4. Update all documents to match the implemented behavior; re-run the consistency checklist (§6 below).
5. Write the demo script: start app → show live → apply load → show episode → switch windows → stop collector
   → show staleness → kill/restart → show gap. Target < 5 minutes.
6. Record known limitations exactly as observed (macOS disk I/O, loopback counting, threshold sensitivity).
7. Tag the submission version (1.0.0) and finalize `CHANGELOG.md`.

**Completion criteria**

- [ ] Every AC row has a recorded result, including failures (documented as limitations, not hidden).
- [ ] Coverage ≥ 70 % on `collector/`, `storage/`, `anomaly/` (NFR-12).
- [ ] `README.md` setup works on a clean environment in ≤ 10 min (T-SETUP-01, AC-10).
- [ ] A stranger can follow the demo script without the author's narration.
- [ ] All documents agree; no `(estimate)` remains where a measurement now exists.
- [ ] Open decisions are closed or deferred with a stated reason.

---

## 10. Milestones and suggested sequence

| Milestone | Phases | Demonstrable result |
|---|---|---|
| M1 "It measures" | 0–1 | `resmon probe` shows correct CPU/RAM/disk/network values with correct units |
| M2 "It remembers" | 2 | Rows accumulate; gaps and restarts are explainable; growth is bounded |
| M3 "It notices" | 3 | One injected overload → exactly one auditable episode |
| M4 "It serves" | 4 | All endpoints pass contract tests within latency targets |
| M5 "It shows" | 5 | Live dashboard + history + anomaly bands + honest degraded states |
| M6 "It ships" | 6–7 | Optional depth (if any), verified acceptance matrix, demo script, final docs |

Suggested pacing (one developer, part-time): M1 ≈ ½ week, M2 ≈ ½ week, M3 ≈ ½ week, M4 ≈ ½ week,
M5 ≈ 1 week, M6 ≈ ½ week. Estimates only; the gates matter, not the calendar.

---

## 11. Documentation consistency checklist (Phase 0 and Phase 7)

| # | Check | Where it fails loudly |
|---|---|---|
| 1 | Every FR/NFR id used elsewhere exists in `PROJECT_SPECIFICATION.md` §5 | Dangling reference |
| 2 | Every P-* referenced by number exists in §6 with the same default | Two different "default intervals" |
| 3 | Every metric column in the API exists in the schema and vice versa (except documented derived fields) | `mem_percent` vs storage |
| 4 | Metric ids identical in rules, API, and DB `CHECK` | Event rejected by SQLite |
| 5 | Units identical across collection, API, dashboard, and report | MiB vs MB |
| 6 | Retention, bucket cap, and gap factor agree in all four documents | Query silently limited |
| 7 | Test ids referenced by phases exist in `TESTING_PLAN.md` | Untestable criterion |
| 8 | Every open decision appears in both the spec and `DECISIONS.md` with the same status | Silent assumption |
| 9 | `CHANGELOG.md` reflects the documents' current version | Stale history |
| 10 | No document claims a measurement that `TESTING_PLAN.md` does not record | Unsupported claim |

---

## 12. What is explicitly not scheduled

| Not scheduled | Why |
|---|---|
| Docker/container packaging | Adds an environment the demo does not need (`DEPLOYMENT.md` §8 explains the optional path) |
| CI pipeline | Optional; tests are run locally as phase gates |
| Authentication / remote access | Out of scope (specification §3.2) |
| Multi-host aggregation | Out of scope (OE-09, not planned) |
| Full-text log analysis or tracing | Unrelated to the objectives |
| Mobile/responsive redesign beyond the documented breakpoints | Not required |
