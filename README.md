# Real-Time System Resource Monitoring and Performance Visualization

A local, self-hosted monitor for **one machine**: it samples CPU utilization, RAM usage, disk I/O, and network
throughput; stores every sample in SQLite; draws live and historical charts in a browser; and flags abnormal
resource consumption as auditable episodes.

Course project for Operating Systems. The design deliberately keeps the OS mechanics visible — where each number
comes from, why rates require two counter readings, and what happens when a counter resets or the machine
sleeps.

---

## Project status

> **Documentation phase — implementation has not started.**
> The repository currently contains the complete specification set and **no application code**. Nothing here is
> runnable yet; the commands in §Quickstart become valid at the phase noted beside them.

| Item | State |
|---|---|
| Requirements, scope, acceptance criteria | Defined (`PROJECT_SPECIFICATION.md`) |
| Technology stack | Selected and justified (`TECH_STACK.md`) |
| Architecture, schema, API, dashboard, detection | Specified |
| Implementation plan | Phased with completion criteria (`IMPLEMENTATION_PLAN.md`) |
| Test plan | Case catalogue written, no case executed (`TESTING_PLAN.md`) |
| Application code | **Not started** (`resmon/` does not exist yet) |
| Open decisions | **None** — all six (O-01…O-06) closed as D-025…D-030. Only D-014's threshold calibration is `Pending`, because it needs measurement in Phase 3 |
| Documentation audit | Complete; findings, corrections, and decision resolutions recorded in `CHANGELOG.md` |

The next step is **Phase 1 — collection core**, once the audit findings are approved.

---

## What the finished tool will do

| Capability | Detail |
|---|---|
| Measure | CPU % (whole machine), RAM used/available/total, swap, disk read/write throughput, disk occupancy, network sent/received |
| Remember | Every sample in SQLite with a UTC millisecond timestamp, plus collector-run records so gaps are explainable |
| Show | A browser dashboard: four KPI tiles, four live charts, a window selector (5 m / 15 m / 1 h / 6 h / 24 h), an anomaly banner, and an event list |
| Notice | Static thresholds and a rolling z-score, producing episodes with start, end, peak, severity, and the rule that fired |
| Degrade honestly | A metric the platform cannot provide is shown as "unavailable" with a reason — never as `0` |

Defaults: sample every **5 s** (1 s is supported for controlled demonstrations), keep raw samples **7 days**,
serve on **http://127.0.0.1:8000**. All values are configurable (`config.example.toml` documents every key).

Minimal architecture (full version in `SYSTEM_ARCHITECTURE.md`):

```
OS counters ──▶ collector thread (psutil, 5 s default) ──▶ SQLite (WAL: samples, anomaly_events, collector_runs)
                                                      ▲
                                    FastAPI (read-only /api/v1) ──▶ browser dashboard (Chart.js)
```

---

## Technology stack (summary)

| Layer | Choice | Why (short) |
|---|---|---|
| Language | Python 3.11–3.13 | One codebase, direct access to kernel counters via psutil |
| Metrics | psutil 7.x | Cross-platform counters, no elevation |
| Storage | SQLite (stdlib, WAL) | Durable history, zero install, SQL for ranges and bucketing |
| API | FastAPI + Uvicorn | Typed contract, generated OpenAPI, in-process tests |
| UI | HTML/CSS/ES2020 + Chart.js 4 (vendored) | No build step, works offline, readable source |
| Update transport | HTTP polling (5 s default, matching sampling) | Stateless, resumable, one path for live and history |

Runtime dependencies: `psutil`, `fastapi`, `uvicorn`. No Node.js, no database server, no cloud service. Full
comparison and rejected alternatives: `TECH_STACK.md`.

---

## Quickstart (target state, not runnable yet)

Once Phase 4 lands, these commands are the whole setup:

```bash
python -m venv .venv
source .venv/Scripts/activate      # Windows (Git Bash); Linux/macOS: source .venv/bin/activate
python -m pip install -r requirements.txt

python -m resmon probe --count 3      # Phase 1: verify metrics, no DB, no browser
python -m resmon run                  # Phase 2 samples only; Phase 4 adds the dashboard
```

Then open **http://127.0.0.1:8000**.

| Command | Available from | Purpose |
|---|---|---|
| `resmon probe [--count N] [--json]` | Phase 1 | Print readings without touching the database |
| `resmon collect` | Phase 2 | Collect and store only (no HTTP) |
| `resmon run` | Phase 2 (collector) / Phase 4 (dashboard) | Collect, and from Phase 4 serve the dashboard |
| `resmon serve` | Phase 4 | Serve the dashboard from an existing database |
| `resmon db init / stats / prune / check` | Phase 2 | Diagnose and maintain the database |

Detailed setup, configuration reference, and troubleshooting: `DEPLOYMENT.md`.

---

## Repository layout

```text
.
├── PROJECT_SPECIFICATION.md   ← master source of truth
├── TECH_STACK.md
├── SYSTEM_ARCHITECTURE.md
├── RESOURCE_COLLECTION.md
├── DATABASE_DESIGN.md
├── DASHBOARD_SPECIFICATION.md
├── ANOMALY_DETECTION.md
├── API_SPECIFICATION.md
├── IMPLEMENTATION_PLAN.md
├── TESTING_PLAN.md
├── DEPLOYMENT.md
├── DECISIONS.md
├── CHANGELOG.md
├── README.md
└── (planned) resmon/  tests/  scripts/  config.example.toml  requirements*.txt  pyproject.toml
```

`data/` (database) and `logs/` (application logs) are created at runtime and are never committed.

---

## Documentation map

Start with the specification; it wins every disagreement.

| Document | Read it when you need… |
|---|---|
| [`PROJECT_SPECIFICATION.md`](PROJECT_SPECIFICATION.md) | Scope, requirements (FR/NFR), defaults (P-01…P-32), unit conventions, acceptance criteria, edge cases |
| [`TECH_STACK.md`](TECH_STACK.md) | Why these technologies, and which alternatives were rejected |
| [`SYSTEM_ARCHITECTURE.md`](SYSTEM_ARCHITECTURE.md) | Components, threading model, data flow, failure behavior |
| [`RESOURCE_COLLECTION.md`](RESOURCE_COLLECTION.md) | The exact psutil call, formula, unit, and caveat for every metric |
| [`DATABASE_DESIGN.md`](DATABASE_DESIGN.md) | Tables, indexes, queries, retention, migrations |
| [`DASHBOARD_SPECIFICATION.md`](DASHBOARD_SPECIFICATION.md) | Screens, panels, states, formatting, accessibility |
| [`ANOMALY_DETECTION.md`](ANOMALY_DETECTION.md) | Rule definitions, state machine, severity, calibration, limitations |
| [`API_SPECIFICATION.md`](API_SPECIFICATION.md) | Endpoints, payloads, error envelope, guarantees |
| [`IMPLEMENTATION_PLAN.md`](IMPLEMENTATION_PLAN.md) | Phase order, deliverables, completion criteria |
| [`TESTING_PLAN.md`](TESTING_PLAN.md) | Test cases by ID, measurement methods, evidence log |
| [`DEPLOYMENT.md`](DEPLOYMENT.md) | Install, configuration, run modes, operations, troubleshooting |
| [`DECISIONS.md`](DECISIONS.md) | What was decided, what was rejected, what is still open |
| [`CHANGELOG.md`](CHANGELOG.md) | Version history of code and docs |

---

## Key defaults and conventions

| Convention | Value |
|---|---|
| Sampling interval | **5000 ms** default; 1000 ms for demonstrations (allowed 500–10000 ms) |
| Timestamps | Epoch **milliseconds, UTC**; displayed in local time |
| Stored units | Percent for CPU, **bytes** for memory/disk space, **bytes/s** for I/O |
| Displayed units | Percent, binary `GiB`/`MiB`, `MiB/s` |
| Missing data | `NULL`/`null`/"unavailable" — never `0` |
| Retention | Samples 7 days; anomaly events and run records 90 days |
| Anomaly triggers | CPU 85 %, RAM 90 %, disk 20 MiB/s, network 5 MiB/s sustained 3 samples (15 s at the default); CPU z-score ≥ 3 against a 300-sample baseline (25 min to fill) |
| Series cap | 1200 points per chart (server-side bucketing) |

All of these are explained in context in the specification; the defaults above are not tunable by the UI.

---

## Platform support

| Platform | Status |
|---|---|
| **Windows 10/11 (x86-64)** | Primary; fully supported and acceptance-tested |
| Linux (x86-64) | Supported (same code, `/proc` backends) |
| macOS | Best effort; **disk I/O unavailable** by platform limitation and shown as such |
| Containers/WSL2 | Works, but metrics describe the container/VM view; cgroup-aware collection is out of scope |

Known platform limitations (each with a defined behavior): `PROJECT_SPECIFICATION.md` §4.2.

---

## Roadmap

| Phase | Outcome | Gate |
|---|---|---|
| 0 | Documentation and scaffolding | Docs consistent; CLI skeleton; lint clean |
| 1 | Collection core (`probe`) | Correct units, gap/reset handling, overhead ≤ 1 % of one core |
| 2 | Historical storage | Rows at the configured interval, kill-safe, bounded growth, retention works |
| 3 | Anomaly detection | One injected overload → exactly one auditable episode |
| 4 | HTTP API | Contract + latency tests pass |
| 5 | Dashboard | Live charts, history windows, anomaly bands, honest degraded states |
| 6 | Optional enhancements | Gated; only if the essential path is green |
| 7 | Hardening and submission | All acceptance criteria evidenced; demo script; docs synced |

Details and per-phase completion criteria: `IMPLEMENTATION_PLAN.md`.

---

## Contributing / working on this project

1. Read the relevant document(s) **before** writing code; each phase lists what to read.
2. Implement in phase order; do not start visualization before collection and storage pass their gates.
3. Run `pytest -q` and `ruff check .` before declaring anything done.
4. If a decision changes: update `PROJECT_SPECIFICATION.md` first, then the affected documents, then add a
   `DECISIONS.md` entry and a `CHANGELOG.md` line.
5. Never weaken a test, hide a `NULL`, or quote an unmeasured number.

---

## License

**MIT** (D-030). A root-level `LICENSE` file with the standard MIT text is required; its copyright-year/holder
line must be supplied by the project owner, so it is tracked as a Phase 0 deliverable rather than committed with
a placeholder name. Until that file exists, treat the repository as "all rights reserved" for course submission
purposes. Third-party components keep their own licences: psutil (BSD-3-Clause), Chart.js (MIT, vendored with
its notice). No legal review has been performed.

## Acknowledgements

Built on [psutil](https://github.com/giampaolo/psutil) (BSD-3-Clause) and [Chart.js](https://www.chartjs.org/)
(MIT). Both are used within their licenses; Chart.js is vendored locally to keep the dashboard offline-capable.
