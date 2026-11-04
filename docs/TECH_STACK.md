# Technology Stack

| Field | Value |
|---|---|
| Document status | Draft for review |
| Version | 0.1.0 |
| Depends on | `PROJECT_SPECIFICATION.md` (scope, requirements, parameters P-01…P-32, guard constants C-01…C-03) |
| Last updated | 2026-10-25 |

This document records **what** the project is built with and **why**, including the alternatives that were
rejected. A technology is only listed as selected if the project actually needs it for a requirement in
`PROJECT_SPECIFICATION.md` §5; anything else was rejected as unnecessary complexity.

Selection criteria, applied to every candidate:

| Criterion | Weight | Meaning |
|---|---|---|
| Feasibility | High | Can one student implement and debug it inside the course timeline on Windows? |
| Correctness of OS data | High | Does it expose real kernel counters with honest semantics? |
| Maintainability | Medium | Readable, typed, testable, small surface area |
| Performance | Medium | Meets NFR-01/03/04 without tuning |
| Course suitability | High | Explainable in an OS report; no magic; defensible in a viva |
| Operational simplicity | Medium | One process, no external services, offline demo |

---

## 1. Summary of selections

| Layer | Selection | Version policy | Replaces / rejected alternatives |
|---|---|---|---|
| Language | **Python** 3.11–3.13 | `>=3.11,<3.14` | C/C++, Go, Node/TypeScript, Java |
| Metrics source | **psutil** | `>=7.0,<8.0` (verified 7.2.2) | Hand-written platform code, `/proc` parsing only, `wmi`, `pywin32`, `nvidia-smi`-style shells |
| Storage | **SQLite** (stdlib `sqlite3`) | bundled with Python | PostgreSQL, InfluxDB/TimescaleDB, CSV/JSON files, Parquet, Redis |
| Data access | **Hand-written SQL** with a thin repository module | — | SQLAlchemy / ORM, Alembic, pandas |
| HTTP API | **FastAPI** + **Uvicorn** | `fastapi>=0.115`, `uvicorn>=0.30` (verified locally: fastapi 0.128.0, uvicorn 0.40.0, pydantic 2.12.5) | Flask, Django, stdlib `http.server`, gRPC |
| Frontend | **Vanilla ES2020 + HTML/CSS, no build step**, **Chart.js v4** vendored locally | `chart.js` 4.x pinned file | React/Vue/Svelte + bundler, Streamlit, Grafana, Plotly Dash |
| Charts transport | **HTTP polling** every P-04 ms | — | WebSocket, Server-Sent Events |
| Config | **TOML** via stdlib `tomllib` (3.11+) | — | YAML (needs PyYAML), JSON (no comments), `.env` only, `argparse`-only |
| Tests | **pytest** + **httpx** (FastAPI `TestClient`) | `pytest>=8`, `httpx>=0.27` | `unittest`, manual QA |
| Lint/format | **ruff** | `ruff>=0.6` | flake8 + black + isort |
| Packaging | `pyproject.toml` + `requirements.txt`, run as `python -m resmon` | — | Docker-first, PyInstaller exe, `setup.py` |
| Process model | **One process**: collector thread + Uvicorn in the main thread; split modes for debugging | — | Two services + message queue, cron + serverless |

Runtime dependencies: **three** (`psutil`, `fastapi`, `uvicorn`) plus transitive `pydantic`, `starlette`,
`click`, `h11`, `anyio`. Frontend: **zero** npm dependencies at build time; one pinned JS file shipped in
the repository.

---

## 2. Language: Python

### 2.1 Comparison

| Option | Pros | Cons (for this project) | Verdict |
|---|---|---|---|
| **Python 3.11+** | `psutil` is the reference cross-platform metrics library; stdlib `sqlite3`, `tomllib`, `threading`; fastest to a correct result; readable for an OS report | GIL limits true multicore parallelism (irrelevant: one sampling thread); ~30–40 MB RAM overhead and slower startup than C | **Selected** |
| C / C++ | Lowest overhead, closest to the kernel | Windows performance counters need PDH/`NtQuerySystemInformation` per metric; a web UI is a large extra effort; memory-safety risk under time pressure | Rejected: effort dominates; adds no OS insight the report lacks |
| Go | Single static binary, good concurrency | No `psutil`-equivalent coverage on Windows (`gopsutil` exists but disk/per-process gaps are similar); UI still needs JS; extra language for a Python-taught course | Rejected: no requirement needs a binary |
| Node.js / TypeScript | One language for UI + server | System metrics on Windows via native addons or `wmic`/PowerShell shelling — slow, fragile, and hard to justify in an OS report | Rejected |
| Java | Cross-platform management beans (`OperatingSystemMXBean`) | Verbose; disk/network counters need `com.sun.management` internals or JNA; heavy for a course demo | Rejected |
| Rust | Fast, safe, `sysinfo` crate | Longer implementation time; UI unchanged; steep for the grading context | Rejected |

### 2.2 Why Python is the right call here

1. **The hard part is not the language.** It is getting correct, unit-consistent, platform-aware metrics and
   a coherent history. Python removes the platform plumbing cost and leaves the effort for correctness.
2. **`psutil` maps to OS primitives, which is what the report needs to discuss.** Each call is documented and
   traceable to a kernel counter, so the "where does this number come from" section of the report is real.
3. **The standard library covers storage, config, and concurrency** (`sqlite3`, `tomllib`, `threading`), so
   the dependency budget stays at three runtime packages.
4. Cost accepted: higher memory footprint and less precise short-interval CPU timing than C. Both are
   quantified as targets (NFR-01) and measured, not assumed.

Supported interpreters: **3.11, 3.12, 3.13**. `3.11` is the floor because `tomllib` (stdlib TOML reading)
arrives there. The reference environment is **3.13.5**.

---

## 3. Metrics source: psutil

| Option | Assessment |
|---|---|
| **psutil** | One API for CPU, memory, disk, network on Windows/Linux/macOS; actively maintained; returns cumulative counters, which is exactly the pedagogical model the project teaches (rates from deltas). Verified locally: `cpu_percent`, `virtual_memory`, `swap_memory`, `disk_io_counters(perdisk=)`, `disk_usage`, `net_io_counters(pernic=)`, `cpu_times_percent`, `boot_time`, `disk_partitions`. | 
| Direct `/proc` parsing | Great for Linux, teaches the source directly, but does nothing on Windows — the primary platform. Would need two implementations. |
| `pywin32` / PDH wrappers | Windows-only, lower-level, far more code, no cross-platform story. |
| `wmi` module | Slow (COM queries per call), needs the WMI service, frequently blocked; unsuitable for 1 Hz sampling. |
| Shelling out to `typeperf`/`wmic` | Process spawn per sample costs tens of ms and CPU — violates NFR-01; parsing output is brittle. |
| `prometheus_client` + node_exporter | Pulls in a metrics server and a separate exporter binary; wrong shape for a self-contained course project. |

**Selected: psutil 7.x.** Justification of the specific counters used, with formulas and caveats, is in
`RESOURCE_COLLECTION.md`. Two psutil facts are load-bearing and were verified on the reference machine:

- `cpu_percent(interval=None)` returns `0.0` on its first call and needs a prior reading (→ priming, RC-07).
- `getloadavg()` returns zeros on Windows (→ load average is not a metric, L-05).

Known gaps accepted and handled as degraded states: macOS disk I/O is unimplemented (L-06); per-process
disk/network I/O is unavailable portably (L-07).

---

## 4. Storage: SQLite

### 4.1 Comparison

| Option | Strengths | Why not (here) | Verdict |
|---|---|---|---|
| **SQLite (WAL)** | Zero-install, file-based, transactional, stdlib driver, SQL for ranges and bucketing, backup = copy one file | Single writer; not a networked DB | **Selected** |
| PostgreSQL | Real concurrency, rich types | Needs a server install and a service on the demo machine for a single-user, single-machine tool; nothing in the requirements needs it | Rejected: infrastructure without a requirement |
| InfluxDB / TimescaleDB | Purpose-built time series, retention policies, downsampling | External service, extra language/API, overkill at ~17 k rows/day (5 s default) or ~86 k at 1 s; harder to explain in an OS report than SQL | Rejected |
| Flat files (CSV/JSONL) | Trivial append | No indexed range queries, no transactional safety, retention/deletion is manual, concurrency is fragile | Rejected: query and pruning needs are real |
| Parquet/DuckDB | Excellent analytical performance | Read-mostly columnar model is a poor fit for frequent small appends; DuckDB adds a dependency and a very different concurrency story | Rejected |
| Redis / in-memory only | Fast live path | Volatile — FR-06 and OBJ-2 require durable history | Rejected |

### 4.2 Engineering choices inside SQLite

| Choice | Setting / decision | Reason |
|---|---|---|
| Journal mode | `PRAGMA journal_mode = WAL` | Readers (API) never block the writer (collector) |
| Synchronization | `PRAGMA synchronous = NORMAL` | With WAL this is durable against process crashes; keeps the per-sample write cost low at any supported interval. Documented trade-off: a power loss may lose the last transactions |
| Busy handling | `PRAGMA busy_timeout = 5000` | Short waits instead of immediate `SQLITE_BUSY` |
| Timestamps | `INTEGER` epoch ms UTC | Arithmetic in SQL, no timezone ambiguity (§7) |
| Schema version | `PRAGMA user_version` | Cheap, built-in migration marker — no Alembic |
| Data access | Hand-written SQL in `storage/repository.py` | The schema is small (3 tables); an ORM would hide the queries the report needs to explain |
| Row shape | One **wide** `samples` table | One insert per sample; charts need all four metrics together; avoiding joins keeps the hot path trivial |
| Aggregation | **Query-time** `GROUP BY ts_ms / bucket_ms` | No rollup tables or background jobs to maintain. A 1-hour chart reads ≤ 720 rows before grouping at the 5 s default (3600 at 1 s) — measured against NFR-04 |

Details: `DATABASE_DESIGN.md`.

---

## 5. HTTP API: FastAPI + Uvicorn

### 5.1 Comparison

| Option | Pros | Cons | Verdict |
|---|---|---|---|
| **FastAPI + Uvicorn** | Typed models via Pydantic; automatic OpenAPI schema; `TestClient` for fast integration tests; native `async`; tiny app definition; ASGI server is production-safe enough for localhost | Two packages, `pydantic` transitive; async adds concepts a student may not need | **Selected** |
| Flask | Simplest mental model; huge familiarity | Sync-only dev server is single-threaded by default; blocking SQLite + psutil calls in request handlers need care; no built-in schema/test client; extra extension for async | Rejected narrowly: FastAPI's schema and test story is worth more than Flask's smaller surface |
| Django | Batteries included, admin | ORM, migrations, templates, middleware for a 7-endpoint API — disproportionate | Rejected |
| stdlib `http.server` | No dependencies | Manual routing, manual JSON, no validation, single-threaded, poor defaults — more code, more bugs | Rejected |
| gRPC | Strong contracts | Browser clients need a proxy; heavier tooling; no benefit here | Rejected |

### 5.2 Why FastAPI specifically earns its place

1. **Contract documentation:** `API_SPECIFICATION.md` can be cross-checked against the generated OpenAPI
   document (`/openapi.json`), which removes a whole class of documentation drift.
2. **Validation for free:** range/limit/bucket parameters are checked by declared types, so E-14/E-15
   behaviors come from the framework rather than hand-written `if` pyramids.
3. **Testability:** `TestClient` runs the ASGI app in-process with no port, no sleep, no network — the basis
   of the deterministic tests required by NFR-13.
4. **Concurrency shape matches the design:** async request handlers let many polling browsers coexist with
   the sampling thread cheaply.

### 5.3 Honest limitation

SQLite calls and `psutil.process_iter()` are **blocking**. They are executed directly in handlers, which is
acceptable and deliberate at this scale (a single local user, indexed reads of ≤ 1200 points, a 1 s
process-list cache). If latency targets are missed, the documented next step is
`await anyio.to_thread.run_sync(...)` — a localized change, not an architecture change. This is recorded as
a trade-off, not a claim that blocking I/O is free.

Uvicorn runs with **one worker** (`--workers 1`) because the collector runs inside the same process; multiple
workers would duplicate the collector and corrupt the sampling cadence.

---

## 6. Visualisation: vanilla JavaScript + Chart.js, no build step

### 6.1 Comparison

| Option | Pros | Cons | Verdict |
|---|---|---|---|
| **HTML/CSS + ES2020 modules + Chart.js 4 (vendored)** | No Node/npm/bundler; works offline; canvas rendering is smooth at one update every few seconds and copes with a 1 s demo interval; ~200 KB one file; the dashboard is readable as plain source, which matters when defending the project | UI code is more manual than with a framework | **Selected** |
| React/Vue/Svelte + Vite | Component model, state management | Adds Node toolchain, lockfile, build output, and deployment steps that have nothing to do with OS concepts; violates "evaluate simpler alternatives first" | Rejected: complexity without a requirement |
| Streamlit | Very fast to a chart | Rerun-the-script model re-executes collection-adjacent code, awkward live updates, little control over layout, hides the data flow | Rejected |
| Plotly Dash | Good charts | Same server-driven rerender model; heavy dependency set; the browser is doing the same work | Rejected |
| Grafana + Prometheus | Excellent dashboards, no UI code | Turns the project into a configuration exercise; the monitoring logic becomes someone else's product; two extra services; nothing left to demonstrate about the OS | Rejected: defeats the project's purpose |
| `matplotlib` animation / desktop Tk window | Pure Python, no browser | Poor interactivity, blocking redraws, not a "dashboard", harder to demonstrate history windows | Rejected |
| Plain SVG drawn by hand | Full control, no dependency | Reimplementing axes, tooltips, legends; more code and more bugs than Chart.js | Rejected |

### 6.2 Chart.js specifics

- **Version pinned to 4.x**, file committed at `resmon/api/static/vendor/chart.umd.min.js`, loaded with a
  relative `<script>` tag. No CDN at runtime (NFR-10: offline demo).
- Chart.js is chosen over ECharts/Plotly mainly on **size and license clarity** (MIT) and because
  `update()` with `animation: false` is the straightforward way to append a point per refresh without
  re-rendering artifacts.
- Charts use `decimation`/manual downsampling server-side, so the client never receives more than
  P-10 points per series.

### 6.3 Transport: polling, not WebSocket

| Option | Assessment |
|---|---|
| **HTTP polling (`GET /api/v1/samples?…` every P-04)** | Stateless, trivially resumable after laptop sleep, works through any proxy, testable with `curl`, no per-client server state, one code path for live **and** history. At 1 Hz with ≤ 4 series this costs a few requests per second on loopback. |
| WebSocket | Genuinely push-based and lower latency, but needs connection lifecycle, reconnection/backoff, heartbeat, and per-client state; its advantage at a 1 s display granularity is invisible. |
| SSE | Simpler than WebSocket and one-way (sufficient), but still connection lifecycle + a second data path in addition to history polling. |
| Long polling | Worst of both: complexity without push guarantees. |

**Decision:** polling. If the UI ever needs sub-second updates, the documented extension point is an SSE
endpoint that reuses the same sample serializer. Recorded as D-004 in `DECISIONS.md`.

---

## 7. Configuration: TOML via stdlib `tomllib`

| Option | Verdict |
|---|---|
| **TOML file (`config.toml`), defaults in code, `tomllib` to read** | Selected: comments allowed, typed values, stdlib in 3.11+, zero dependency, readable in the report |
| YAML | Rejected: requires `PyYAML`; indentation errors are a common demo failure |
| JSON | Rejected: no comments; trailing-comma mistakes |
| `.env` only | Rejected: flat namespace, everything becomes a string |
| Environment variables only | Kept as a **narrow override** for `RESMON_DB_PATH`, `RESMON_HOST`, `RESMON_PORT`, `RESMON_LOG_LEVEL` so the app can be relocated in a demo without editing files |
| CLI flags only | Kept for one-off overrides (`--interval-ms`, `--port`); precedence documented in `DEPLOYMENT.md` |

Precedence (normative): **CLI flag > environment variable > `config.toml` > built-in default.**

`tomllib` is read-only, which is correct here: the application never rewrites the user's config file.

---

## 8. Testing and quality tooling

| Tool | Role | Reason |
|---|---|---|
| **pytest** | Unit + integration tests | Fixtures, parametrisation, readable assertions; the de-facto standard |
| **httpx** (via FastAPI `TestClient`) | API tests without a socket | Deterministic, fast, no port conflicts |
| **ruff** | Lint + format | Single fast tool instead of flake8 + black + isort |
| **coverage** (`pytest-cov`) | Coverage gate NFR-12 | Objective phase gate |
| Browser DevTools | Manual UI checks | No browser automation dependency; UI is verified by DOM-level assertions where practical (`TESTING_PLAN.md` §3.4) |

Deliberately **not** used: Selenium/Playwright (adds a browser-automation toolchain and flaky timing for a
project whose correctness lives in the collector/storage layer), tox/nox (single interpreter target), CI
matrix (optional, not required for grading).

---

## 9. Dependency policy

1. Every runtime dependency must map to a requirement in `PROJECT_SPECIFICATION.md` §5. If it cannot, it is
   rejected and the reason recorded here.
2. Prefer the standard library: `sqlite3`, `tomllib`, `threading`, `logging`, `argparse`, `dataclasses`,
   `csv`, `pathlib`, `datetime`.
3. Pin major versions in `requirements.txt`; pin the exact Chart.js file by committing it.
4. No dependency may require administrative installation (no drivers, services, or system packages).
5. A new dependency requires a `DECISIONS.md` entry with the rejected alternatives.

### `requirements.txt` (target)

```
psutil>=7.0,<8.0
fastapi>=0.115,<1.0
uvicorn>=0.30,<1.0
```

### `requirements-dev.txt` (target)

```
pytest>=8.0,<9.0
httpx>=0.27,<1.0
pytest-cov>=5.0,<7.0
ruff>=0.6
```

No `pandas`, `numpy`, `matplotlib`, `requests`, `SQLAlchemy`, or `python-dotenv`: each has a specific job
that stdlib code already does here, and each would blur what the report is actually demonstrating.

---

## 10. Platform support of the chosen stack

| Capability | Windows 10/11 | Linux | macOS |
|---|---|---|---|
| CPU / RAM / swap | psutil counters | psutil → `/proc` | psutil |
| Disk throughput | psutil `PhysicalDriveN` counters (L-03) | psutil → `/proc/diskstats` | **unavailable** (L-06) |
| Disk space | `disk_usage` per partition | same | same |
| Network throughput | psutil, includes virtual NICs; loopback not counted on Windows 11 (L-04) | psutil → `/proc/net/dev` | psutil |
| Load average | not used (L-05) | supported | supported |
| Elevation required | no (system metrics) | no | no |
| Performance counters used by psutil | PDH / `NtQuerySystemInformation` | `/proc` files | Mach host statistics |

---

## 11. Why the architecture stays at one process

| Option | Assessment |
|---|---|
| **One process: collector thread + Uvicorn main thread, shared SQLite** | Selected. One command to run, one log file, one DB, no IPC to debug; the thread boundary is the only concurrency concept the report must explain. |
| Separate collector and API processes | Cleaner separation and survives API restarts, but requires two terminals (or a supervisor), two log streams, and explicit "is the collector running?" handling for a single-user demo. Available as an opt-in pair of CLI commands (`collect`, `serve`) for debugging — not the default. |
| Collector + message broker (Redis/Celery) | Adds a service and a failure mode for a low-rate single-machine workload — rejected as unnecessary. |
| Cron/Windows Task Scheduler sampling | Loses sub-minute resolution, no in-memory live buffer, and pays a cold-start cost per run — rejected. |

The default is `python -m resmon run`; `python -m resmon collect` and `python -m resmon serve` exist so the
components can be demonstrated independently, and both modes use the same modules.

---

## 12. Selected stack at a glance

```
Python 3.11–3.13
├── psutil 7.x            metrics (kernel counters, per-platform backends)
├── sqlite3 (stdlib)      durable history, WAL, query-time bucketing
├── tomllib (stdlib)      configuration
├── threading (stdlib)    sampling loop isolated from the event loop
├── FastAPI + Uvicorn     REST API + static dashboard, OpenAPI contract
└── HTML/CSS/ES2020
    └── Chart.js 4 (vendored, MIT)   four canvas charts, no build step
Tests: pytest, httpx | Quality: ruff, pytest-cov
```

Rejected architecture-level additions, for the record: message queue, ORM, migration framework, container
orchestration, auth provider, metrics TSDB, alerting SaaS, frontend framework and bundler, browser automation.
Each was rejected because no requirement in the specification needs it, and each would add a failure mode that
the project would then have to document instead of the OS behaviour it is meant to explain.
