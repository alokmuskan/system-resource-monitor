# System Architecture

| Field | Value |
|---|---|
| Document status | Draft for review |
| Version | 0.1.0 |
| Depends on | `PROJECT_SPECIFICATION.md` (FR/NFR, P-01…P-32, C-01…C-03), `TECH_STACK.md` (selected technologies) |
| Last updated | 2026-10-25 |

---

## 1. Architectural summary

One Python process with **three internal responsibilities** and **two external boundaries**:

- **Collector** (a background thread) reads kernel counters at a fixed cadence, derives rates and
  percentages, evaluates anomaly rules, and appends rows to SQLite.
- **API + static server** (Uvicorn's event loop in the main thread) serves the dashboard files and a small
  read-mostly JSON API from the same SQLite database.
- **CLI** (main thread, before the server starts) selects a run mode, validates configuration, initialises
  the database, and starts/stops the components.

```
                 ┌────────────────────────── one Python process ──────────────────────────┐
                 │                                                                        │
  OS counters    │   ┌──────────────────────┐        ┌───────────────────────────────┐    │
  (kernel)  ────────▶│  Collector thread    │        │  Uvicorn event loop           │    │
                 │   │  every P-01 ms       │        │  (main thread)                │    │
                 │   │  psutil snapshots    │        │  FastAPI routes /api/v1/*     │    │
                 │   │  rate derivation     │        │  static files (HTML/JS/CSS)   │    │
                 │   │  anomaly detector    │        └──────────────┬────────────────┘    │
                 │   └───────┬──────────────┘                       │                     │
                 │           │ write (single writer)                │ read (per request)  │
                 │           ▼                                      ▼                     │
                 │   ┌──────────────────────────────────────────────────────────────┐    │
                 │   │  SQLite database  data/resmon.db   (WAL mode)                 │    │
                 │   │  samples · anomaly_events · collector_runs                   │    │
                 │   └──────────────────────────────────────────────────────────────┘    │
                 └────────────────────────────────────────────────────────────────────────┘
                                                              ▲
                                                              │ HTTP polling, 127.0.0.1:8000
                                                    ┌─────────┴──────────┐
                                                    │ Browser dashboard  │
                                                    └────────────────────┘
```

There is **no message broker, no separate agent service, no external database, and no cloud call**. The
database is the only coupling between the collector and the API, which is why either component can be run
alone for debugging (`resmon collect` / `resmon serve`).

---

## 2. Component responsibilities

| Component | Module(s) | Owns | Must never do |
|---|---|---|---|
| Configuration | `resmon/config.py` | Loading TOML + env + CLI overrides, validation, defaults | Touch the DB or the network |
| Metric snapshot | `resmon/collector/metrics.py` | Calling psutil, mapping to typed `Reading`, detecting unsupported metrics | Compute rates (needs two snapshots) |
| Rate derivation | `resmon/collector/rates.py` | Delta math over monotonic time, gap detection, counter-reset handling, clamping | Read psutil or the DB |
| Sampling loop | `resmon/collector/runner.py` | Cadence, priming, batch flush, ring buffer, error accounting, graceful stop | Serve HTTP or format JSON |
| Anomaly rules | `resmon/anomaly/rules.py` | Rule parameters (P-12…P-26), threshold and z-score evaluation per metric | Persist anything or know about HTTP |
| Anomaly state machine | `resmon/anomaly/detector.py` | Episode lifecycle (open/close), persistence decisions, warmup | Read psutil |
| Schema and migrations | `resmon/storage/db.py` | Connection setup, PRAGMAs, `CREATE TABLE`, `user_version` migration, prune job | Business logic |
| Queries | `resmon/storage/repository.py` | Inserts, range queries, bucketing, event queries, run records | Build HTTP responses |
| API contract | `resmon/api/schemas.py` | Pydantic models, units, serialisation (`ts_ms` + ISO string) | Touch psutil directly |
| API routes | `resmon/api/routes.py` | Parameter validation, status codes, error envelope, health/degraded state | Contain SQL strings |
| App wiring | `resmon/api/app.py` | FastAPI app, static mount, dependency injection of the repository | Start the collector implicitly |
| CLI / lifecycle | `resmon/cli.py`, `resmon/__main__.py` | Mode selection, signal handling, startup/shutdown ordering | Contain measurement logic |
| Dashboard | `resmon/api/static/*` | Rendering, polling schedule, client-side state, degraded UI | Compute rates or thresholds independently of the API |

Layering rule: **UI → API → repository → SQLite** and **collector → repository → SQLite**. The collector
never imports from `api/`; the API never imports from `collector/` except read-only helpers for health
reporting (last-sample age comes from the DB, not from the collector object).

---

## 3. Package layout

```
system-resource-monitor/
├── resmon/
│   ├── __init__.py            # __version__
│   ├── __main__.py            # python -m resmon
│   ├── cli.py                 # probe | run | collect | serve | db init|prune|stats
│   ├── config.py              # Config dataclasses, TOML + env + CLI precedence
│   ├── logging_setup.py       # rotating file + console handler
│   ├── collector/
│   │   ├── __init__.py
│   │   ├── metrics.py         # psutil snapshot → Reading
│   │   ├── rates.py           # deltas, gaps, resets, clamping
│   │   └── runner.py          # SamplingLoop thread, ring buffer, flush
│   ├── anomaly/
│   │   ├── __init__.py
│   │   ├── rules.py           # RuleSet, per-metric rules, severity
│   │   └── detector.py        # episode state machine + rolling windows
│   ├── storage/
│   │   ├── __init__.py
│   │   ├── db.py              # connect(), init_schema(), migrate(), prune()
│   │   └── repository.py      # insert_sample, query_series, events, runs
│   └── api/
│       ├── __init__.py
│       ├── app.py             # create_app(), static mount
│       ├── schemas.py         # SampleOut, SeriesOut, EventOut, HealthOut, ErrorOut
│       ├── routes.py          # /api/v1/*
│       └── static/
│           ├── index.html
│           ├── app.js
│           ├── styles.css
│           └── vendor/chart.umd.min.js
├── scripts/
│   ├── generate_load.py       # synthetic CPU/RAM/disk/network load for demos
│   └── demo_anomaly.py        # deterministic anomaly demo
├── tests/
│   ├── conftest.py            # temp DB, fake clock, fake psutil snapshots
│   ├── test_rates.py
│   ├── test_metrics.py
│   ├── test_detector.py
│   ├── test_db.py
│   ├── test_repository.py
│   ├── test_api.py
│   ├── test_static.py         # assets served locally, no CDN references
│   └── test_cli.py
├── data/                      # runtime database (git-ignored)
├── logs/                      # runtime logs (git-ignored)
├── config.example.toml
├── pyproject.toml
├── requirements.txt
└── <documentation: the 14 markdown files>
```

`data/` and `logs/` are created on first run if missing; both are git-ignored, with `.gitkeep` if needed.

---

## 4. Concurrency model

| Concern | Rule |
|---|---|
| Threads | Exactly **one** collector thread plus the main/event-loop thread. API handlers are **sync** functions, so FastAPI runs them in its worker thread pool. No other threads are created. |
| SQLite writer | The collector thread owns the **only** write connection, created inside that thread. It writes batches in one transaction per flush. |
| SQLite readers | API handlers open a **read-only** connection per request (`file:…?mode=ro` URI), use it, and close it. Cheap (tens of microseconds) and avoids cross-thread connection sharing (Python's `sqlite3` does not allow it by default). |
| No shared mutable state | The collector's in-memory ring buffer is **not** read by the API. The API reads the database, so there is no lock, no copy, and no torn state to reason about. |
| Startup order | Validate config → open/create DB → migrate → close stale runs and stale episodes → seed detector from DB → prime psutil → start prune job → start collector thread → **wait up to one interval + 1 s (max 10 s) for the first sample** (NFR-05 — ≈6 s at the 5 s default) → start Uvicorn. In `run` mode the dashboard normally finds a sample on its first poll; if none arrives within that window the server starts anyway and `/health` reports the stall, so a hung collector is diagnosable instead of blocking startup forever. |
| Shutdown order | Stop accepting requests → signal the collector thread → final flush → write `collector_runs.ended_at_ms` and `exit_reason` → close write connection. On `SIGKILL` none of this runs; WAL recovers (NFR-08) and the next start repairs the run record (E-10). |
| Blocking work in the event loop | Never: psutil calls happen only in the collector thread. API handlers touch only SQLite (indexed reads). `psutil` is not called by request handlers in v1 (top-process attribution, OE-01, would use a cached snapshot). |
| Cadence accuracy | Sleep until `next_deadline` computed from the monotonic clock, not `sleep(interval)`, so drift does not accumulate. If the loop falls behind by more than one interval, it skips missed ticks instead of running them back-to-back (E-02). |

### 4.1 Collector loop (pseudocode, normative)

```
prime_cpu_percent()                     # discard first value (L-01, RC-07)
t_prev = monotonic_ns(); counters_prev = read_counters()
while not stopped:
    next_deadline += interval_ns
    wait_until(next_deadline)           # monotonic; skip ticks if already past
    t_now = monotonic_ns()
    raw = read_counters()               # may partially fail (NFR-07)
    reading = derive(raw, counters_prev, t_now - t_prev)   # NULL if gap/unavailable
    sample = build_sample(reading, now_ms(), actual_interval_ms)
    buffered.append(sample)
    detector.observe(sample)            # may open/close episodes
    if buffer_age >= flush_interval_ms: flush(buffer)      # one transaction
    counters_prev, t_prev = raw, t_now
finally:
    flush(buffer)
    close_open_episodes(reason="shutdown_unknown")   # must be a legal end_reason (DATABASE_DESIGN §3)
    finish_run(exit_reason="signal")
```

The **live display path does not depend on the flush interval**: the API reads committed rows, and the flush
interval (default equal to P-01) bounds staleness. With the 5 s default and a per-sample flush, `latest` is at
most ~5 s old, and the dashboard polls at `max(refresh, interval)` = 5 s, so the newest sample is at most one
interval old when rendered — inside NFR-03's 7.5 s bound; the same reasoning gives ~1 s at the 1 s demo
interval. Batching exists only to make a slower interval cheaper; it is not a requirement. Default: flush
every sample.

### 4.2 Request path

```
Browser app.js
  ├─ GET /api/v1/samples/latest       every P-04 ms  → KPI tiles, live point
  ├─ GET /api/v1/samples?from&to&bucket every P-04 ms → four charts (one request, four series)
  ├─ GET /api/v1/events?status=open   every P-04 ms  → banner
  └─ GET /api/v1/health               every 5 s       → status bar
```

The live charts do **not** re-request history per second; `app.js` keeps its window and appends the newest
sample, refetching the window only when the range changes or the tab becomes visible again after being
hidden (E-16).

---

## 5. Data flow

### 5.1 Sample to chart

```mermaid
sequenceDiagram
    participant OS as OS kernel counters
    participant C as Collector thread
    participant DB as SQLite (WAL)
    participant A as FastAPI
    participant B as Browser (app.js)

    loop every P-01 ms
        C->>OS: psutil snapshot (CPU, RAM, disk, net counters)
        OS-->>C: cumulative counters + instantaneous %
        C->>C: derive rates vs previous snapshot (monotonic dt)
        C->>C: evaluate anomaly rules (thresholds + z-score)
        C->>DB: INSERT row into samples (1 transaction)
        C->>DB: INSERT/UPDATE anomaly_events when an episode changes
    end

    loop every P-04 ms
        B->>A: GET /api/v1/samples/latest
        A->>DB: SELECT newest row (PK index)
        DB-->>A: row
        A-->>B: SampleOut (bytes, %, ts_ms + ISO)
        B->>B: append point, update KPI tiles, redraw (animation off)
    end

    opt window changed / tab visible again
        B->>A: GET /api/v1/samples?from&to&bucket
        A->>DB: SELECT bucketed aggregate (GROUP BY ts_ms/bucket_ms)
        DB-->>A: ≤ P-10 points per metric
        A-->>B: SeriesOut
        B->>B: replace series, redraw
    end
```

### 5.2 Anomaly event flow

```mermaid
sequenceDiagram
    participant C as Collector thread
    participant D as Detector
    participant DB as SQLite

    C->>D: observe(sample)
    D->>D: update rolling window (P-22) and consecutive counters
    alt trigger condition met (P-18) and no open episode
        D->>DB: INSERT anomaly_events (started_at_ms, rule, metric, severity, threshold)
    else open episode and clear condition met (P-19/P-20/P-21)
        D->>DB: UPDATE anomaly_events SET ended_at_ms, end_reason='cleared', peak/duration
    else open episode and gap detected
        D->>DB: UPDATE … end_reason='collector_gap'
    end
```

The detector holds episode state **in memory** (the source of truth for "is it open now") and mirrors it to
the database. At startup, any episode still open from a *previous* process is closed with
`end_reason = "shutdown_unknown"` before the loop starts (FR-21): the process boundary is a real event
boundary and the tool cannot know what happened in between, so claiming a continuous episode would be a
fabrication. Fresh windows are then seeded from stored history for the z-score statistics.

---

## 6. Failure behavior

| Failure | Detection | Behavior | User-visible effect |
|---|---|---|---|
| One metric raises in psutil | `try/except` per metric in `metrics.py` | That field is `NULL` for the sample; `metric_errors` counter increments; error logged once per metric per run at `WARNING`, then rate-limited | Chart line has a gap; status bar shows "disk I/O unavailable" |
| Counter reset (negative delta) | `delta < 0` in `rates.py` | Rate `0`, `counter_reset` warning, sample kept (`is_gap = 0`) | Brief dip to 0, not a spike |
| Collector stalled (slow loop, blocked write) | `/health` compares `last_ts_ms` with now | `collector.state = "stalled"` when age > max(3 × interval, 5 s) | Status bar turns amber with the age of the last sample |
| Collector thread dies (unhandled exception outside the per-metric guards) | Thread ends; `last_ts_ms` ages | The traceback is logged and the thread exits; `/health` moves to `stalled`. There is **no automatic restart** in v1, consistent with E-06's rule that a failing loop must stop rather than spin; the operator restarts the process, which repairs the run and episode rows at startup. A silent supervisor would hide a repeating bug and duplicate run records | Status bar amber; log has the traceback; restart is the documented remedy |
| DB write fails (locked) | `sqlite3.OperationalError` after `busy_timeout` | Sample dropped, counter incremented, loop continues (E-07) | Gap appears; health shows write errors |
| DB unwritable / disk full | Fatal on startup or repeated write failure | Collector stops; `/health` reports `degraded` and the reason | Red banner: "storage unavailable"; history still viewable read-only |
| Process killed | Nothing | WAL recovery on next start; open episodes closed with `shutdown_unknown` (E-10) | One gap in the chart; no corruption |
| Browser loses server | Fetch rejects | Exponential backoff (1 s → 5 s → 15 s, capped) and an offline banner; charts freeze but keep last data | "Disconnected" indicator, auto-reconnect |
| No data in range | Empty result | `200` + empty array + `retention_limited` flag when the request predates retention | "No data in range" placeholder (E-14) |
| Second instance | Startup probe of DB lock / open run | Refuses to start the collector, exits with a clear message (E-09) | CLI error, no duplicate sampling |

Error handling rule: **a monitoring tool must not fail because the thing it monitors behaves strangely.** Any
exception from psutil, SQLite, or serialisation is contained at the component boundary and surfaced as
`NULL`, a skipped row, or a health flag — never as a crashed collector thread.

---

## 7. Sequence: startup and shutdown

```mermaid
sequenceDiagram
    participant CLI as cli.py
    participant DB as storage/db.py
    participant C as Collector
    participant API as Uvicorn/FastAPI
    participant B as Browser

    CLI->>CLI: parse args, load config (CLI > env > TOML > default)
    CLI->>DB: connect, PRAGMA WAL, migrate to user_version
    CLI->>DB: close_open_runs(exit_reason='shutdown_unknown')
    CLI->>DB: close_open_events(end_reason='shutdown_unknown')
    CLI->>DB: load recent samples → seed detector z-score windows
    CLI->>C: prime psutil, start thread
    C->>DB: first sample (rates NULL, is_gap=0)
    CLI->>API: start Uvicorn (1 worker, bind 127.0.0.1:8000)
    B->>API: GET / 
    API-->>B: index.html + app.js + chart.js
    B->>API: polling starts

    Note over CLI,API: shutdown (Ctrl-C / SIGTERM)
    CLI->>C: stop event set
    C->>DB: flush buffer, close open episodes, set run.ended_at_ms
    CLI->>API: graceful shutdown
```

Uvicorn is started with `server.run()` in the main thread (or `uvicorn.Server` + signal handling) so that
`Ctrl-C` reaches a single owner that performs the ordered shutdown above.

---

## 8. Performance budget (targets, not measurements)

| Path | Budget | Basis |
|---|---|---|
| One sampling cycle (12 logical cores) | ≤ 10 ms of CPU per 5000 ms at the default (≤ 0.2 % of one core; ≈1 % if run at 1 s) → NFR-01 | psutil calls are counter reads; the dominant cost is `process_iter` if enabled (so it is cached, 1 s TTL) |
| Insert per sample | < 1 ms | Single-row insert into a 3-column-indexed table with WAL |
| Charts query, 1 h | ≤ 150 ms p95 (NFR-04) | 720 rows at the 5 s default, 3600 at 1 s; PK range scan, grouped into ≤ 1200 buckets |
| Chart payload | ≤ 1200 points × 5 series ≈ 60–100 KB JSON | P-10 cap; gzip via Uvicorn if needed |
| Polling load | 3 requests per effective refresh (one per endpoint) — under 1 request/s per tab at the 5 s default — plus health every 5 s; each ~1–5 ms of server CPU | Loopback HTTP; no TLS |
| Memory | < 100 MB RSS (estimate) | Python + psutil + FastAPI baseline ≈ 50–70 MB |
| Disk growth | ≈ 2.4 MB/day at the 5 s default (≈17 MB at 7 days) and ≈12 MB/day at 1 s (≈85 MB at 7 days) — estimates, NFR-06 | ~110 B/row payload plus page/index overhead; to be measured at both intervals in Phase 2 |

Well within a single laptop's capacity. The point of stating budgets is that Phase 2 has a number to test
against instead of a feeling.

---

## 9. Security and exposure posture

- Binds to **`127.0.0.1` by default**; there is no authentication, by design (out-of-scope table in the
  specification). Binding to `0.0.0.0` is possible but documented as unsafe on a shared network.
- No shell invocation, no `eval`, no dynamic SQL string interpolation: only parameterised queries.
- Serves only files under `resmon/api/static/`; no user-supplied path is ever resolved to a file.
- Reads no secrets; the only environment variables are paths, host, port, and log level.
- Process-level data (OE-01) would expose command lines to any local user; it is therefore optional, local
  only, and disabled by default (`api.expose_processes = false`).

---

## 10. Extensibility points (deliberate, small)

| Extension | Where it plugs in | What must not change |
|---|---|---|
| New metric (e.g. per-core CPU, OE-03) | Add field to `Reading`, a column via migration, a rule, a schema field, a chart | Table `samples` shape rules in `DATABASE_DESIGN.md`; existing endpoints |
| New detector (e.g. moving-average band) | Implement the `Rule` protocol in `anomaly/rules.py`; register in `RuleSet` | Episode lifecycle and event schema |
| Push updates (SSE/WebSocket) | New endpoint reusing `SampleOut`; UI subscribes instead of polling | Polling endpoints remain for history |
| Export (OE-02) | `GET /api/v1/export.csv` using the same range/bucket query | No change to chart code |
| Remote write target | Replace `repository.insert_sample` implementation | Collector API and units |

Every extension in this table is additive; none requires rewriting the sampling loop or the schema's core
tables, which is the architectural property that keeps the project finishable.
