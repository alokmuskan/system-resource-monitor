# Real-Time System Resource Monitoring and Performance Visualization

A local, self-hosted monitor for **one machine**: it samples CPU utilization, RAM usage, disk I/O, and network
throughput; stores every sample in SQLite; draws live and historical charts in a browser; and flags abnormal
resource consumption as auditable episodes.

Course project for Operating Systems (topic G-3). The design keeps the OS mechanics visible: where each number
comes from, why rates need two counter readings, what happens when a counter resets or the machine sleeps —
and what the kernel itself is doing (context switches, interrupts, system calls, per-core load).

**Live demo:** [https://resmon-ztd2.onrender.com/](https://resmon-ztd2.onrender.com/)

The demo shows the machine that hosts it, not your computer. It runs on a free Render instance: the first
load can take 30–60 seconds, and its SQLite history resets when Render restarts the service.

![Dashboard: live charts with threshold lines, anomaly bands, kernel activity and the per-core heatmap](docs/images/dashboard-dark.png)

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
| 6 | Optional enhancements | Done: OE-01 top processes + event attribution, OE-02 CSV/JSON export |
| v1.0 | Extras (D-032) | Kernel activity metrics, per-core heatmap (covers OE-03), `resmon calibrate`, threshold lines, theme toggle, browser notifications, printable report |
| 7 | Hardening and acceptance evidence | Done: every NFR measured ([`docs/evidence/measurements.md`](docs/evidence/measurements.md)), results log filled, demo script written. **Owner step left:** calibrate thresholds on the demo machine (D-014) |

**Version 1.0.0.** `pytest -q` runs 150 tests in under 10 seconds, 88 % line coverage (87–100 % on
`collector/`, `storage/`, `anomaly/`); `ruff check .` is clean. Not implemented in v1.0: OE-04 per-interface
network, OE-06 pause/resume, OE-07 adaptive sampling, OE-08/09 (out of scope for v1.0).

**v2 progress:** Phase 1 (owner login and public sample demo mode), Phase 2 (webhook and email alert delivery),
Phase 3 (dashboard threshold editor with history replay), Phase 4 (Prometheus metrics endpoint), Phase 5
(live per-volume and per-adapter views), Phase 6 (capacity forecast and HTML reports), Phase 7 (`resmon watch`
terminal view), Phase 8 (`resmon init` setup wizard), and Phase 9 (container-aware metrics from Linux cgroups) are
done. The remaining phase is multi-host monitoring. See [`docs/ROADMAP_V2.md`](docs/ROADMAP_V2.md) for scope, order,
and acceptance tests. The full test suite is 301 tests.

### Measured on the development laptop (12 logical CPUs, Windows 11)

| | Target | Measured |
|---|---|---|
| Collector CPU at the 5 s default | ≤ 1 % of one core | **0.18 %** |
| Whole app (collector + API) while the dashboard polls | ≤ 2 % | **0.62 %** |
| API `/samples`, 1-hour window, p95 | ≤ 150 ms | **84 ms** |
| First sample after start | ≤ 6 s | **5.9 s** |
| History for 7 days at 5 s / at 1 s | < 40 / < 150 MiB | **25 / 126 MiB** |
| Disk-write and network-sent accuracy vs. a known load | ± 10 % | **+0.6 % / +0.3 %** |
| Hard kill during collection | no corruption, no lost commit | **passed** |

---

## Quickstart

```bash
python -m venv .venv
source .venv/Scripts/activate        # Windows (Git Bash); Linux/macOS: source .venv/bin/activate
python -m pip install -r requirements.txt

python -m resmon probe --count 3     # sanity check: prints readings, touches nothing
python -m resmon init                # optional: guided config.toml (or --non-interactive for defaults)
python -m resmon run                 # collect + serve the dashboard
```

`resmon init` is optional: without a `config.toml` the built-in defaults apply. It asks for the host, port,
sampling interval, retention, thresholds and database path, checks one reading, and writes a validated file. It never
asks for a password or token; it prints which environment variables to set for login and alerts. An existing file is
kept unless you pass `--force`, which saves a timestamped backup first.

Open **http://127.0.0.1:8000** for the overview page, then **Launch Dashboard** (`/dashboard`). The hand-written
documentation is at `/docs`; Swagger UI is at `/api/docs`. Stop with Ctrl+C (the run and any open episode are
closed cleanly).

### Owner login and public sample demo mode

Local use stays open when no password is set. To share a hosted dashboard, set an owner password and an optional
demo mode:

| Variable | Purpose |
|---|---|
| `RESMON_AUTH_PASSWORD` | Turns on owner login. At least 8 characters. Unset means auth is off. |
| `RESMON_SESSION_SECRET` | Signs the session cookie. At least 32 characters. If unset, sessions end on restart. |
| `RESMON_PUBLIC_DEMO=sample` | Serves fixed sample data to logged-out visitors. Needs `RESMON_AUTH_PASSWORD`. Default `off`. |

```bash
export RESMON_AUTH_PASSWORD="choose-a-long-password"
export RESMON_SESSION_SECRET="choose-a-long-random-secret-at-least-32-chars"
export RESMON_PUBLIC_DEMO=sample
python -m resmon run
```

Visitors then see a read-only **Demo mode — sample data** banner at `/dashboard`. Sign in at `/login` to see real
host data; use **Sign out** in the dashboard toolbar to return to demo mode. The demo never exposes real host
names, paths, process names, or database rows.

### Alert delivery outside the browser

Alert delivery is off by default. Enable it in `config.toml` and keep the secrets in environment variables:

```bash
export RESMON_ALERT_WEBHOOK_URL="https://your-webhook.example/secret-token"
export RESMON_SMTP_PASSWORD="your-smtp-app-password"
```

```toml
[alerts]
enabled = true

[alerts.webhook]
enabled = true
kind = "generic"      # "generic", "slack", or "discord"

[alerts.email]
enabled = true
host = "smtp.example.com"
port = 587
username = "alerts@example.com"
from = "alerts@example.com"
to = ["owner@example.com"]
use_tls = true
```

When an episode opens, escalates to `critical`, or closes (only when `notify_on_close = true`), resmon records a
delivery and a separate dispatcher thread sends it in `run` and `collect` modes. Failed sends retry with backoff.
Muted and cooldown-suppressed messages stay visible in delivery history. The dashboard **Alert delivery** panel
shows channel status and delivery history, and has **Send test**, **Mute for 1 hour**, and **Clear mute** controls.
In auth mode these controls need owner login; demo guests see no alert settings or history. `serve` mode has no
dispatcher, so it can test channels and show history but creates no event alerts. See [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md)
for Slack, Discord, and SMTP examples.

### Editing thresholds in the dashboard

The dashboard **Thresholds** panel edits the ten static/hysteresis values without touching `config.toml`: CPU and
memory %, disk and network MiB/s limits, trigger/clear samples, clear margin %, and clear margin ratio. It shows
where each value came from (`saved override`, `environment`, `config.toml`, or `built-in default`), validates
inline, and offers **Preview last 24h** (also 1 h, 6 h, or 7 days) to replay recorded samples and compare current
vs. proposed episode counts. **Save** applies to the live detector on its next tick, closes open static-threshold
episodes with end reason `manual`, and resets static trigger/clear counters; z-score state is not reset. **Reset**
restores configured values and deletes the saved override.

Saved overrides live in the database (`app_settings`, key `thresholds`), so they survive a restart when the database
file persists. On a free Render instance the SQLite file is temporary: a saved override resets when Render restarts
unless the disk is persistent or the values are copied to `config.toml` or environment settings. In auth mode only
the signed-in owner can read or change thresholds; demo guests see an owner sign-in note instead. Preview is
read-only and bounded to 7 days. See [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md) for details.

### Prometheus and Grafana

Set `[metrics] enabled = true` in `config.toml` and a secret `RESMON_METRICS_TOKEN`, then scrape `GET /metrics`
with `Authorization: Bearer <token>`. The endpoint is off by default, returns the current readings in the
Prometheus text format, omits unavailable values instead of reporting `0`, and never labels anything with host
names, paths, interfaces, or process names. Demo guests never get it. Scrape config, the metric list, and an
importable Grafana dashboard ([`docs/examples/grafana-resmon.json`](docs/examples/grafana-resmon.json)) are in
[`docs/PROMETHEUS.md`](docs/PROMETHEUS.md).

### Storage by volume and network by adapter

In `resmon run` the dashboard adds **Storage by volume** (used, total, and a usage bar for each local volume,
rechecked every 30 intervals) and **Network by adapter** (send and receive rate for each adapter, every interval).
They come from `GET /api/v1/volumes` and `GET /api/v1/interfaces`, are live only, and are never stored, so the
database does not grow. Adapter rates can double-count VPN/virtual adapters, and Windows does not count loopback
traffic. `resmon serve` shows "needs the collector on this machine"; demo guests see sample volumes and adapters.

### Terminal view: `resmon watch`

```powershell
python -m resmon watch                 # refresh every 2 s until Ctrl+C
python -m resmon watch --once          # one frame, e.g. in a script
python -m resmon watch --count 10 --refresh-ms 1000 --no-color
```

Shows the newest stored sample (CPU, memory, disk I/O and space, network, open anomalies) and a `STALE` warning
when no sample arrived for 3 intervals. It reads the **local** database read-only and needs no server, so another
process must be collecting (`resmon run` or `resmon collect`). For a remote machine, SSH in and run it there.
Missing, empty, locked, or damaged databases give a one-line error and exit code 2.

### Inside a Linux container

With a CPU quota or memory limit (`docker run --cpus 0.5 --memory 512m`, Kubernetes limits, Render), CPU % is
measured against the quota (100 % = the whole allowance) and memory against the limit, read from cgroup v2 (v1 best
effort). The dashboard then shows `Container limit: 0.5 CPU · 512.0 MiB` under the host line. Disk, network and the
per-core heatmap stay as the container sees them. Without limits, or with `RESMON_CONTAINER_MODE=off`, nothing
changes. Use a fresh database if you switch between host and container mode.

### Several hosts on one server (server side)

The server can store data from other machines next to its own. Register each machine once:

```powershell
python -m resmon host add lab-pi --name "Lab Pi"   # prints the host token once; store it on that machine
python -m resmon host list
```

Each host gets its own SQLite file under `data/hosts/`; nothing changes for a single machine. Batches arrive at
`POST /api/v1/ingest` with the host token, and every read route takes `?host=lab-pi`. Use HTTPS for remote hosts.
The `resmon agent` command and the dashboard host selector are the next step (Phase 10 Part B).

### Capacity forecast and HTML reports

The **Capacity forecast** panel fits a straight line through the recorded used space of the monitored volume and
shows the trend per day and, only when it is rising, the dates it would reach 90 % and 100 %. With fewer than 12
readings or less than an hour of data it says "Not enough data" instead of guessing (`[forecast]` settings).

`python -m resmon report --last 24h --out report.html` writes one self-contained HTML file (summary, charts,
anomaly episodes, forecast, thresholds, notes) that opens offline and prints on A4. Add `--deliver email` or
`--deliver webhook` to send it through the alert channels. The dashboard's **HTML report** link downloads the same
file for the selected window. See [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md) for scheduling.

**Live demo:** [https://resmon-ztd2.onrender.com/](https://resmon-ztd2.onrender.com/) — overview page, dashboard, docs and API on the hosted server.

**Demo script:** follow [`docs/DEMO.md`](docs/DEMO.md) — 14 steps, about 5 minutes, written so anyone can run it.

### Calibrating thresholds for your machine

The defaults (CPU 85 %, RAM 90 %, disk 20 MiB/s, network 5 MiB/s) are generic. Let the app record ~30 minutes
of normal use, then:

```bash
python -m resmon calibrate --window 30m                      # table + replayed episode counts + TOML snippet
python -m resmon calibrate --window 30m --write config.toml  # create config.toml (never overwrites)
```

It suggests limits just above your normal use and **replays that history through the real detector** to show
how many alerts the current and the suggested limits would have raised.

### Demonstrating anomaly detection

```bash
python -m resmon run --interval-ms 1000 --processes  # 1 s sampling + top-processes panel
python scripts/generate_load.py cpu --seconds 30     # in a second terminal
```

After 3 samples above 85 % CPU, an episode opens: a banner appears, a red/amber band is drawn on the CPU chart,
and the event appears in the events table (click it for the trigger statistics). It closes after 5 samples
below 80 %. With `--processes`, the event detail also lists the programs that were using the most CPU when
it started — here, the load generator's `python.exe` workers. `generate_load.py` also has `memory`, `disk` and
`net` modes. On Windows, `net` sends UDP to `192.0.2.1` (a reserved documentation address that no host uses),
because Windows does not count loopback traffic in its network counters (measured; see L-04).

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
| `resmon init [--config PATH] [--force] [--non-interactive]` | Create `config.toml` with guided prompts |
| `resmon watch [--refresh-ms MS] [--count N \| --once] [--no-color]` | Live readings in the terminal (read-only) |
| `resmon report --last 24h [--out PATH] [--deliver webhook\|email]` | Standalone HTML report (read-only) |
| `resmon calibrate [--window 30m] [--write PATH]` | Suggest thresholds from recorded normal use |
| `resmon host add ID [--name NAME] / list / remove ID` | Register agent hosts on this server (token shown once) |
| `resmon db init / stats / check / prune [--dry-run] [--vacuum]` | Inspect and maintain the database |
| `resmon db export --last 1h [--format csv\|json] [--layout long\|wide] [--dataset samples\|events]` | Export a bounded range |

Global options: `--config PATH`, `--db PATH`, `--log-level LEVEL`. `run`, `collect` and `serve` accept
`--processes` to enable the top-processes panel and event attribution (off by default). Every configuration key is documented in
`config.example.toml`; copy it to `config.toml` to change thresholds, retention, or the port.

---

## What it does

| Capability | Detail |
|---|---|
| Measure | CPU % (whole machine and per logical core), RAM used/available/total, swap, disk read/write throughput, disk occupancy, network sent/received, context switches/s, interrupts/s, system calls/s, process count |
| Remember | Every sample in SQLite with a UTC millisecond timestamp, plus collector-run records so gaps are explainable. Samples are kept 7 days, events and runs 90 days |
| Show | Public landing page at `/`, hand-written documentation at `/docs`, Swagger UI at `/api/docs`, owner login at `/login`, public sample demo mode, and a live dashboard at `/dashboard`: KPI strip, CPU / memory / disk / network / kernel-activity charts with threshold lines and anomaly bands, per-core heatmap, top processes, events with drill-down, window statistics, CSV/JSON downloads, light/dark theme, printable report |
| Look | One shared visual system across the landing page, docs and dashboard: warm paper and ink colors, orange brand mark and favicon, serif headings, mono labels, flat ruled panels, responsive layout, and light/dark themes |
| Notice | Static thresholds (CPU 85 %, RAM 90 %, disk 20 MiB/s, network 5 MiB/s) and a rolling z-score, with hysteresis, producing episodes with start, end, peak, severity, the rule that fired, and (with `--processes`) the programs responsible. Optional desktop notifications |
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
               processes.py (top processes, OE-01), breakdowns.py (live per-volume / per-adapter views)
  anomaly/     rules.py (threshold / z-score arithmetic), detector.py (episode state machine)
  storage/     db.py (connections, schema, migration), repository.py (every SQL statement)
  api/         app.py, routes.py, schemas.py, metrics.py (Prometheus /metrics), static/ (landing, dashboard, docs, shared site.css/site.js,
               dashboard styles.css/app.js, logo assets + vendored Chart.js)
  cli.py, config.py, logging_setup.py, export.py (CSV/JSON, OE-02), calibrate.py (threshold suggestions)
scripts/generate_load.py   controlled CPU / memory / disk / network load for demos and calibration
scripts/measure.py         records every performance requirement as a measured number (Phase 7 evidence)
tests/                     pytest suite (fakes for clock and psutil; no real waiting)
docs/                      specification set (below), DEMO.md, PROMETHEUS.md, examples/, evidence/, images/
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
| [`PROMETHEUS.md`](docs/PROMETHEUS.md) | `/metrics` access rules, metric list, Prometheus scrape config, Grafana import |
| [`IMPLEMENTATION_PLAN.md`](docs/IMPLEMENTATION_PLAN.md), [`TESTING_PLAN.md`](docs/TESTING_PLAN.md) | Phases and test catalogue |
| [`ROADMAP_V2.md`](docs/ROADMAP_V2.md) | v2 phases, settings, and acceptance checklists (Phases 1–5 done; later phases planned) |
| [`TECH_STACK.md`](docs/TECH_STACK.md), [`DECISIONS.md`](docs/DECISIONS.md), [`CHANGELOG.md`](docs/CHANGELOG.md) | Why, what was decided, what changed |

## Platform support

| Platform | Status |
|---|---|
| Windows 10/11 (x86-64) | Primary; developed and tested here |
| Linux (x86-64) | Supported (same code, `/proc` backends); not re-measured for v1.0 |
| macOS | Best effort; disk I/O is unavailable by platform limitation and shown as such |

## Known limitations (measured or by design)

- **Windows does not count loopback traffic** in the network counters (100 MiB sent → 0.01 MiB counted), so
  localhost traffic is invisible there; virtual adapters (VPN, WSL) can double-count. Received bytes cannot be
  verified offline (needs a second host).
- Thresholds are generic until calibrated; this laptop's RAM idles at 84–95 %, so the 90 % default fires during
  normal use.
- Z-score episodes end quickly under sustained load (the baseline absorbs it); sustained load is the static
  rule's job. An excursion shorter than 3 samples cannot become an episode.
- Disk and network cannot be attributed to a process portably (L-07); attribution covers CPU and memory only.
- macOS: disk I/O unavailable. Containers report the VM/container view.

## License

MIT — see [`LICENSE`](LICENSE). Copyright (c) 2026 Alok Raj and Ansh Shukla.
Third-party: psutil (BSD-3-Clause), Chart.js (MIT, vendored with its licence in `resmon/api/static/vendor/`).
