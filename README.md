# Real-Time System Resource Monitoring and Performance Visualization

A local, self-hosted monitor for **one machine**: it samples CPU utilization, RAM usage, disk I/O, and network
throughput; stores every sample in SQLite; draws live and historical charts in a browser; and flags abnormal
resource consumption as auditable episodes.

Course project for Operating Systems (topic G-3). The design keeps the OS mechanics visible: where each number
comes from, why rates need two counter readings, and what happens when a counter resets or the machine sleeps.

---

## Project status

| Phase | Outcome | State |
|---|---|---|
| 0 | Documentation and scaffolding | Done |
| 1 | Collection core (`resmon probe`) | Done |
| 2 | Historical storage (SQLite, run records, retention) | Done |
| 3 | Anomaly detection (static threshold + rolling z-score) | Done, wired into the collector |
| 4 | HTTP API (`/api/v1/...`) | Done |
| 5 | Dashboard | Done |
| 6 | Optional enhancements | Done: OE-01 top processes + event attribution, OE-02 CSV/JSON export. Not implemented (by plan, max two items): OE-03…OE-07 |
| 7 | Hardening and acceptance evidence | In progress (threshold calibration on the demo machine is still pending) |

`pytest -q` runs 137 tests in under 10 seconds; `ruff check .` is clean.

---

## Quickstart

```bash
python -m venv .venv
source .venv/Scripts/activate        # Windows (Git Bash); Linux/macOS: source .venv/bin/activate
python -m pip install -r requirements.txt

python -m resmon probe --count 3     # sanity check: prints readings, touches nothing
python -m resmon run                 # collect + serve the dashboard
```

Open **http://127.0.0.1:8000**. Stop with Ctrl+C (the run and any open episode are closed cleanly).

### Demonstrating anomaly detection

```bash
python -m resmon run --interval-ms 1000 --processes  # 1 s sampling + top-processes panel
python scripts/generate_load.py cpu --seconds 30     # in a second terminal
```

After 3 samples above 85 % CPU, an episode opens: a banner appears, a red/amber band is drawn on the CPU chart,
and the event appears in the events table (click it for the trigger statistics). It closes after 5 samples
below 80 %. With `--processes`, the event detail also lists the programs that were using the most CPU when
it started — here, the load generator's `python.exe` workers. `generate_load.py` also has `memory` and `disk`
modes.

### Exporting data for the report

```bash
python -m resmon db export --last 1h                        # samples, long CSV (timestamp, metric, value, unit)
python -m resmon db export --last 1h --layout wide          # one column per metric (good for spreadsheet charts)
python -m resmon db export --last 1d --dataset events       # anomaly episodes incl. top processes
```

The dashboard has the same downloads under "Window statistics" for the selected window.

### Commands

| Command | Purpose |
|---|---|
| `resmon probe [--count N] [--json]` | Print readings without touching the database |
| `resmon run [--interval-ms MS] [--port P]` | Collect and serve the dashboard (default mode) |
| `resmon collect [--count N]` | Collect and store only (no HTTP) |
| `resmon serve` | Serve the dashboard from an existing database (no collector) |
| `resmon db init / stats / check / prune [--dry-run] [--vacuum]` | Inspect and maintain the database |
| `resmon db export --last 1h [--format csv\|json] [--layout long\|wide] [--dataset samples\|events]` | Export a bounded range |

Global options: `--config PATH`, `--db PATH`, `--log-level LEVEL`. `run`, `collect` and `serve` accept
`--processes` to enable the top-processes panel and event attribution (off by default). Every configuration key is documented in
`config.example.toml`; copy it to `config.toml` to change thresholds, retention, or the port.

---

## What it does

| Capability | Detail |
|---|---|
| Measure | CPU % (whole machine), RAM used/available/total, swap, disk read/write throughput, disk occupancy, network sent/received |
| Remember | Every sample in SQLite with a UTC millisecond timestamp, plus collector-run records so gaps are explainable. Samples are kept 7 days, events and runs 90 days |
| Show | Browser dashboard: four KPI tiles, four charts, window selector (5 m … 24 h), anomaly banner and bands, events table, window statistics (min/avg/p95/max) |
| Notice | Static thresholds (CPU 85 %, RAM 90 %, disk 20 MiB/s, network 5 MiB/s) and a rolling z-score, with hysteresis, producing episodes with start, end, peak, severity, and the rule that fired |
| Degrade honestly | A metric the platform cannot provide is shown as "unavailable" with a reason, and a collection gap breaks the chart line. Neither is ever drawn as `0` |

```
OS counters --> collector thread (psutil) --> SQLite (WAL: samples, anomaly_events, collector_runs)
                      |                              ^
                      +--> anomaly detector ---------+
                                                     |
                     FastAPI (read-only /api/v1) <---+---> browser dashboard (Chart.js, vendored)
```

## Repository layout

```text
resmon/
  collector/   metrics.py (psutil -> Snapshot), rates.py (counters -> bytes/s), runner.py (cadence + thread),
               processes.py (top processes, OE-01)
  anomaly/     rules.py (threshold / z-score arithmetic), detector.py (episode state machine)
  storage/     db.py (connections, schema, migration), repository.py (every SQL statement)
  api/         app.py, routes.py, schemas.py, static/ (dashboard + vendored Chart.js)
  cli.py, config.py, logging_setup.py, export.py (CSV/JSON, OE-02)
scripts/generate_load.py   controlled CPU / memory / disk load for demos
tests/                     pytest suite (fakes for clock and psutil; no real waiting)
docs/                      specification set (below)
```

`data/` (database) and `logs/` are created at runtime and are git-ignored.

## Documentation

Start with the specification; it wins every disagreement.

| Document | Read it when you need… |
|---|---|
| [`PROJECT_SPECIFICATION.md`](docs/PROJECT_SPECIFICATION.md) | Scope, requirements, defaults (P-01…P-32), acceptance criteria, edge cases |
| [`SYSTEM_ARCHITECTURE.md`](docs/SYSTEM_ARCHITECTURE.md) | Components, threading model, data flow, failure behaviour |
| [`RESOURCE_COLLECTION.md`](docs/RESOURCE_COLLECTION.md) | The psutil call, formula, unit, and caveat for every metric |
| [`DATABASE_DESIGN.md`](docs/DATABASE_DESIGN.md) | Tables, queries, retention, migrations |
| [`ANOMALY_DETECTION.md`](docs/ANOMALY_DETECTION.md) | Rules, state machine, severity, calibration, limitations |
| [`API_SPECIFICATION.md`](docs/API_SPECIFICATION.md) | Endpoints, payloads, error envelope |
| [`DASHBOARD_SPECIFICATION.md`](docs/DASHBOARD_SPECIFICATION.md) | Panels, states, formatting, accessibility |
| [`DEPLOYMENT.md`](docs/DEPLOYMENT.md) | Install, configuration, operations, troubleshooting |
| [`IMPLEMENTATION_PLAN.md`](docs/IMPLEMENTATION_PLAN.md), [`TESTING_PLAN.md`](docs/TESTING_PLAN.md) | Phases and test catalogue |
| [`TECH_STACK.md`](docs/TECH_STACK.md), [`DECISIONS.md`](docs/DECISIONS.md), [`CHANGELOG.md`](docs/CHANGELOG.md) | Why, what was decided, what changed |

## Platform support

| Platform | Status |
|---|---|
| Windows 10/11 (x86-64) | Primary; developed and tested here |
| Linux (x86-64) | Supported (same code, `/proc` backends) |
| macOS | Best effort; disk I/O is unavailable by platform limitation and shown as such |

## License

MIT — see [`LICENSE`](LICENSE). Copyright (c) 2026 Alok Raj and Ansh Shukla.
Third-party: psutil (BSD-3-Clause), Chart.js (MIT, vendored with its licence in `resmon/api/static/vendor/`).
