# Deployment and Operations

| Field | Value |
|---|---|
| Document status | Draft for review |
| Version | 0.1.0 |
| Depends on | `TECH_STACK.md` (stack, dependency policy), `PROJECT_SPECIFICATION.md` P-01…P-32, `DATABASE_DESIGN.md` §9, `API_SPECIFICATION.md` §1 |
| Implements | NFR-05, NFR-09, NFR-10, NFR-11, AC-10 |
| Last updated | 2026-12-22 |

Scope of "deployment" here: **installing and running the tool on one machine**, where the machine is the one
being monitored. There is no server fleet, no container orchestration, and no cloud account. The project is a
local application.

> **Status:** this document describes the target deployment. Commands become valid as their phase lands (see
> `README.md` §Project status and `IMPLEMENTATION_PLAN.md`); as of 0.1.0 no code exists, so only the
> prerequisites in §1 can be verified.

---

## 1. Prerequisites

| Requirement | Detail |
|---|---|
| Python | **3.11, 3.12, or 3.13** (`>=3.11,<3.14`). Reference environment: 3.13.5 |
| pip | Bundled with CPython (`python -m pip --version` works) |
| Shell | Git Bash on Windows (documented), POSIX shell on Linux/macOS |
| Disk | ~50 MB for the virtualenv and dependencies; plus the database (~17 MB at 7 days at the default 5 s interval, ≈85 MB at 1 s — NFR-06) |
| Elevation | **None** — no administrator/root rights needed for any required metric (NFR-09) |
| Network | Only during installation. **Runtime needs no internet access by default** (NFR-10). Outbound HTTP/SMTP happens only when alert delivery is enabled (V2-D06) |
| Browser | Chrome/Edge 120+ or Firefox 120+ for the dashboard |

Nothing else is required: no database server, no Node.js, no build tools, no system services.

---

## 2. Install

```bash
git clone <repository-url> system-resource-monitor
cd system-resource-monitor

python -m venv .venv
source .venv/Scripts/activate      # Windows (Git Bash)
# source .venv/bin/activate        # Linux / macOS

python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

Verify:

```bash
python -m resmon --help
python -m resmon probe --count 3
```

`probe` prints three readings with units. If it prints numbers, the installation is healthy; the database and
dashboard are not involved at this point by design (failures are easier to isolate).

For development (tests, linting):

```bash
python -m pip install -r requirements-dev.txt
pytest -q
ruff check .
```

**Time to a working install (NFR-11 / AC-10): target ≤ 10 minutes**, including venv creation. If it takes longer,
the README instructions are wrong and must be fixed, not worked around.

### 2.1 Platform notes

| Platform | Notes |
|---|---|
| Windows 11/10 | `psutil` and `uvicorn` ship wheels for CPython 3.11–3.13; no compiler needed. Windows Defender may scan the created venv — first start can be slower |
| Linux | No extra packages needed for the required metrics. `disk_io_counters` reads `/proc/diskstats`; inside containers it exposes the container's view (see §8) |
| macOS | Install works; **disk I/O is unavailable** by platform limitation (L-06) and is reported as `unsupported` in the UI |

---

## 3. Configuration

Precedence (normative, `TECH_STACK.md` §7): **CLI flag > environment variable > `config.toml` > built-in default.**

### 3.1 Creating a config file

```bash
python -m resmon init                         # guided prompts (v2 Phase 8)
python -m resmon init --non-interactive       # all defaults, no prompts (scripts, CI)
cp config.example.toml config.toml            # or copy the fully commented reference
```

`config.toml` is optional: the built-in defaults are exactly the values in `PROJECT_SPECIFICATION.md` §6.

`resmon init [--config PATH] [--force] [--non-interactive]` asks for the bind host and port, sampling interval,
sample retention, the six static thresholds (rates in MiB/s) and the database path. Each default comes from the
built-in config and each answer is checked with the real validation; an invalid answer is asked again. A host other
than loopback prints a warning to set `RESMON_AUTH_PASSWORD` first. It then takes one reading with the chosen
settings (one interval long) and shows CPU, memory, disk space and any metric that is unavailable here; a probe
failure is reported but does not stop the file from being written. The file contains only the chosen keys, is
re-read by the real loader from a temporary file, and then atomically replaces the target. If the target exists,
init stops without changes unless `--force` is given; `--force` first copies it to
`config.toml.bak-YYYYMMDD-HHMMSS`. Exit code `2` means nothing was written (existing file, input ended, or a write
or validation failure). No password, token or webhook URL is asked for or written. A relative database path is
resolved against the folder `resmon` is started from, not the folder of the config file.

### 3.2 Full reference (defaults)

```toml
[collector]
interval_ms = 5000            # P-01 default 5 s (D-026); allowed 500..10000; 1000 for demos
gap_factor = 3                # P-11: dt > factor x interval => gap
disk_space_path = ""          # P-31: empty = volume containing the database

[storage]
path = "data/resmon.db"       # P-02
prune_interval_s = 3600       # P-09

[storage.retention_days]
samples = 7                   # P-06
events = 90                   # P-07
runs = 90                     # P-08

[api]
host = "127.0.0.1"            # P-03
port = 8000                   # P-03
ui_refresh_ms = 5000          # P-04; effective poll rate = max(this, interval_ms)
max_points = 1200             # P-10
docs_enabled = true           # /api/docs (Swagger UI) and /openapi.json
expose_processes = false      # OE-01: top processes + event attribution (or run with --processes). Names and PIDs only, never command lines
public_demo = "off"           # v2 Phase 1: "off" or "sample" fixed sample data for logged-out visitors (requires RESMON_AUTH_PASSWORD)

[anomaly]
trigger_samples = 3           # P-18
clear_samples = 5             # P-19
clear_margin_pct = 5.0        # P-20
clear_margin_ratio = 0.2      # P-21

[anomaly.cpu]
threshold_pct = 85.0          # P-12

[anomaly.memory]
threshold_pct = 90.0          # P-13

[anomaly.disk]
read_threshold_bps = 20971520    # P-14, 20 MiB/s
write_threshold_bps = 20971520   # P-15

[anomaly.network]
sent_threshold_bps = 5242880     # P-16, 5 MiB/s
recv_threshold_bps = 5242880     # P-17

[anomaly.zscore]
window = 300                  # P-22
k = 3.0                       # P-23
min_samples = 60              # P-24

[anomaly.zscore.min_value]     # P-32 meaningful-value floors
cpu = 25.0                     # percent
memory = 70.0                  # percent
disk_read = 5242880            # bytes/s (5 MiB/s)
disk_write = 5242880
net_sent = 2097152             # bytes/s (2 MiB/s)
net_recv = 2097152

[alerts]
enabled = false              # v2 Phase 2: off by default; no transport and no outbound call
cooldown_minutes = 15        # per rule, metric and channel for repeated open alerts
min_severity = "warning"     # "warning" or "critical"
notify_on_close = false      # optional close message

[alerts.webhook]
enabled = false              # URL comes from RESMON_ALERT_WEBHOOK_URL only (secret)
kind = "generic"             # "generic", "slack" or "discord"
timeout_s = 5.0              # HTTP timeout in seconds

[alerts.email]
enabled = false              # password comes from RESMON_SMTP_PASSWORD only (secret)
host = ""                    # e.g. "smtp.example.com"
port = 587
username = ""
from = ""                    # sender address
to = []                      # list of recipient addresses
use_tls = true               # STARTTLS (port 465 uses implicit TLS)

[metrics]
enabled = false              # v2 Phase 4: Prometheus GET /metrics; token from RESMON_METRICS_TOKEN (secret)

[server]
hosts_dir = "data/hosts"     # v2 Phase 10: host registry + one database per agent host

[logging]
path = "logs/resmon.log"      # P-30
level = "INFO"
```

### 3.3 Environment variables (narrow overrides)

| Variable | Overrides | Use case |
|---|---|---|
| `RESMON_DB_PATH` | `storage.path` | Keep history on another drive; run a throwaway demo DB |
| `RESMON_HOST` | `api.host` | Bind elsewhere (see §7 security note) |
| `RESMON_PORT` | `api.port` | Port already in use |
| `RESMON_PUBLIC_DEMO` | `api.public_demo` | `sample` serves fixed sample data to logged-out visitors; needs a password |
| `RESMON_LOG_LEVEL` | `logging.level` | `DEBUG` while diagnosing a platform issue |
| `RESMON_HOSTS_DIR` | `server.hosts_dir` | Keep agent host databases on another drive |
| `RESMON_AUTH_PASSWORD` | (environment-only secret) | Enable owner login. Minimum 8 characters. Unset = auth off |
| `RESMON_SESSION_SECRET` | (environment-only secret) | Sign sessions. Minimum 32 characters when auth is on; unset = random per process |
| `RESMON_ALERT_WEBHOOK_URL` | (environment-only secret) | Webhook URL for `[alerts.webhook]`. The whole URL is secret because it can contain a token |
| `RESMON_SMTP_PASSWORD` | (environment-only secret) | SMTP password for `[alerts.email]` when `username` is set |
| `RESMON_METRICS_TOKEN` | (environment-only secret) | Bearer token for `GET /metrics` when `[metrics] enabled = true` |

`RESMON_AUTH_PASSWORD`, `RESMON_SESSION_SECRET`, `RESMON_ALERT_WEBHOOK_URL`, `RESMON_SMTP_PASSWORD`, and
`RESMON_METRICS_TOKEN` are secrets and stay out of `config.toml`. All other settings belong in the file, where they are documented and
visible.

#### Owner login and public sample demo

Local use remains open when no password is set. For a shared or hosted deployment:

```bash
export RESMON_AUTH_PASSWORD="choose-a-long-password"
export RESMON_SESSION_SECRET="choose-a-long-random-secret-at-least-32-chars"
export RESMON_PUBLIC_DEMO=sample
python -m resmon run --host 0.0.0.0 --port 8000
```

- With auth on and demo off, `/dashboard`, the data APIs, `/api/docs`, and `/openapi.json` need owner login at
  `/login`. Guests are redirected or get `401 unauthorized`.
- With `RESMON_PUBLIC_DEMO=sample`, logged-out guests see a read-only dashboard and API backed by a temporary
  fictional sample SQLite database. Toasts/notifications are disabled. Signing in shows the real host data.
- Set `RESMON_SESSION_SECRET` on Render so sessions survive a restart. Render terminates HTTPS, so the session
  cookie gets the `Secure` flag from the forwarded HTTPS scheme.
- `/api/v1/health` always returns 200 for Render health checks, but a logged-out response with auth on contains only
  `status` and `app_version`.
- Render runs the service inside a Linux container. With the default `collector.container_mode = "auto"`, the
  owner view reports CPU and memory against the instance's cgroup limits once Phase 9 is deployed; check
  `/api/v1/system` → `container` as owner after a deploy. Set `RESMON_CONTAINER_MODE=off` for the shared host view.
  Demo guests always see fictional sample facts.

#### Several hosts on one server (v2 Phase 10, server side)

A single-host install needs nothing here: `server.hosts_dir` is not created until a host is added. To accept data
from another machine, register it on the server:

```powershell
python -m resmon host add lab-pi --name "Lab Pi"   # prints the host token ONCE
python -m resmon host list                         # id, name, sample count, newest sample, database
python -m resmon host remove lab-pi                # revokes the token; keeps data/hosts/lab-pi.db.removed-<stamp>
```

The same actions exist as `GET/POST/DELETE /api/v1/hosts` (owner + CSRF when login is on; loopback clients only
when it is off). Agents send batches to `POST /api/v1/ingest` with `Authorization: Bearer <token>`; the dashboard
and API read them with `?host=lab-pi` (`API_SPECIFICATION.md` §4.16).

- **Use HTTPS for agents.** The token and the telemetry travel in each request. Put the server behind a
  TLS-terminating proxy (Caddy, nginx, Render) or keep agents on a trusted LAN or VPN. Never send tokens over plain
  HTTP on the internet.
- **Treat the token as a secret.** Copy it into the agent's environment or a file ignored by git; do not paste it
  into `config.toml`, tickets or chat. The server keeps only a SHA-256 hash, so a lost token cannot be recovered:
  remove the host and add it again.
- **Storage.** Each host has its own SQLite file in `hosts_dir`, sized like a local database (§5.3), pruned with
  the server's retention while that host sends data. `resmon host list` shows per-host sample counts and
  `/api/v1/hosts` per-host file sizes.
- **Clocks.** Each host's timeline uses its own clock; samples more than 5 minutes in the future are rejected. Keep
  hosts on NTP.

#### Alert delivery (webhook and email, v2 Phase 2)

Alert delivery is off by default. No transport is created and no outbound call happens while `[alerts] enabled =
false`. To enable it, edit `config.toml` and set the secret environment variables:

```bash
export RESMON_ALERT_WEBHOOK_URL="https://your-webhook.example/secret-token"
export RESMON_SMTP_PASSWORD="your-smtp-app-password"
```

Enable one or both channels in `config.toml`:

```toml
[alerts]
enabled = true

[alerts.webhook]
enabled = true
kind = "generic"

[alerts.email]
enabled = true
host = "smtp.example.com"
port = 587
username = "alerts@example.com"
from = "alerts@example.com"
to = ["owner@example.com"]
use_tls = true
```

- **Generic webhook:** set `kind = "generic"` and point `RESMON_ALERT_WEBHOOK_URL` at an HTTPS endpoint that
  accepts a JSON `POST` and returns a 2xx response within `timeout_s` (5 s default).
- **Slack:** create an incoming webhook in the Slack app settings, copy the URL into
  `RESMON_ALERT_WEBHOOK_URL`, and set `kind = "slack"`. The body is `{"text": "..."}`.
- **Discord:** in the channel settings, open **Integrations → Webhooks**, create a webhook, copy its URL into
  `RESMON_ALERT_WEBHOOK_URL`, and set `kind = "discord"`. The body is `{"content": "..."}`.
- **SMTP email:** set `host`, `port`, `username`, `from`, `to`, and `use_tls`. Port 587 uses STARTTLS when
  `use_tls = true`; port 465 uses implicit TLS. Put the password in `RESMON_SMTP_PASSWORD` only. For Gmail, use
  `smtp.gmail.com`, port 587, and an app password; for a local test server, use `host = "127.0.0.1"` and
  `use_tls = false`.

With auth on, `/api/v1/alerts` and `/api/v1/alerts/*` are owner-only (guests get `401 unauthorized`, including
GET) and writes need `X-Resmon-CSRF`. Use the **Alert delivery** panel to send a test message, mute for 1 hour, or
clear the mute. Event alerts require `run` or `collect` mode; `serve` has no dispatcher. The full webhook URL and
SMTP password never appear in the UI, API, logs, or error text.

#### Threshold editor (v2 Phase 3)

The dashboard **Thresholds** panel edits the ten static/hysteresis values and saves one override row in
`app_settings` under key `thresholds` (schema v5). Effective precedence is saved dashboard override > environment >
`config.toml` > built-in default; no new config key or environment variable is added. Validation bounds are
percent thresholds `> 0` and at most 100, rate thresholds `> 0` and at most 10 GiB/s, trigger/clear samples 1–100,
clear margin percent 0–50 and below every percent threshold, and clear margin ratio 0–0.99. The same bounds are
checked at startup for `config.toml`/environment values.

- **Save** validates the full set first. A valid save writes the override row and closes open `static_threshold`
  episodes with `end_reason = "manual"` in one transaction, then applies the values live before the next detection
  step. Static trigger/clear counters reset; z-score windows and open z-score episodes stay untouched. Open episode
  detail in the dashboard warns about this before saving.
- **Reset** deletes the override row and restores configured values, applying the same manual-close/live rules when
  the values differ.
- **Preview** replays recorded samples on a read-only connection for `1h`, `6h`, `24h` (default), or `7d` and
  changes nothing. It shares the replay logic behind `resmon calibrate` (`resmon/replay.py`).
- With auth on, `GET`, `PUT`, `DELETE /api/v1/thresholds`, and `POST /api/v1/thresholds/preview` are owner-only
  (demo and locked guests get `401 unauthorized`); writes and preview need `X-Resmon-CSRF`. Demo guests see fixed
  built-in sample thresholds in `/api/v1/health` and no real override values.
- **Render/free hosting:** SQLite on a free Render instance is temporary. A saved override resets after a restart
  unless the disk is persistent or the values are copied to `config.toml` or environment settings. The demo and
  locked health payloads never expose owner thresholds.

#### Prometheus metrics endpoint (v2 Phase 4)

Set `[metrics] enabled = true` and `RESMON_METRICS_TOKEN`, restart, then scrape `GET /metrics` with
`Authorization: Bearer <token>`. With auth off and no token, the endpoint is open for local use; with auth on, an
owner session also works; demo guests never get it. On Render, add `RESMON_METRICS_TOKEN` as a secret environment
variable and point Prometheus at the `https://` service URL. Scrape configuration, metric list, and the Grafana
import steps are in [`PROMETHEUS.md`](PROMETHEUS.md).

#### Storage by volume and network by adapter (v2 Phase 5)

No setting is needed. `resmon run` starts two small helper threads next to the collector: per-adapter counters every
interval and a volume scan every 30 intervals. They only keep a live snapshot in memory for `GET /api/v1/volumes` and
`GET /api/v1/interfaces`; nothing is written to the database. A slow network mount can delay only the volume list.
`resmon serve` and `resmon collect` do not run them; the dashboard then says the breakdowns need the collector on
this machine. On Render the tables show the server's own volumes and adapters, and demo guests see fixed sample
names only.

#### Terminal view (v2 Phase 7)

No setting is needed. `python -m resmon watch [--refresh-ms 2000] [--count N | --once] [--no-color]` opens the
database at `--db` / `storage.path` read-only and prints the newest sample every refresh (minimum 500 ms). It makes
no HTTP or network request and does not collect: run it on the machine that holds the database, next to
`resmon run` or `resmon collect` (over SSH for a server). It cannot watch the Render demo from your laptop, because
that database lives on the Render disk. In a terminal it clears the screen and colours values at or above the
effective static limits; piped or redirected output is plain ASCII with no escape codes. `--no-color` or a
non-empty `NO_COLOR` removes colour. Exit codes: `0` after `--once`/`--count` or Ctrl+C, `2` when the database is
missing, empty, locked (after one retry), or damaged.

#### Capacity forecast and HTML reports (v2 Phase 6)

`[forecast] min_samples` (default 12) and `min_span_hours` (default 1.0) control when a disk trend is shown; until
then the dashboard says "Not enough data". Disk space is read every 30 intervals, so with the default 5 s interval
the first estimate appears after about an hour of collection.

```powershell
python -m resmon report --last 24h --out report.html          # file; omit --out for stdout
python -m resmon report --from=-7d --out week.html            # write negative times as --from=-7d
python -m resmon report --last 24h --out r.html --deliver email
```

The command opens the database read-only, so it is safe to run while `resmon run` is collecting. Exit codes: `0`
ok, `2` invalid range (over 31 days, `from >= to`), `1` database unavailable or delivery failed (the file is still
written first). `--deliver webhook|email` needs `[alerts] enabled = true` and a ready channel (§3.3 alert
settings); email attaches the HTML file, a generic webhook receives it as `report_html` in the JSON body, and
Slack/Discord receive a one-line summary because their incoming webhooks accept no file. Report deliveries are not
written to the delivery history (the database is read-only here).

### 3.4 Validation

Invalid configuration fails **at startup**, before any collection:

| Invalid | Behavior |
|---|---|
| `interval_ms < 500` or `> 10000` | Exit 2 with "collector.interval_ms must be between 500 and 10000, got 100" |
| `public_demo` not `off` or `sample` | Exit 2 with "api.public_demo must be 'off' or 'sample'" |
| `alerts.cooldown_minutes < 0` | Exit 2 with "alerts.cooldown_minutes must be 0 or more" |
| `alerts.min_severity` not `warning` or `critical` | Exit 2 with "alerts.min_severity must be 'warning' or 'critical'" |
| `alerts.webhook.kind` not `generic`, `slack`, or `discord` | Exit 2 with the allowed values |
| `alerts.webhook.timeout_s <= 0` | Exit 2 with "alerts.webhook.timeout_s must be greater than 0" |
| `alerts.email.port` outside 1–65535, or an empty `to` entry | Exit 2 with the invalid value or "alerts.email.to entries must not be empty" |
| Anomaly percent threshold outside 0–100, rate threshold outside 0–10 GiB/s, trigger/clear samples outside 1–100, clear margin percent outside 0–50 or not below every percent threshold, or clear margin ratio outside 0–0.99 | Exit 2 with the invalid key and its allowed range (C-04) |
| Unknown key | Warning listing the key; startup continues (typos in optional keys should not block a demo, but must not pass silently) |
| Unwritable `storage.path` directory | Exit 2 with the path and the OS error |
| `port` in use | Exit 1 with "port 8000 already in use (try RESMON_PORT=8001)" |
| Retention 0 | Allowed: pruning disabled for that table (§5.3) |

---

## 4. Run modes

### 4.1 All-in-one (default)

```bash
python -m resmon run
```

Starts the collector thread, initialises the database, and serves the dashboard on
`http://127.0.0.1:8000`. `Ctrl-C` performs the ordered shutdown described in `SYSTEM_ARCHITECTURE.md` §7.

```bash
python -m resmon run --interval-ms 2000 --port 8001
```

### 4.2 Collector only

```bash
python -m resmon collect
```

Samples and stores; no HTTP server. Useful for measuring overhead (T-PERF-01) and for running history
collection while the dashboard is not needed. Runs until `Ctrl-C`.

### 4.3 Server only

```bash
python -m resmon serve
```

Serves the API and dashboard from the existing database. `/health` reports `collector.state = "stopped"`, so the
UI shows stored history and a stopped collector rather than pretending data is live. Use this to demonstrate the
dashboard against previously recorded data.

### 4.4 Diagnostic commands

| Command | Purpose |
|---|---|
| `resmon probe --count N [--json]` | Prints N readings without touching the DB; the first thing to run when a metric looks wrong |
| `resmon db init` | Creates the schema if missing; prints the schema version |
| `resmon db stats [--window 10m]` | Row counts, oldest/newest sample, gap count, DB size, per-metric baseline mean/σ (used for calibration) |
| `resmon db prune [--dry-run] [--vacuum]` | Applies retention now; `--dry-run` reports only; `--vacuum` reclaims file space (slow, offline) |
| `resmon db check` | `PRAGMA quick_check` + schema version + write test |

All commands are safe to run while another instance is collecting, except `db prune --vacuum` and `db check`,
which should be run with the collector stopped.

---

## 5. Operations

### 5.1 Directory layout at runtime

```
system-resource-monitor/
├── data/
│   ├── resmon.db            # primary database (P-02)
│   ├── resmon.db-wal        # WAL (transient; part of DB state)
│   ├── resmon.db-shm        # shared-memory index (transient)
│   ├── hosts/               # v2 Phase 10, only after `resmon host add`: registry.db + <id>.db per agent
│   └── backups/             # pre-migration copies (created as needed)
├── logs/
│   └── resmon.log           # rotating, 5 x 2 MiB (P-30)
```

`data/` and `logs/` are created on first start and are never committed (`.gitignore`).

### 5.2 Logs

- Rotating file handler, 5 files × 2 MiB, at `logs/resmon.log`; console at INFO, file at the configured level.
- One line per startup with versions, config, and platform; one line per shutdown with totals.
- **Rate limiting is mandatory** for repeated conditions: a metric that fails every second logs once per
  transition plus an aggregate count, not tens of thousands of lines per day (`RESOURCE_COLLECTION.md` RC-10).
- Expected WARN messages that are *not* errors: `disk_io unsupported on this platform` (macOS),
  `collection_gap duration=…`, `counter_reset metric=…`, `sample_skipped duplicate_timestamp`.

### 5.3 Retention and pruning

Automatic (startup + every `prune_interval_s`): samples 7 days, closed events 90 days, closed runs 90 days; open
episodes are never pruned (`PROJECT_SPECIFICATION.md` §7.2).

Manual:

```bash
resmon db prune --dry-run     # what would be removed
resmon db prune               # apply
resmon db prune --vacuum      # apply + reclaim disk (needs ~DB-size free space; stop the collector first)
```

Retention 0 disables pruning for that table. Lowering `retention_days.samples` to 1 is a valid way to keep a
small demo database; the change is visible in `/health` only as a smaller `size_bytes`, so note it in the report.

### 5.4 Backup and restore

```bash
# consistent online backup (recommended; works while running; needs the sqlite3 CLI on PATH)
sqlite3 data/resmon.db ".backup 'data/backups/resmon-$(date +%Y%m%d-%H%M).db'"

# simplest offline method
# stop the app, then copy resmon.db, resmon.db-wal, resmon.db-shm together
```

Restore: stop the app, replace `data/resmon.db` (and delete any stale `-wal`/`-shm` files from the *new* state if
they do not belong to the restored file), start again. Verify with `resmon db check`.

Backups are not automatic and not scheduled: a course project does not need a backup service, but a demo
machine dying the night before submission does benefit from a manual copy. Take one before §5.5.

### 5.5 Upgrades and migrations

1. Back up the database (§5.4).
2. Pull the new code, re-run `pip install -r requirements.txt` if dependencies changed.
3. Start the app. Migrations run automatically; a copy of the pre-migration DB is written to
   `data/backups/resmon-v{old}-{timestamp}.db`.
4. Verify: `resmon db check`, then confirm `/api/v1/health` reports the expected `storage.schema_version`.
5. If `user_version` is **higher** than the code supports, the app refuses to start — downgrading is not
   supported and must never guess at a schema.

### 5.6 Resetting history

```bash
# stop the app first
rm -f data/resmon.db data/resmon.db-wal data/resmon.db-shm
resmon db init
```

This deletes all history. It is the documented way to produce a clean demo dataset.

---

## 6. Starting automatically (optional)

Not required for the course demo; documented so the tool can be used "for real" without a terminal left open.

**Windows Task Scheduler** (run at logon, no elevated rights):

```text
Program:   D:\...\system-resource-monitor\.venv\Scripts\python.exe
Arguments: -m resmon run
Start in:  D:\...\system-resource-monitor
```

**Linux systemd (user unit)** — `~/.config/systemd/user/resmon.service`:

```ini
[Unit]
Description=resmon system resource monitor

[Service]
WorkingDirectory=%h/system-resource-monitor
ExecStart=%h/system-resource-monitor/.venv/bin/python -m resmon run
Restart=on-failure

[Install]
WantedBy=default.target
```

```bash
systemctl --user enable --now resmon.service
```

Both rely on the application's own start/stop ordering (`SYSTEM_ARCHITECTURE.md` §7); do not add a second
supervisor around a process that already manages its collector thread.

**Scheduled reports (v2 Phase 6).** Run `resmon report` on the machine that holds the database:

```text
Windows Task Scheduler, daily at 08:00:
Program:   D:\...\system-resource-monitor\.venv\Scripts\python.exe
Arguments: -m resmon report --last 24h --out reports\daily.html --deliver email
Start in:  D:\...\system-resource-monitor
```

```cron
0 8 * * * cd $HOME/system-resource-monitor && .venv/bin/python -m resmon report --last 24h --out reports/daily.html --deliver email
```

A Render Cron Job cannot do this for the hosted demo: it runs in a separate container without the web service's
disk, so it cannot read that SQLite file. On Render, download a report from the dashboard or
`GET /api/v1/report` instead.

---

## 7. Security and exposure

| Topic | Position |
|---|---|
| Default bind | `127.0.0.1` — reachable only from the local machine |
| Authentication | Optional single-owner login (v2 Phase 1). Auth is off unless `RESMON_AUTH_PASSWORD` is set. Without it, the API is read-only and exposes host telemetry to anyone who can reach it |
| Public demo mode | `api.public_demo = "sample"` (or `RESMON_PUBLIC_DEMO=sample`) requires auth to be on and serves a temporary fictional sample database to guests. Real host data, paths, and process names are not returned to guests |
| Changing the bind | `RESMON_HOST=0.0.0.0` with auth off is **unsafe on any shared or public network**: it publishes machine telemetry and system metadata. Use owner login (and preferably the sample demo for guests) or an SSH tunnel (`ssh -L 8000:127.0.0.1:8000 host`) |
| Secrets | Optional `RESMON_AUTH_PASSWORD`, `RESMON_SESSION_SECRET`, `RESMON_ALERT_WEBHOOK_URL`, and `RESMON_SMTP_PASSWORD` (environment-only). Passwords are hashed in memory with PBKDF2; sessions use signed `HttpOnly` cookies. The whole webhook URL and the SMTP password never appear in logs, API responses, UI, or error text |
| Files served | Only `resmon/api/static/`; no path from a request is resolved to a filesystem path |
| SQL | Parameterised only; no string-built queries |
| Outbound traffic | None at runtime by default (NFR-10, V2-D06); the overview, dashboard and static `/docs` pages load no external assets. When alert delivery is enabled, the dispatcher and the test endpoint send only to the configured webhook or SMTP host with timeouts. `/api/docs` loads Swagger UI assets from a CDN — it is separate from the static documentation page; set `api.docs_enabled = false` for a strictly offline session, or use `/openapi.json` instead (`API_SPECIFICATION.md` §1) |
| Privileges | None required; the tool never modifies system settings (RC-12) |
| Process data | Opt-in (OE-01): `--processes` or `api.expose_processes = true`. Only process **name, PID, CPU and RSS** are collected; command lines, usernames and paths are never read, so the exposure is what Task Manager shows any local user. Public demo guests get fictional `demo-*` process rows only |
| Agent hosts (v2 Phase 10) | `POST /api/v1/ingest` always needs a host token, even with login off. Tokens are random, shown once, stored as SHA-256 hashes, compared in constant time and never logged. Host management needs owner + CSRF, or a loopback client with login off. Use HTTPS for remote agents |
| CSRF and login limits | State-changing requests from an owner session require `X-Resmon-CSRF`; login allows 10 failed attempts per client per minute, then `429` with `Retry-After`. Sessions expire after 7 days |

---

## 8. Running in a container (optional, not the supported demo path)

A Dockerfile is **not** part of the deliverable, because containerization changes what the metrics mean and the
project's correctness claims are about the host. If someone needs it anyway:

```dockerfile
FROM python:3.13-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY resmon ./resmon
COPY config.example.toml ./config.toml
EXPOSE 8000
CMD ["python", "-m", "resmon", "run", "--port", "8000"]
```

```bash
docker build -t resmon .
docker run --rm -p 127.0.0.1:8000:8000 -v "$PWD/data:/app/data" resmon
```

```bash
docker run --rm --cpus 0.5 --memory 512m -p 127.0.0.1:8000:8000 -v "$PWD/data:/app/data" resmon
```

**Container-aware metrics (v2 Phase 9).** With `--cpus` and/or `--memory` (or Kubernetes limits), the default
`collector.container_mode = "auto"` reads the cgroup and shows CPU against the quota (100 % = 0.5 CPU above) and
memory against the limit; the dashboard masthead shows `Container limit: 0.5 CPU · 512.0 MiB`. Without limits, or
with `RESMON_CONTAINER_MODE=off`, the host/VM view of v1 is shown. `resmon run` prints `container limits: ...` at
start when they apply. Do not mix host-mode and container-mode rows in one database: start a fresh one when you
switch.

Limitations that **must** be stated if this is used:

- Only CPU and memory follow the cgroup limits. Disk I/O, disk space and network are the counters the container
  sees; cgroup I/O or network limits are not read.
- Per-core CPU (heatmap) and kernel counters still describe the host CPUs.
- Disk and network counters may reflect host devices depending on the platform and driver.
- Without `SYS_PTRACE`/host `/proc` mounts, some per-process information is unavailable.
- The bind mount is what preserves history across container restarts.

The supported, tested deployment is a native process on the monitored machine.

---

## 9. Troubleshooting

| Symptom | Likely cause | Action |
|---|---|---|
| `ModuleNotFoundError: resmon` | Running from the wrong directory | Run from the repository root, or `pip install -e .` |
| `error: port 8000 already in use` | Previous instance still running, or another app | `RESMON_PORT=8001 python -m resmon run`; find the old process with `netstat -ano \| grep 8000` (Windows) or `ss -ltnp` (Linux) |
| Dashboard loads but charts are empty | No samples yet (**collecting**), empty range, or a clock mismatch | Check `/api/v1/samples/latest`; check the status bar; confirm the window is not in the future |
| Charts show "unavailable" for disk | macOS platform limitation (L-06) | Expected; documented in the UI text and the report |
| `database is locked` persisting beyond 5 s | Another process (or `db prune --vacuum`) holds the write lock | Stop the other instance; see E-09 — two collector instances are not supported |
| `sqlite3.OperationalError: attempt to write a readonly database` | DB directory not writable, or a read-only mount | Fix permissions or set `RESMON_DB_PATH` to a writable location |
| `UnicodeEncodeError` in the console (Windows, non-UTF-8 code page) | Legacy console encoding | `PYTHONIOENCODING=utf-8 python -m resmon run`, or use Windows Terminal; CLI output avoids box-drawing characters for this reason |
| First CPU value looks wrong / stuck at 0 | Priming was skipped or the interval is below 500 ms | Confirm `interval_ms >= 500`; report as a defect if priming is not applied (L-01) |
| CPU far higher than Task Manager | Different normalization (all logical CPUs vs. per-core) or different sampling windows | Read `RESOURCE_COLLECTION.md` §8.3; compare 30 s averages (T-ACC-03) |
| No anomalies ever appear | Thresholds above this machine's normal load, or z-score still warming up (it cannot fire before 60 samples ≈ 5 min at the default, and the baseline is not full until 300 samples ≈ 25 min) | Calibrate (`ANOMALY_DETECTION.md` §9); check `resmon db stats` baseline; verify with `scripts/generate_load.py` |
| Firewall prompt on first run | Windows Defender Firewall sees the listening socket | Allow on loopback only, or bind to `127.0.0.1` explicitly (default) |
| App uses more disk than expected | Retention lowered? Pruning failing? WAL grown? | `resmon db stats`; check logs for prune errors; `db prune --vacuum` offline |

---

## 10. Deployment checklist (for the demo machine)

- [ ] Python 3.11+ available; `python --version` recorded
- [ ] venv created; `requirements.txt` installed; `resmon probe` works
- [ ] `config.toml` present; thresholds calibrated (`ANOMALY_DETECTION.md` §9, recorded in `DECISIONS.md`)
- [ ] `resmon db init` succeeds; `resmon db check` reports ok
- [ ] `resmon run` serves the dashboard at the expected port
- [ ] One baseline session recorded (≥ 30 minutes at the default interval, so the z-score window is full)
- [ ] Demo load script runs and produces exactly one CPU episode
- [ ] Database backed up to an external location
- [ ] Browser zoom at 100 %; projector resolution checked (the layout collapses below 900 px)
- [ ] Machine's own antivirus/power settings will not sleep mid-demo (a sleep gap is *demonstrable*, but not
      during the middle of the important part)
