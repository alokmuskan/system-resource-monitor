# Changelog

All notable changes to this project are documented here. Format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions follow [Semantic Versioning](https://semver.org/).

Two things are tracked: the **application** and the **documentation set**. Documentation-only releases are
labelled explicitly, because a version number that implies working software when none exists would be misleading.

---

## [Unreleased]

Nothing implemented yet. Planned work, in order (see `IMPLEMENTATION_PLAN.md`):

- Phase 1 — collection core (`resmon probe`): CPU, memory, disk I/O, disk space, network, with priming, gap and
  counter-reset handling.
- Phase 2 — historical storage: SQLite schema v1, collector loop, run records, retention pruning.
- Phase 3 — anomaly detection: static thresholds + rolling z-score, episode persistence, calibration.
- Phase 4 — HTTP API: `/health`, `/system`, `/samples`, `/samples/latest`, `/events`, `/events/{id}`, `/summary`.
- Phase 5 — dashboard: four live charts, KPI tiles, window selector, anomaly bands, degraded states.
- Phase 6 — optional (gated): top processes, CSV export, per-core CPU, per-interface network.
- Phase 7 — hardening, acceptance evidence, demo script, documentation sync.

---

## [0.1.0] — 2026-10-25

**Documentation release. No application code exists in this version.**

### Added

- `PROJECT_SPECIFICATION.md` — problem statement, objectives, scope (in/out), target OS matrix, 21 functional and
  13 non-functional requirements, 9 optional enhancements, 32 numbered defaults (P-01…P-32), unit/timestamp/data
  conventions, retention rules, 12 acceptance criteria, 18 edge cases, 10 risks, 6 open decisions.
- `TECH_STACK.md` — evaluated alternatives and selections for language, metrics source, storage, API, frontend,
  transport, configuration, and testing, with rejected options and dependency policy.
- `SYSTEM_ARCHITECTURE.md` — component responsibilities, package layout, concurrency model, collector loop
  pseudocode, data-flow and startup/shutdown diagrams, failure-behavior matrix, performance budget, security
  posture, extensibility points.
- `RESOURCE_COLLECTION.md` — per-metric psutil call, formula, unit, precision, platform caveat, and 13 normative
  collection rules (RC-01…RC-13), plus worked examples.
- `DATABASE_DESIGN.md` — schema v1 DDL, indexes (including the partial unique index enforcing one open episode per
  rule+metric), PRAGMA policy, write/read paths, auto-bucketing, retention SQL, size model, migrations, backup.
- `DASHBOARD_SPECIFICATION.md` — layout, panels, four charts, anomaly banner and event list, polling schedule with
  per-window refresh floors, explicit state matrix, formatting, accessibility, performance budget.
- `ANOMALY_DETECTION.md` — definition of "abnormal", threshold and z-score rules, episode state machine,
  severity rules, gap/warmup behavior, persisted detail format, calibration procedure, known limitations.
- `API_SPECIFICATION.md` — seven endpoints with parameters, payloads, error envelope, client guarantees,
  versioning policy, and the reason a separate API service is not needed.
- `IMPLEMENTATION_PLAN.md` — eight phases with dependencies, deliverables, completion criteria, risks, milestone
  sequence, and a documentation consistency checklist.
- `TESTING_PLAN.md` — test strategy, fixtures, 84 numbered cases across unit/integration/API/UI/E2E/performance/
  platform levels, manual procedures, coverage targets, acceptance traceability, and an empty results log.
- `DEPLOYMENT.md` — install, full configuration reference, run modes, CLI reference, retention/backup/upgrade
  operations, optional autostart and container notes, troubleshooting table, demo checklist.
- `DECISIONS.md` — 21 decision records (D-001…D-021) covering stack, architecture, schema, detection, units, and
  process, plus the open-decision register.
- `README.md` — orientation, honest project status (no code), stack summary, target quickstart, documentation map,
  defaults table, platform support, roadmap.
- `CHANGELOG.md` — this file.

### Decisions worth highlighting

- **D-004** HTTP polling rather than WebSocket — stateless, resumable, and one code path for live and historical
  data at a 1 s display granularity.
- **D-008** One process (collector thread + Uvicorn) — with `collect`/`serve` split modes for debugging.
- **D-009/D-010** One wide `samples` table and query-time bucketing with a 1200-point cap — no rollup tables, no
  aggregation jobs.
- **D-011/D-012** Deterministic threshold + z-score hybrid with asymmetric hysteresis — explainable and testable;
  ML explicitly rejected.
- **D-013** Bytes and epoch-ms UTC stored; percentages derived; `NULL` never rendered as `0`.
- **D-019** Orphan episodes closed at startup with `shutdown_unknown` — no fabricated continuity across restarts.

### Resolved during review

- Threshold visibility for the UI → **D-016** (read-only `thresholds` in `/health`).
- Disk-space warning colours → **D-017** (display-only, not anomaly rules).
- Restart behavior for open episodes → **D-019** (close, do not continue).
- Configuration mechanism → **D-007** (TOML, four env overrides, documented precedence).
- Sample retention estimate corrected to ≈ 12 MB/day, storage bound set to 150 MB at 7 days (NFR-06), after
  row-size arithmetic showed the earlier 10 MB/day figure was optimistic.

### Known limitations of this release

- No code, no tests executed: every measurement in the documents is labelled as a target or an estimate.
- Platform claims verified against psutil 7.2.2 on Windows 11 only; Linux and macOS behavior is documented from
  psutil's contract and must be confirmed in Phase 1.
- Six decisions remain open (O-01…O-06) and are listed in `DECISIONS.md`; none blocks Phase 1 except O-06 (license),
  which blocks only repository metadata.

---

## Version numbering note

`0.1.0` marks the documentation baseline. The application will start at `0.1.0` in Phase 1 as well (its version
string lives in `resmon/__init__.py`), and `1.0.0` is reserved for the submission state in Phase 7, when all
acceptance criteria have recorded evidence. Documentation revisions that do not change decisions bump only this
file's entry, not the application version.
