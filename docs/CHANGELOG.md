# Changelog

All notable changes to this project are documented here. Format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions follow [Semantic Versioning](https://semver.org/).

Two things are tracked: the **application** and the **documentation set**. Documentation-only releases are
labelled explicitly, because a version number that implies working software when none exists would be misleading.

---

## [Unreleased]

### Added — v2 Phase 10 Part A: multi-host server (registry, ingest, host-scoped reads)

- **Hosts:** `resmon/hosts.py` keeps a registry in `<server.hosts_dir>/registry.db`. Each agent host has its own
  SQLite database with the normal schema; this server's database is the host `local`. Host tokens (`rmh_` + 32
  random bytes) are shown once, stored only as SHA-256 hashes, compared in constant time and never logged.
  Removing a host revokes its token and renames its database `<id>.db.removed-<UTC stamp>` (never deleted).
- **Ingest:** `POST /api/v1/ingest` needs `Authorization: Bearer <host token>` even with login off and skips the
  owner/CSRF gate. Batches (≤ 4 MiB, ≤ 2000 samples, 500 events, 20 runs, optional system facts and thresholds)
  are validated in full (`resmon/ingest.py`; the first bad field is returned as `details.path`) and written in one
  transaction by `repository.ingest_batch`: samples deduplicated by `ts_ms`, events upserted by
  `(rule, metric, started_at_ms)`, runs by `started_at_ms`. Returns accepted/duplicate counts and `last_ts_ms`.
  Host databases follow the server's retention.
- **Host API:** `GET /api/v1/hosts` (status, newest sample, count, size; demo guests see only the sample host),
  `POST /api/v1/hosts` (token returned once), `DELETE /api/v1/hosts/{id}`. Owner + CSRF with login on; loopback
  clients only with login off.
- **`?host=`:** every read route accepts it (default `local`; unknown → 404; demo guests cannot see real ids).
  `/system` and `/health` show what the agent reported; `/samples` and reports use the agent's interval. The
  threshold editor and alerts are local-only (400); processes (404) and live breakdowns (`not_collecting`) too.
- **CLI:** `resmon host add ID [--name NAME]`, `resmon host list`, `resmon host remove ID`.
- **Config:** `[server] hosts_dir = "data/hosts"`, env `RESMON_HOSTS_DIR`. Nothing is created until a host is
  added; the `samples` schema and single-host behaviour are unchanged.
- **Docs:** API §4.16, DATABASE_DESIGN §12, PROJECT §6.11, DEPLOYMENT (hosts, HTTPS for agents, layout, security),
  README, docs page, config example, ROADMAP (split + note), D-044.
- **Tests:** `tests/test_multihost.py` adds 32 tests: registry (hash-only storage, id rules, duplicates, existing
  files, removal), ingest (idempotent replay, event close, stale open episode, token missing/wrong/revoked/other
  host, auth-on gate exemption, 10 invalid-sample cases, bad events, batch and body limits), `?host=` on every read
  route with isolation and 404s, `/hosts` in open/loopback, remote, owner + CSRF and demo modes, and the CLI.
  Full suite: 333 passed; `ruff check .` clean.

### Added — v2 Phase 9: container-aware metrics from Linux cgroups

- **Collector:** `resmon/collector/container.py` reads cgroup v2 (`cpu.max`, `cpu.stat`, `memory.max`,
  `memory.current`, `memory.stat`, `memory.swap.current`) and cgroup v1 as best effort. Inside a limited Linux
  container CPU % is relative to the quota (100 % = the allowance, clamped) and memory uses the limit as total and
  usage minus inactive file cache as used; cgroup v2 swap replaces host swap when present. Disk, network, per-core
  CPU and kernel counters are unchanged. A quota or limit at or above the host limits nothing.
- **Fallback:** missing, unreadable or malformed files keep or switch that metric to the host value, with one warning
  and a `fallbacks` entry; sampling never fails and no value is invented. Windows, macOS and unlimited Linux keep v1
  behaviour (the source is not wrapped).
- **Config:** `collector.container_mode = "auto" | "off"`, env `RESMON_CONTAINER_MODE`.
- **API:** `/api/v1/system` adds `container` (`mode`, `detected`, `cgroup_version`, `cpu_source`, `memory_source`,
  `cpu_quota_cores`, `memory_limit_bytes`, `reason`, `fallbacks`); `/api/v1/health` adds a summary and fallback
  warnings. `serve` reports `not_collecting`; demo guests get fictional facts.
- **Dashboard:** `Container limit: 0.5 CPU · 512.0 MiB` masthead line when limits apply (checked in dark and light).
- **CLI:** `resmon run`/`collect` print the limits at start; `resmon probe` and the `resmon init` probe use the same
  source.
- **Measured:** on a real WSL2 cgroup v2 kernel, a `CPUQuota=50%`/`MemoryMax=512M` scope was detected as 0.5 CPU /
  512 MiB from the nested `/proc/self/cgroup` path; one busy thread read 96–100 % at 0.5 CPU and 49–53 % at 2 CPU.
  Extra reads cost about 0.46 ms per tick (0.009 % of one core at 5 s).
- **Docs:** RESOURCE_COLLECTION §2.8, PROJECT L-12/OE-08/§6.10, API §4.2, DASHBOARD §18, DEPLOYMENT (Docker limits,
  Render note), README, docs page, config example, ROADMAP, D-043, measurements.
- **Tests:** `tests/test_container.py` adds 21 tests on fake v2/v1 trees: detection, nested path, unlimited and
  oversized limits, v1, non-Linux/off/no hierarchy, invalid and unreadable files, quota math with clamp and reset,
  working-set memory and swap, pass-through metrics, mid-run fallback with one warning, collector integration,
  `/system`/`/health`, `serve`, demo, config, and source wrapping. Full suite: 301 passed; `ruff check .` clean.

### Added — v2 Phase 8: `resmon init` setup wizard

- **Command:** `resmon init [--config PATH] [--force] [--non-interactive]` asks for the bind host and port, sampling
  interval, sample retention, CPU/memory/disk/network static thresholds (rates in MiB/s) and the database path.
  Defaults come from `Config()`; each answer is checked by the real `validate` and asked again when invalid. A
  non-loopback host prints an auth warning. No password, token or webhook URL is asked for.
- **Probe:** one reading with the chosen settings shows CPU, memory, disk space, and any unavailable metric group; a
  failure is reported and the config is still written.
- **Safe writing:** only the chosen keys are written, checked by `load_config` from a temporary file, then moved into
  place atomically. An existing file is refused unless `--force`, which keeps `config.toml.bak-YYYYMMDD-HHMMSS`.
  Exit `2` when nothing was written. The next steps name `python -m resmon run`, `resmon calibrate`, and the auth
  and alert environment variables.
- **Docs:** README quickstart and command table (also adds the missing `report` and `watch` rows), DEPLOYMENT §3.1,
  PROJECT §6.9, docs page, ROADMAP, D-042.
- **Tests:** `tests/test_init_wizard.py` adds 17 tests with scripted input, a fake probe source and a fake clock:
  defaults round-trip with types, global `--config`, re-asking invalid port/interval/retention/threshold answers,
  escaped paths, input ending early, refusal and `--force` backups, no partial file on a failed check, unwritable
  targets, probe availability problems and probe failure, loopback detection. Full suite: 280 passed;
  `ruff check .` clean.

### Added — v2 Phase 7: `resmon watch` terminal view

- **Command:** `resmon watch [--refresh-ms 2000] [--count N | --once] [--no-color]` prints the newest stored sample
  from the local database (read-only, no server, no network): local time, sample age, CPU, memory, disk I/O, disk
  space, network, and open anomaly episodes by severity, in binary units with `n/a` for missing values. `STALE`
  appears when the newest sample is older than 3 × its interval. The refresh floor is 500 ms.
- **Terminal handling:** clear screen and colour only on a VT-capable terminal (Windows console VT enabled via
  `SetConsoleMode`); colour marks values at or above the effective static limits and open critical episodes, and is
  removed by `--no-color` or `NO_COLOR`. Piped output is plain ASCII without escape codes.
- **Errors:** missing, empty, locked, or damaged databases print one clear line and exit `2`; database errors are
  retried once after 0.5 s. Ctrl+C exits `0`.
- **Repository:** `open_event_counts` (open episodes per severity).
- **Docs:** README, DEPLOYMENT (local-database scope; SSH for servers), PROJECT §6.8, docs page, ROADMAP, D-041.
- **Tests:** `tests/test_watch.py` adds 20 tests with an injected clock and sleeper: units and counts, stale
  boundary, gap rows, `--count`/`--once`/refresh floor, Ctrl+C, argument errors, missing/empty/corrupt/locked
  databases, transient read retry, TTY clear and colour vs `--no-color`, aligned columns with colour, ANSI
  detection, age formatting, and no database write. Full suite: 263 passed; `ruff check .` clean.

### Added — v2 Phase 6: capacity forecast and standalone HTML reports

- **Forecast:** `resmon/forecast.py` fits a least-squares line through the stored used space of the monitored path
  in one SQL aggregate. It ignores gap rows, null values, and rows with a different total size. States:
  `insufficient_data` (below `[forecast] min_samples` = 12 or `min_span_hours` = 1.0), `not_rising` (no date),
  `rising` (dates to 90 % and 100 %, `reached`, or `beyond_horizon` past 10 years). New `GET /api/v1/forecast`
  (`window=1h|6h|24h|7d`, default `7d`).
- **Reports:** `resmon/report.py` renders one self-contained ASCII HTML file with host facts, summary statistics,
  four inline SVG charts (≤ 240 points, broken at gaps, limit lines), anomaly episodes (newest 200), the forecast,
  effective thresholds, and notes on unavailable metrics and gaps. A4 print CSS; no scripts, fonts, images, or
  external references; times in UTC. New `GET /api/v1/report` (`window` or `from`/`to`, ≤ 31 days) with a download
  filename, and `resmon report --last 24h | --from/--to [--out PATH] [--deliver webhook|email]`. Both render the
  same bytes for the same range and clock. Demo guests get a sample report with fictional host facts.
- **Delivery:** `AlertMessage` gains an optional attachment. Email attaches the report, a generic webhook gets
  `report_html` in its JSON, Slack/Discord get a one-line summary. Delivery failure exits `1` after the file is
  written; a bad range exits `2`. The CLI opens the database read-only and writes no delivery row.
- **Dashboard:** new **11 Capacity forecast** panel (used percent, trend, dates only when rising, method note,
  refreshed every 60 s) and an **HTML report** download link. Alert delivery, Thresholds, and Window statistics are
  renumbered 12 to 14. Checked with headless Edge in dark and light themes at 1280 px and 390 px.
- **Config:** `[forecast] min_samples` (≥ 2) and `min_span_hours` (> 0), validated at startup.
- **Docs:** API §4.14–4.15, PROJECT §6.7, DASHBOARD §17, DEPLOYMENT (report command, Task Scheduler and cron;
  a Render Cron Job cannot read the web service's SQLite disk), README, docs page, ROADMAP, D-040.
- **Tests:** `tests/test_forecast_report.py` adds 22 tests: known slope and ETA, 7-day precision, flat/falling,
  sparse, gapped and resized-volume data, horizon and reached targets, config validation, standalone/ASCII/escaping
  checks, missing metrics, range rules, API headers and errors, API-vs-CLI parity, demo/locked/CSRF, CLI file and
  exit codes, webhook/email delivery and failures with fakes, SMTP attachment, and no database write. Full suite:
  243 passed; `ruff check .` clean.

### Fixed — v2 Phase 6

- The demo disk grew about 24 000× too fast and reached its cap after about 1.6 hours; it now grows about 2 GiB per
  day, so the demo forecast shows a realistic rising trend.

### Added — v2 Phase 5: per-volume storage and per-adapter network views

- **Live breakdowns:** `resmon/collector/breakdowns.py` adds `BreakdownMonitor` with two daemon threads separate
  from the collector. Per-adapter byte counters are read every interval and turned into bytes/s with the same
  guards as the total network rates: first reading `null`, a gap `null`, a counter reset `0.0`. Local volumes are
  scanned every C-03 stride (30 intervals). Optical drives are skipped without being read; failing or zero-size
  mounts are skipped and counted. A hung mount stalls only the volume thread.
- **API:** `GET /api/v1/volumes` (`sampled_at_ms`, `stride_s`, `skipped`, `volumes[]` with device, fstype,
  total/used/available bytes, used percent) and `GET /api/v1/interfaces` (`sampled_at_ms`, `interval_ms`,
  `interfaces[]` with name, sent/recv bytes/s, availability). Both always return `200` with a `state` field:
  `ok`, `warming_up`, `not_collecting` (`resmon serve`), `unsupported`, `access_denied`, or `error`. Locked guests
  get `401`; demo guests get fixed sample volumes and adapters. `/api/v1/system` is unchanged.
- **Dashboard:** new **09 Storage by volume** (used, total, usage bar that turns critical at 90 % or more) and
  **10 Network by adapter** (sent, received) panels, with captions, binary units, `unavailable` / `measuring…`
  instead of `0`, and a note on VPN/virtual double counting and Windows loopback. Alert delivery, Thresholds, and
  Window statistics are renumbered 11 to 13. Checked with headless Edge in light and dark themes, at 1280 px and at
  a true 390 px width (no horizontal overflow), in `run`, `serve`, and demo states.
- **No storage change:** nothing is written to the database; the schema stays at v5.
- **Measured:** the two threads used 0.039 % of one core at the default 5 s interval and 0.469 % at 1 s (process
  CPU over 120 s, real psutil). Thread-time counters gave 0.091 % and 0.495 %. At 5 s the collector plus breakdowns
  stay well under NFR-01's 1.0 %. The Windows per-adapter call costs about 4.7 ms and dominates this cost.
- **Tests:** `tests/test_breakdowns.py` adds 14 tests: volume filtering, failure states, the C-03 stride, adapter
  rates (first null, numeric, gap, reset, new/vanished adapters), a protected adapter read, hung-mount isolation,
  API `not_collecting`/live/demo/locked, no schema change, and OpenAPI listing. Full suite: 221 passed;
  `ruff check .` clean.

### Added — v2 Phase 4: Prometheus metrics endpoint and Grafana example

- **`GET /metrics`:** Prometheus text exposition (`text/plain; version=0.0.4; charset=utf-8`), off by default via
  `[metrics] enabled = false`. 22 gauges: `resmon_info{version}`, CPU percent, memory used/total/available, swap
  used, disk read/write and network sent/received bytes per second, disk-space used/total, context switches,
  interrupts and system calls per second, process count, sample age, collector running, storage writable, open
  anomaly episodes, stored samples, and `resmon_metric_available{metric}` for the five metric groups.
- **Access:** `RESMON_METRICS_TOKEN` bearer token (environment-only secret, constant-time compare). A wrong bearer
  token is always rejected. Without a bearer token, local auth-off mode is open when no token is set and auth-on
  mode needs an owner session. Demo and locked guests get `401` with `WWW-Authenticate: Bearer`; the disabled
  endpoint is `404`.
- **No fake zeros, bounded labels:** unavailable values are omitted and their group's availability is `0`; a
  missing database gives `resmon_storage_writable 0` with the counts omitted. Labels are limited to `version` and
  the fixed metric-group names.
- **Docs:** new `docs/PROMETHEUS.md` (access table, metric list, scrape config, Grafana import) and
  `docs/examples/grafana-resmon.json`. The API specification, project specification §6.5, deployment guide,
  `config.example.toml`, and README are updated. `API_SPECIFICATION.md` §2 now also lists the Phase 3 threshold
  routes, and §7 no longer claims threshold writes are omitted.
- **Measured:** on the development laptop with a live 1 s collector, 20 scrapes took a median of 7.4 ms (max 29 ms)
  end to end with `curl`. A scrape body is about 3.5 KB. The official `prometheus_client` parser, used only for
  this check and not added as a dependency, read all 22 families.
- **Tests:** `tests/test_prometheus.py` adds 16 tests for config, disabled 404, open/token/auth/demo access, values
  matching `/api/v1/samples/latest`, omitted unavailable values, empty and missing databases, bounded labels,
  deterministic rendering and label escaping, and doc/Grafana metric names.

### Fixed

- **Starlette 1.x compatibility:** `create_app` registered demo cleanup with `app.add_event_handler`, which
  Starlette 1.x (allowed by `fastapi>=0.115,<1.0`) removed. Creating the app in public sample demo mode then
  raised `AttributeError`, so 4 tests failed. Cleanup now runs in a FastAPI `lifespan` handler, and a new test
  checks that the demo temp directory is removed on shutdown.
- **Lint:** `ruff check` flagged a nested `if` (SIM102) in alert cooldown suppression; it is now one condition with
  the same behavior.
- Full suite: 207 passed; `ruff check .` clean.

### Added — v2 Phase 3: dashboard threshold editor with history replay

- **Threshold editor:** new full-width **Thresholds** panel on the dashboard with all ten editable static/hysteresis
  values: CPU and memory percent, disk read/write and network sent/received rates (shown in MiB/s), trigger and
  clear samples, clear margin percent, and clear margin ratio. It shows the source of each value, inline field
  errors, a visible pre-save warning about closing open static episodes, a Preview button with window select
  (`1h`, `6h`, `24h` default, `7d`), Save, and Reset. After a save or reset, `/health` and chart limit lines use the
  new effective values.
- **Persistence and precedence:** schema version 5 adds `app_settings` (`key`, JSON `value`, `updated_at_ms`).
  The override row uses key `thresholds`; effective precedence is saved UI override > environment > `config.toml`
  > built-in default. Reset deletes the row. Old databases migrate automatically with all rows intact.
- **Validation:** percent thresholds `> 0` and at most 100; rate thresholds `> 0` and at most 10 GiB/s (C-01);
  trigger/clear samples `1..100`; clear margin percent `0..50` and below every percent threshold; clear margin
  ratio `0..0.99`. Invalid `PUT` or preview values return `422 invalid_parameter` with `details.fields` and write
  nothing. Startup config validation applies the same bounds.
- **Live application:** a valid save writes the override row and closes open `static_threshold` episodes with
  `end_reason = "manual"` in one transaction, then updates the shared `ThresholdManager`. The collector applies
  the new rules before its next detection step without a restart; static trigger/clear counters reset and z-score
  windows and open z-score episodes stay untouched.
- **History replay API:** `GET /api/v1/thresholds`, `PUT /api/v1/thresholds`, `DELETE /api/v1/thresholds`, and
  `POST /api/v1/thresholds/preview`. Preview uses a read-only connection and the shared replay function extracted
  to `resmon/replay.py` (also used by `resmon calibrate`), returning current vs. proposed static episode counts
  per metric, window, and sample count. All four routes are owner-only in auth mode (incl. GET/preview) and
  writes need `X-Resmon-CSRF`; demo guests see only an owner sign-in note and fixed demo thresholds in `/health`.
- **`GET /api/v1/health`:** effective thresholds now include the saved override and add `trigger_samples`,
  `clear_samples`, `clear_margin_pct`, and `clear_margin_ratio`.
- **Tests:** `tests/test_thresholds.py` adds 8 tests for bounds, source precedence, schema v5 migration, detector
  manual close/z-score preservation, collector live apply, preview replay parity and read-only behavior, API
  validation/save/reset, demo/locked/auth/CSRF, and corrupt override handling. Full suite: 190 passed;
  `ruff check` clean.

### Added — v2 Phase 2: webhook and email alert delivery

- **Outbound alert delivery:** optional webhook (HTTP `POST`, JSON, 5 s timeout) and SMTP email channels that
  send anomaly messages without an open dashboard. Off by default: with `[alerts] enabled = false`, no transport
  is created and no outbound call can happen. No new dependency; uses stdlib `urllib` and `smtplib`.
- **Triggers and rules:** `open` and severity `escalated` triggers send to each enabled channel that meets
  `min_severity`; `closed` is optional with `notify_on_close = false`. Cooldown is per rule, metric, and channel;
  suppressed rows stay visible with `reason` `cooldown` or `muted`. A mute suppresses all triggers; `test` bypasses
  cooldown and mute.
- **Delivery engine:** a separate daemon dispatcher thread sends due rows in `run` and `collect` modes; it never
  runs on the sampling/detection thread. Failed sends retry with 4 total attempts and 10/60/300 s backoff. Pending
  rows resume after restart; a unique key prevents duplicate `(event_id, trigger, channel)` rows. `serve` has no
  dispatcher and creates no event alerts, but can show history and send tests.
- **Channels and payloads:** webhook `kind` is `generic`, `slack`, or `discord`; generic payload includes
  `event_id`, `trigger`, `rule`, `metric`, `severity`, `started_at_ms`, `ended_at_ms`, `peak_value`,
  `threshold_value`, `sample_count`, `message`, and `app_version`. Slack sends `{"text": ...}`; Discord sends
  `{"content": ...}`.
- **API:** `GET /api/v1/alerts`, `GET /api/v1/alerts/deliveries`, `POST /api/v1/alerts/test`,
  `POST /api/v1/alerts/mute`, and `DELETE /api/v1/alerts/mute`. Management routes are owner-only in auth mode
  (including GET; guests get `401 unauthorized` in demo and locked modes) and check `X-Resmon-CSRF` for writes.
  The test route is synchronous and rate-limited to 5 sends per client per 60 s (`429 rate_limited`,
  `Retry-After`).
- **UI:** new full-width **Alert delivery** panel on the dashboard: channel status and non-secret details, **Send
  test**, **Mute for 1 hour**, **Clear mute**, and delivery history with plain empty, disabled, and failure states.
  Demo guests see only an owner sign-in note and the page never requests alert settings in demo mode.
- **Config and secrets:** `[alerts]` (`enabled`, `cooldown_minutes`, `min_severity`, `notify_on_close`),
  `[alerts.webhook]` (`enabled`, `kind`, `timeout_s`), and `[alerts.email]` (`enabled`, `host`, `port`,
  `username`, `from`, `to`, `use_tls`). `RESMON_ALERT_WEBHOOK_URL` (the whole URL is secret) and
  `RESMON_SMTP_PASSWORD` are environment-only and never appear in API payloads, logs, UI, or error text.
- **Schema:** schema version 4 adds `alert_deliveries` and `alert_state`; existing tables and rows stay intact
  and old databases migrate automatically.
- **Tests:** `tests/test_alerts.py` adds 15 tests with fake transports and no real network or sleep. Full suite:
  182 passed; `ruff check` clean.

### Added — v2 Phase 1: owner login and public sample demo mode

- **Owner login:** optional single-owner password auth with `RESMON_AUTH_PASSWORD` (minimum 8 characters) and
  `RESMON_SESSION_SECRET` (minimum 32 characters). Auth stays off when no password is set, so local single-user
  behavior is unchanged.
- **Sessions and CSRF:** PBKDF2-HMAC password verification, signed `HttpOnly` `SameSite=Lax` session cookie
  (Secure over HTTPS), 7-day expiry, session rotation on login, logout, CSRF header checks for writes, and a
  10-failures-per-minute login limit with `Retry-After`.
- **Access modes:** `open` (no auth), `owner` (signed in), `demo` (guest with sample mode on), and `locked` (guest
  with sample mode off). Locked mode redirects `/dashboard` and `/api/docs` to `/login`; data APIs return 401 in
  the standard error envelope; `/api/v1/health` stays public with only `status` and `app_version`.
- **Public sample demo:** `api.public_demo = "sample"` / `RESMON_PUBLIC_DEMO=sample` builds a temporary sample
  SQLite database with fixed fictional samples, events, core values, processes, volumes, and interfaces. Demo
  data stays current while the process runs, never opens the real DB for guests, and exposes no real host name,
  path, process name, or row. Guest writes are rejected.
- **UI:** new `/login` page and `/static/login.js`; dashboard **Demo mode — sample data, read-only** banner,
  Sign in / Sign out toolbar button, and disabled browser alerts in demo mode; landing live card switches to
  sample-data copy or owner sign-in copy. New auth endpoints: `GET /api/v1/auth/session`,
  `POST /api/v1/auth/login`, `POST /api/v1/auth/logout`.
- **Config:** `api.public_demo` (`"off"` default, `"sample"` allowed) and `RESMON_PUBLIC_DEMO` override. Auth
  secrets are environment-only and never logged or returned by the API.
- **Tests:** 13 new tests cover locked mode, login/logout, CSRF, rotation, HTTPS Secure cookie, rate limits,
  expired/tampered sessions, demo data isolation, demo refresh, and open-mode fallback. Full suite: 167 passed.

### Added (documentation)

- **v2 feature roadmap:** [`docs/ROADMAP_V2.md`](ROADMAP_V2.md) defines 10 planned phases with settings,
  security rules, and acceptance checklists. Phases 1 and 2 are now implemented; the other phases are still
  planned. Phases 1, 2, and 3 are now implemented; the other phases are still planned. The roadmap is also linked
  from `README.md` and the specification.

---

## [1.0.0] — 2026-11-04

**First working release.** All seven phases complete; every acceptance criterion has recorded evidence
(`docs/TESTING_PLAN.md` §6, `docs/evidence/measurements.md`). Threshold calibration on the demo machine
(D-014) is the one remaining owner step.

### Added — v1.0 features beyond Phase 6 (D-032)

- **Kernel activity metrics** (D-031): context switches/s, interrupts/s, soft interrupts/s, system calls/s and
  process count per sample; values a platform does not provide are `NULL`, not 0. Dashboard chart + CPU tile.
- **Per-core CPU heatmap**: one row per logical CPU over the window (`GET /api/v1/cores`), stored as one byte per
  core; shows core parking / SMT preference and single-thread hot spots.
- **`resmon calibrate`**: suggests thresholds from recorded normal use and replays that history through the real
  detector to show episodes raised by current vs. suggested limits; `--write` never overwrites a config.
- **Dashboard**: threshold reference lines on every chart; light / dark / auto theme toggle; opt-in browser
  notifications for newly opened anomalies (local Notification API, nothing leaves the machine); printable
  report layout ("⎙ Report" → print / save as PDF); host uptime in the header.
- `generate_load.py net` with `--via testnet` (UDP to RFC 5737 TEST-NET-1) because Windows does not count loopback.
- **Phase 7 tooling**: `scripts/measure.py` records every NFR as a measured number; `docs/DEMO.md` is a
  5-minute demo script a stranger can follow.

### Changed

- Schema version 3: kernel-activity columns added with `ALTER TABLE`; earlier rows keep `NULL`.
- Per-core CPU storage changed from JSON text to one byte per core after measurement showed JSON pushed the
  1 s, 7-day database to 159 MiB (budget 150); now 126 MiB.
- A restart after downtime longer than the gap threshold writes a gap row (AC-07, D-034).
- Network captions no longer claim loopback is included (it is not on Windows 11, D-033).

### Fixed

- L-04 in the specification claimed (as "verified") that Windows counts loopback traffic; measured false and
  corrected in six documents and the dashboard.
- Tests leaked SQLite connections (ResourceWarnings); an autouse fixture now closes them.

### Measured (excerpt — full table in `docs/evidence/measurements.md`)

- Collector CPU 0.18 % of one core at 5 s (budget 1 %); whole app while polled 0.62 % (budget 2 %).
- API `/samples` 1-hour window p95 84 ms (budget 150 ms); first sample 5.86 s at 5 s (budget 6 s).
- Disk-write accuracy +0.6 %, network-sent accuracy +0.3 % (budget ±10 %).
- Hard kill: integrity ok, no committed row lost, run repaired, gap row after restart.

---

## [0.2.0] — 2026-11-04 (development snapshot, not tagged)

Phases 1–6 implemented and tested (Phase 6 = the two items D-027/D-029 allow: OE-01 and OE-02).

### Added — OE-01 top processes (Phase 6)

- Opt-in (`--processes` / `api.expose_processes`) process monitor: top 5 by CPU and by RSS every 2 s on its own
  thread, `GET /api/v1/processes`, and a dashboard panel. Name, PID, CPU, RSS only; no command lines or users.
- **Event attribution:** when a CPU or memory episode opens, the top 5 processes are stored in
  `detail.attribution` and shown in the event detail and the events CSV ("which program caused it").
- Windows backend reads the whole process table with one `NtQuerySystemInformation` call. Measured on the
  development machine (375 processes): psutil's per-process path cost ~1.5 s CPU per scan (protected processes
  fall back to a full-table query each), the bulk call ~15 ms. Validated against psutil for 373 processes.

### Added — OE-02 export (Phase 6)

- `resmon db export` (`--from/--to/--last`, `--format csv|json`, `--layout long|wide`,
  `--dataset samples|events`, `-o`) and `GET /api/v1/export`, with "Download this window" links on the
  dashboard. Ranges are required and bounded (31 days); `null` is an empty field; rows are streamed.

### Added — licence

- `LICENSE` (MIT, Copyright (c) 2026 Alok Raj and Ansh Shukla).

### Fixed — tests

- Config tests leaked `RESMON_*` environment variables into later tests; they now use `monkeypatch`.

### Added

- **Anomaly detection wired into the collector** (Phase 3): per-(rule, metric) state machine for the static
  threshold and rolling z-score rules, with P-18 trigger / P-19 clear hysteresis, severity escalation, gap and
  shutdown handling, z-score seeding from history, and episodes persisted to `anomaly_events` with `detail` JSON.
  Verified: a 25 s all-core CPU overload produced exactly one critical static episode.
- **API per `API_SPECIFICATION.md`** (Phase 4): read-only connections, the single error envelope, real host facts on
  `/system`, live collector counters on `/health`, SQL-bucketed `/samples` (≤ 1200 points), filtered `/events`,
  `/events/{id}` with `detail`, and `/summary` (min/avg/max/p95) for all six metrics.
- **Dashboard** (Phase 5): real time-series charts with gap breaks and anomaly bands, KPI tiles, banner, events
  table with drill-down detail, window statistics, status bar, backoff on disconnect. Chart.js 4.4.7 is vendored
  under `static/vendor/` so the page works offline.
- CLI: `collect`, `serve`, `db init|stats|check|prune [--dry-run] [--vacuum]`, global `--db`; `run`/`serve` accept
  `--host/--port`.
- `scripts/generate_load.py` for demonstrating CPU, memory, and disk anomalies.
- Tests for the detector, storage, collector thread, API contract, CLI, processes, and export (137 tests;
  150 in 1.0.0).

### Changed

- **Schema version 2** (DATABASE_DESIGN.md §3 tables `anomaly_events` and `collector_runs`, plus the
  `samples.availability_text` JSON column used by the live endpoint). Opening a prototype (v1) database drops its
  `runs`/`episodes` tables, which never held usable data, and keeps `samples`.
- The server binds `api.host` (default `127.0.0.1`) instead of `0.0.0.0`.
- Root-level copies of the documentation were removed; `docs/` is the single copy.

### Fixed

- Dashboard charts drew a synthetic min→max line instead of the measured samples; the window selector sent a
  parameter the API ignored, so every window showed the same data.
- Runs were never closed and were recorded with placeholder metadata; `/health` always reported `degraded`.
- `runner.py` / `repository.py` referenced names that were never imported (`Path`, `sqlite3`, `log`, `Any`).
- The overhead meter measured an empty block; it now measures the collector thread's CPU time per cycle.
- `probe`/`db stats` printed every byte value in raw bytes instead of binary units.
- Per-request read connections failed intermittently under FastAPI's threadpool.
- Removed stray one-off scripts and backup modules (`gen_db*.py`, `fix_db.py`, `db_fixed.py`, …).

---

## [0.1.0] — 2026-10-25

**Documentation release. No application code exists in this version.**

### Added

- `PROJECT_SPECIFICATION.md` — problem statement, objectives, scope (in/out), target OS matrix, 21 functional and
  13 non-functional requirements, 9 optional enhancements, 32 numbered defaults (P-01…P-32), 3 guard constants
  (C-01…C-03), unit/timestamp/data conventions, retention rules, 12 acceptance criteria, 19 edge cases, 10 risks,
  6 open decisions (all since closed as D-025…D-030).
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
- `TESTING_PLAN.md` — test strategy, fixtures, 96 numbered cases across unit/integration/API/UI/E2E/performance/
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

### Revised during the documentation audit (2026-10-25)

A full read of all 14 documents, re-checking every cross-reference, unit, default, and platform claim against the
reference machine. No requirement, default, or schema was redesigned: the changes below are corrections, plus
three additive clarifications (one `/system` field, the C-01…C-03 constants, edge case E-19). Each removes a
contradiction or closes a gap that would otherwise have forced implementation guesses.

- **Runtime defect:** the collector pseudocode in `SYSTEM_ARCHITECTURE.md` closed episodes with
  `end_reason="collector_stop"`, a value the `anomaly_events` CHECK constraint rejects. Corrected to
  `shutdown_unknown`, matching `ANOMALY_DETECTION.md` and FR-21.
- **Missing repair SQL:** startup repair in `DATABASE_DESIGN.md` §5.4 covered runs but not episodes. Added, with a
  `MAX(started_at_ms, …)` guard so an episode whose samples were pruned cannot violate
  `ended_at_ms >= started_at_ms` and abort startup (new case T-DB-09).
- **Unspecified constants:** the z-score σ floor and the 10 GiB/s rate ceiling were used normatively but appeared
  in no parameter table, despite the rule that every value has an ID. Added as fixed guard constants
  C-01…C-03 in `PROJECT_SPECIFICATION.md` §6.1 (with the disk-space sampling stride), explicitly not configurable.
- **Wrong platform claim:** `RESOURCE_COLLECTION.md` asserted that `time.sleep` on Windows is quantised to
  ~15.6 ms. Python 3.11+ uses high-resolution waitable timers: a 1 ms sleep overshoots by 0.61 ms median and
  1.14 ms max here.
- **Priming trap:** RC-07 explained priming but not that an immediate first read returns a second fabricated
  `0.0` (also measured). The first tick must be one interval after priming; documented and added to Phase 1.
- **Status precedence:** `/health` could report `degraded` and `stalled` for one failure. Precedence is now
  specified (degraded → stalled → ok), `serve` mode skips the stall check, and the per-run counters and `run_id`
  are defined as `0`/`null` there instead of being undefined (new case T-API-13).
- **Lifecycle gaps:** E-09 promised that a second instance refuses to start but named no mechanism (now D-023); a
  dead collector thread had detection but no defined outcome (documented: no auto-restart); the "first sample
  before serving" guarantee had no timeout (now "wait up to 3 s").
- **Dashboard states:** `resmon serve` yields `collector.state = stopped`, which the state matrix did not cover;
  added and separated from the amber "stalled" alarm (new case T-UI-13).
- **Identifier collision:** the dashboard used O-03 for z-score warmup while the specification uses O-03 for the
  grading question. The warmup question is now D-022, and the claim that the UI shows "warming up (n/300)" is
  removed because no API field could source it.
- **Offline claim:** `/docs` loads Swagger UI from a CDN, contradicting an unqualified "no outbound traffic".
  Documented as a development-only exception in `API_SPECIFICATION.md` §1 and `DEPLOYMENT.md` §7.
- **Unit and field drift:** `detail.params.min_value_bps` was wrong for percent metrics (now `min_value`, in the
  metric's own unit); `Gap_count` → `gap_count`; percent rounding is stated once and applied consistently, with
  rates left unrounded so a 4 KiB/s trickle is not reported as `0`; `exit_reason` no longer advertises the
  unwritable `killed` value; the read-only connection notes `uri=True`.
- **Arithmetic and references:** companion-document count (twelve → thirteen), row-size breakdown in
  `DATABASE_DESIGN.md` §8, `P-01…P-30` → `P-01…P-32`, a wrong section cross-reference in `TESTING_PLAN.md`, and
  the case count (89 before the four added cases → 93).
- **Decisions added:** D-022 (no warmup indicator), D-023 (second-instance detection), D-024 (clock-regression
  clamp, with new edge case E-19), D-025 (macOS stays best-effort, closing O-05).

### Decision resolutions (2026-10-25)

O-01…O-06 were answered by the project owner and recorded as ADRs. The one behavioural change is the default
sampling interval; every number derived from it was updated in the same pass.

- **D-026 (O-02) — sampling default 1 s → 5 s, 1 s supported for demonstrations.** Propagated through P-01, P-04,
  P-11, P-18/P-19, P-22/P-24/P-25, NFR-01/03/04/05/06, AC-01/03/07, the storage model (≈2.4 MB/day, 17 MB per
  week, 40 MB bound; 1 s remains 12 MB/day, 85 MB, 150 MB bound), the API examples, the dashboard's refresh rule
  (`max(selection, sampling interval, window floor)`), the architecture budget, and the test expectations
  (T-COL-01/03, T-DB-04, T-ANOM-02, T-PERF-01, T-START-01, T-E2E-02).
- **D-027 (O-01) — per-process attribution optional, CPU and RSS only,** Phase 6, no elevation, inaccessible or
  terminated processes skipped; per-process disk/network stays a documented non-goal.
- **D-028 (O-03) — verification scope:** all four static rules plus a CPU-only z-score, proved with deterministic
  synthetic sequences (new case T-ANOM-12); a live natural anomaly is explicitly not required. Disk/network
  thresholds are documented as *throughput* thresholds, not saturation or fault detectors.
- **D-029 (O-04) — CSV export optional** (Phase 6), with bounded ranges, documented headers/units, consistent
  `null` handling, and a requirement not to block collection (new gated case T-EXP-01).
- **D-030 (O-06) — MIT License.** The `LICENSE` file is a Phase 0 deliverable because the copyright holder must be
  supplied by the owner; no name was invented, and no legal review is claimed.
- Consequences now stated explicitly rather than implied: the 5 s default sets a **15 s** detection timescale
  (a shorter burst cannot become an episode), the gap threshold becomes 15 s (so a 5 s restart is *not* a gap),
  and the z-score needs ~5 min before it can fire and ~25 min for a full baseline — which is why the calibration
  run idles for 30 minutes.

### Known limitations of this release

- No code, no tests executed: every measurement in the documents is labelled as a target or an estimate.
- Platform claims verified against psutil 7.2.2 on Windows 11 only; Linux and macOS behavior is documented from
  psutil's contract and must be confirmed in Phase 1.
- No open decision remains. D-014 (threshold values) stays `Pending` until the Phase 3 calibration is measured, and
  `LICENSE` cannot be finalised until the owner supplies a copyright holder.

---

## Version numbering note

`0.1.0` marks the documentation baseline. The application will start at `0.1.0` in Phase 1 as well (its version
string lives in `resmon/__init__.py`), and `1.0.0` is reserved for the submission state in Phase 7, when all
acceptance criteria have recorded evidence. Documentation revisions that do not change decisions bump only this
file's entry, not the application version.
