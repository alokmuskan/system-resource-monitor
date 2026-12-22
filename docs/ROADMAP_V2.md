# v2 Feature Roadmap

| Field | Value |
|---|---|
| Document status | Approved for implementation |
| Document version | 0.1.0 |
| Last updated | 2026-12-22 |
| Current application version | 1.0.0 |
| Target release | 2.0.0 |
| Depends on | `PROJECT_SPECIFICATION.md`, `TECH_STACK.md`, `API_SPECIFICATION.md`, `DATABASE_DESIGN.md`, `DASHBOARD_SPECIFICATION.md` |

**Planning document.** Phases 1 to 9 are implemented (2026-12-22). The remaining phases are planned. For
current behavior, `PROJECT_SPECIFICATION.md` and `CHANGELOG.md` are the source of truth. This document defines the v2 scope
changes, phase order, and acceptance conditions. When a phase is implemented, update the specification set and
`CHANGELOG.md` with the exact behavior that landed.

---

## 1. Fixed decisions for v2

| ID | Decision |
|---|---|
| V2-D01 | Local single-machine use stays the default. Features that need extra setup are off unless enabled. |
| V2-D02 | Login uses one shared owner password, not user accounts. Auth is off when `RESMON_AUTH_PASSWORD` is not set. |
| V2-D03 | The public demo uses fixed sample data, not live host data. It never exposes the real host, paths, interfaces, or process names. |
| V2-D04 | Secrets come from environment variables. They are never stored in API responses, logs, or committed files. |
| V2-D05 | No new heavy dependency is added. Use the Python standard library for SMTP, HTTP clients, cookies, and signing. Reports are standalone HTML and print to PDF from the browser. |
| V2-D06 | NFR-10 changes for v2: outward network access is off by default. It happens only for configured alert delivery, report delivery, or agent mode. |
| V2-D07 | Scheduled reports use an external scheduler (OS task scheduler or Render Cron Job). The app does not run an internal report timer. |
| V2-D08 | Multi-host uses one SQLite file per host on the server. Existing single-host samples and tables keep their schema. |
| V2-D09 | One phase ends with one working change set, tests, doc updates, and a commit message. Do not start the next phase until the current phase passes. |

These decisions override v1 scope limits in `PROJECT_SPECIFICATION.md` §3.2 **for v2 only** when the related phase
is complete. v1.0.0 keeps its original scope.

---

## 2. Phase order

| # | Phase | Priority | Effort | Status | Commit message after completion |
|---|---|---|---|---|---|
| 1 | Login and public sample demo mode | P0 | Medium | **Done** (2026-12-22) | `Add owner login and public sample demo mode` |
| 2 | Alert delivery outside the browser | P1 | Medium | **Done** (2026-12-22) | `Add webhook and email alert delivery` |
| 3 | Threshold editor in the dashboard | P1 | Medium | **Done** (2026-12-22) | `Add dashboard threshold editor with history replay` |
| 4 | Prometheus metrics endpoint | P1 | Low–medium | **Done** (2026-12-22) | `Add Prometheus metrics endpoint and Grafana example` |
| 5 | Per-volume storage and per-adapter network views | P2 | Medium | **Done** (2026-12-22) | `Add per-volume and per-adapter network views` |
| 6 | Capacity forecast and standalone HTML reports | P2 | Medium | **Done** (2026-12-22) | `Add capacity forecast and HTML reports` |
| 7 | `resmon watch` terminal view | P3 | Low | **Done** (2026-12-22) | `Add resmon watch terminal view` |
| 8 | `resmon init` setup wizard | P3 | Low | **Done** (2026-12-22) | `Add resmon init setup wizard` |
| 9 | Container-aware metrics from Linux cgroups | Stretch | Medium–high | **Done** (2026-12-22) | `Add container-aware metrics from Linux cgroups` |
| 10 | Multi-host agent mode and host selector | Stretch | High | Part A done (server side); Part B planned | `Add multi-host agents and host selector` |

Priority: P0 = security or release blocker; P1 = high user value; P2 = strong product depth; P3 = small usability
wins; Stretch = large or platform-specific work. Commit messages are drafts for the completed diff. After each
phase, the assistant writes the final commit message based on the files and tests that actually landed. `git commit`
runs only when the owner asks. Phases 1 to 5 are implemented; see `CHANGELOG.md` for the exact behavior and
`API_SPECIFICATION.md` for the session state names, alert endpoint shapes, threshold routes, and `/metrics` rules.

### 2.1 Common phase gate

Every phase is complete only when all of these are true:

- [ ] Focused tests for the new behavior pass. The full existing suite still passes.
- [ ] `ruff check .` is clean.
- [ ] Existing local behavior and existing DB data still work. Any migration is tested with an old schema.
- [ ] Auth, demo, and secret rules are tested when the phase adds an endpoint, UI control, or outbound call.
- [ ] New modules, endpoints, config keys, and limitations are documented in the specification set.
- [ ] `CHANGELOG.md` has an entry with the exact change and any measured effect.
- [ ] A commit message is supplied after verification.

If a phase cannot meet its gate, stop. Record the reason in `DECISIONS.md` and do not start the next phase.

---

## 3. Phase 1 — Login and public sample demo mode

**Goal.** Make the deployed app safe to share. The owner gets real data after login. Public visitors get a
read-only demo with sample data.

### 3.1 Behavior

Three access modes:

| Mode | When | What a visitor sees |
|---|---|---|
| Open local mode | `RESMON_AUTH_PASSWORD` is not set | v1 behavior: no login. Intended for local use on `127.0.0.1`. |
| Owner mode | `RESMON_AUTH_PASSWORD` is set, demo off | `/dashboard` and the API need login. Landing page and basic health stay public. |
| Public demo mode | Password is set and `api.public_demo = "sample"` | Logged-out visitors see sample data on `/dashboard` and the API. After login, the owner sees real data. |

- The login page is at `/login` and redirects back to `/dashboard` after a correct password.
- In public demo mode, the dashboard shows a clear banner: "Demo mode — sample data, read-only".
- Controls that change state (thresholds, alerts, host admin, exports of real data) are hidden or disabled in demo
  mode. Every state-changing endpoint still checks the owner session on the server.
- The demo data is built at startup in a temporary SQLite database with fixed, fictional samples, events, core
  heatmap, processes, volumes, and interfaces. It uses no real host name, user name, IP address, mount path, or
  process name. It is rebuilt after every restart, so the free Render instance always has a full demo dataset.
- The real database is never opened for an unauthenticated demo request. One helper selects the data source for
  each request: owner DB, demo DB, or open local DB.

### 3.2 Settings and routes

| Item | Planned value |
|---|---|
| `RESMON_AUTH_PASSWORD` | Environment secret. Minimum 8 characters. Unset means auth is off. |
| `RESMON_SESSION_SECRET` | Optional environment secret, at least 32 characters. If absent, a random secret is generated for the process and a warning is logged. |
| `api.public_demo` | `"off"` (default) or `"sample"`. Env override: `RESMON_PUBLIC_DEMO`. |
| `GET /login` | Login form. Redirects to `/dashboard` when already signed in. |
| `POST /api/v1/auth/login` | Checks the password and sets the session cookie. |
| `POST /api/v1/auth/logout` | Clears the session cookie. Requires owner session. |
| `GET /api/v1/auth/session` | Public. Returns `mode` (`open`, `owner`, `demo`, or `locked`), `authenticated`, `auth_enabled`, `demo_enabled`, and the CSRF token for an owner session. |
| `/api/v1/health` | Always returns HTTP 200 for Render health checks. Unauthenticated response exposes only `status` and `app_version`, or the demo health payload in demo mode. |

All existing API routes and `/api/docs` use the access mode. `/`, `/docs`, and static assets stay public. The `/login`
page uses the same site CSS as the rest of the app.

### 3.3 Security requirements

- Hash the password in memory with PBKDF2-HMAC. Compare with `hmac.compare_digest`. Never log the password.
- The session cookie is `HttpOnly`, `SameSite=Lax`, and `Secure` when the request is HTTPS. It expires after 7 days
  and is signed with the session secret.
- State-changing requests need the session cookie plus an `X-Resmon-CSRF` header or a CSRF token. Reject other
  cross-site form posts.
- Limit failed logins in memory: 10 failures per client per minute, then HTTP 429 with `Retry-After`. Return one
  generic failure message for wrong passwords.
- Successful login rotates the session value. Logout invalidates it.
- Existing loopback warning in the CLI remains when auth is off and the server binds to a non-loopback address.

### 3.4 Acceptance checklist

- [x] With no auth env vars, v1 behavior and tests are unchanged.
- [x] With auth on and demo off, `/dashboard` redirects to `/login`; every API route returns 401 in the error envelope.
- [x] With auth on and demo on, guests can open `/dashboard`, see the demo banner, and get only sample data from every
      endpoint. A test checks that the real host name and a known real process name never appear in guest responses.
- [x] Owner login shows real data on `/dashboard`; logout returns to demo mode.
- [x] `/api/v1/health` returns 200 without login.
- [x] Wrong password, too many attempts, missing CSRF header, tampered cookie, and expired cookie are rejected.
- [x] Demo generation works without a real database and does not create files under `data/`.
- [x] `/`, `/docs`, and static assets load without login in both modes.

### 3.5 Risks and notes

- The largest risk is a missed route that leaks real data. Route every DB and state access through the data-source
  helper, and add a guest sweep test over all routes.
- Render terminates HTTPS before the app. Set the secure-cookie flag from the forwarded scheme only when the proxy
  header comes from the trusted deployment. Document the Render setup in `DEPLOYMENT.md`.
- If `RESMON_SESSION_SECRET` is absent, sessions end on restart. Document this, and set the secret on Render.
- On Render, set `RESMON_AUTH_PASSWORD`, `RESMON_SESSION_SECRET`, and `api.public_demo = "sample"` (or
  `RESMON_PUBLIC_DEMO=sample`). Landing copy must change from "live server readings" to "sample demo" when demo
  mode is on. Do this in the phase that lands demo mode.

**Commit message after completion:** `Add owner login and public sample demo mode`

---

## 4. Phase 2 — Alert delivery outside the browser

**Goal.** Send an alert when an anomaly episode opens, even when nobody has the dashboard open.

### 4.1 Channels and settings

| Channel | Transport | Settings |
|---|---|---|
| Webhook | HTTP `POST` with JSON body, 5 s timeout | `[alerts.webhook] enabled`, `kind` (`generic`, `slack`, `discord`). URL from `RESMON_ALERT_WEBHOOK_URL` only. |
| Email | SMTP via `smtplib`, TLS when configured | `[alerts.email] enabled`, `host`, `port` (default 587), `username`, `from`, `to` list, `use_tls = true`. Password from `RESMON_SMTP_PASSWORD` only. |

Common settings under `[alerts]`: `enabled = false`, `cooldown_minutes = 15`, `min_severity = "warning"`
(`warning` or `critical`), `notify_on_close = false`. All defaults keep outbound traffic off.

Webhook payload for `generic`: `event_id`, `trigger` (`open`, `escalated`, `closed`, `test`), `rule`, `metric`,
`severity`, `started_at_ms`, `ended_at_ms`, `peak_value`, `threshold_value`, `sample_count`, `message`, and
`app_version`. `slack` sends `{"text": "..."}` and `discord` sends `{"content": "..."}`.

### 4.2 Behavior

- An open episode or a severity escalation to `critical` creates delivery rows for each enabled channel when it meets
  `min_severity`. A close notification is optional and off by default.
- Cooldown is per rule, metric, and channel. A repeated alert inside the cooldown is recorded as `suppressed` and not
  sent. A severity escalation is sent once.
- A background dispatcher thread takes due rows from SQLite. It never runs inside the collector or detector thread.
- Failures retry up to 3 times with backoff. After the last failure, the row stays `failed`. Pending rows resume
  after a restart. A unique key prevents duplicate delivery of the same event and trigger.
- A mute stops delivery until its end time. Muted rows are recorded as `suppressed` with reason `muted`.
- The dispatcher runs in `run` and `collect` modes. `serve` mode has no detector, so it can show history and send a
  test message, but it creates no new event alerts.

### 4.3 Data and API

Add two tables with a schema migration that keeps all old rows:

- `alert_deliveries`: `id`, nullable `event_id`, `trigger`, `channel`, `status` (`pending`, `sent`, `failed`,
  `suppressed`), `attempts`, `last_error`, nullable `reason` (`muted` or `cooldown`), `created_at_ms`,
  `sent_at_ms`, `next_retry_at_ms`, and a unique key for `(event_id, trigger, channel)` when `event_id` is not
  null.
- `alert_state`: one row for `muted_until_ms` and `updated_at_ms`. The `reason` column was added during
  implementation so suppressed rows show why delivery did not happen (V2-D05, D-036).

| Endpoint | Purpose |
|---|---|
| `GET /api/v1/alerts` | Non-secret alert settings, configured channels, mute state, and delivery counts. Owner only in auth mode. |
| `GET /api/v1/alerts/deliveries?event_id=&limit=` | Delivery history, newest first. Limit is capped at 200. |
| `POST /api/v1/alerts/test` | Send a test message to one configured channel. Owner only. Rate-limited. |
| `POST /api/v1/alerts/mute` | Body `{minutes}` or `{until_ms}`. Sets the mute end time. Owner only. |
| `DELETE /api/v1/alerts/mute` | Clears the mute. Owner only. |

The UI adds an **Alerts** panel: channel status, delivery history, mute for 1 hour button, clear mute, and test
button. It shows empty and failure states in plain words. Secrets and full webhook URLs never appear in the UI,
API, logs, or errors.

### 4.4 Acceptance checklist

- [x] With alerts disabled, no transport is created and no outbound call happens.
- [x] A simulated episode open sends exactly one message per enabled channel. Repeated samples in the same episode do
      not resend. A severity escalation sends one message.
- [x] Cooldown, mute, `min_severity`, and `notify_on_close` change delivery as specified and leave visible history.
- [x] A failed send retries in the background and never delays sampling or event detection. Tests use a fake transport
      and no real network or sleep.
- [x] A restart resumes pending deliveries without duplicates.
- [x] All management endpoints require the owner session in auth mode and pass CSRF checks.
- [x] Webhook URL and SMTP password are absent from API payloads, logs, and error text.
- [x] Test, mute, history, and disabled-channel states work in the UI.

**Implementation note (2026-12-22).** Schema v4 adds `alert_deliveries` and `alert_state`; old rows stay
unchanged. Retry uses 4 total attempts (initial + 3 retries) with 10, 60, and 300 s backoff, shown in
`GET /alerts.retry`. `POST /alerts/test` allows 5 sends per client per 60 s and returns `429 rate_limited` with
`Retry-After`. Event alerts are planned inside the collector write path; a separate daemon dispatcher thread sends
them in `run` and `collect` modes. `serve` mode has no dispatcher. See `API_SPECIFICATION.md` §4.10,
`DATABASE_DESIGN.md` §3, and D-036.

### 4.5 Risks and notes

- Outbound HTTP must use timeouts and must not run on the sampling thread.
- A webhook URL can contain a secret token. Treat the whole URL as a secret.
- Document Slack and Discord incoming-webhook setup and SMTP examples in `DEPLOYMENT.md`.

**Commit message after completion:** `Add webhook and email alert delivery`

---

## 5. Phase 3 — Threshold editor in the dashboard

**Goal.** Let the owner change limit settings in the UI, preview the effect on recorded history, and apply the change
without editing files.

### 5.1 Editable values

Editable values are the static thresholds and hysteresis settings: CPU percent (P-12), memory percent (P-13), disk
read/write (P-14/P-15), network sent/received (P-16/P-17), trigger samples (P-18), clear samples (P-19), clear margin
percent (P-20), and clear margin ratio (P-21). Z-score settings stay in `config.toml` for this phase.

Validation reuses the config rules and adds these bounds:

- Percent thresholds: greater than 0 and at most 100.
- Rate thresholds: greater than 0 and at most C-01 (10 GiB/s).
- Trigger and clear samples: 1 to 100.
- Clear margin percent: 0 to 50 and less than every percent threshold.
- Clear margin ratio: 0 to 0.99.

### 5.2 Persistence, precedence, and runtime

- Add an `app_settings` table: `key` text primary key, `value` text JSON, `updated_at_ms` integer. The thresholds
  override uses key `thresholds`; this table is also available for later settings.
- Effective precedence: saved UI override > environment > `config.toml` > built-in default. The API reports where
  each effective value came from.
- Saving validates all values first, writes one row in one transaction, then updates the live detector rules
  atomically. Any error keeps the old rules and old stored settings.
- When the static settings change, close open static-threshold episodes with `end_reason = "manual"` and reset
  trigger/clear counters. Z-score state is untouched. The UI warns about this before saving.
- Reset deletes the `thresholds` override row and restores the configured values.
- The SQLite database on free Render is temporary. UI overrides reset after a restart unless the disk is persistent
  or the values are copied to `config.toml`/environment. Document this.

### 5.3 API and UI

| Endpoint | Behavior |
|---|---|
| `GET /api/v1/thresholds` | Effective values, configured base values, source for each value, and validation bounds. |
| `PUT /api/v1/thresholds` | Validates and saves an override, applies it to the live detector, and returns the effective settings. Owner only. |
| `DELETE /api/v1/thresholds` | Removes the override and restores configured values. Owner only. |
| `POST /api/v1/thresholds/preview` | Read-only replay of recorded samples for proposed values. Returns current vs. proposed episode counts per metric and the window used. Window is `1h`, `6h`, `24h`, or `7d`; default `24h`. Owner only. |

Reuse the replay logic behind `resmon calibrate`; extract shared pure functions instead of duplicating the detector
call. Preview is bounded to 7 days and uses read-only SQLite connections.

The dashboard adds a **Thresholds** panel or dialog with the editable fields, units, inline errors, a "Preview last
24h" button, Save, and Reset. After a save, `/api/v1/health` and charts show the effective thresholds.

### 5.4 Acceptance checklist

- [x] Valid values save and apply without a restart. New episodes use the new thresholds.
- [x] Invalid values return 422 in the error envelope. No partial write happens.
- [x] Open static episodes close with `manual` on save. Z-score state continues without reset.
- [x] Reset restores config values and removes the DB row.
- [x] Preview matches `resmon calibrate` replay on the same data and does not modify data or detector state.
- [x] Effective threshold values appear in `/api/v1/health` and the dashboard threshold lines.
- [x] Auth and CSRF checks cover every write and preview route.
- [x] Migration keeps old data; the table is created with `resmon db init`.

**Implementation note (2026-12-22).** Schema v5 adds `app_settings`; the override row uses key `thresholds`
with one JSON object of all ten values. Effective precedence is saved UI override > environment > `config.toml`
> default; `GET /api/v1/thresholds` reports per-value sources (`ui`, `environment`, `config`, `default`) and
C-04 bounds. `PUT` accepts `{"values": {...}}`, validates the complete set, writes the override and manual
static closes in one transaction (`end_reason = "manual"` at the newest sample time or request time), then
updates a shared `ThresholdManager`; the collector applies new rules before its next detection step. Static
counters reset while z-score windows/episodes stay untouched. `DELETE` removes the row and restores configured
values; both return `closed_events`. `POST /api/v1/thresholds/preview` accepts `{"values": ..., "window":
"1h"|"6h"|"24h"|"7d"}` (default `24h`) and uses the shared pure replay in `resmon/replay.py` (also used by
`resmon calibrate`). All threshold routes are owner-only in auth mode (incl. GET/preview); demo health uses
fixed built-in sample thresholds. `GET /api/v1/health` reports effective thresholds plus trigger/clear values.
`config.validate` enforces the same bounds at startup. See `API_SPECIFICATION.md` §4.11, `DATABASE_DESIGN.md`
§3.2, `DASHBOARD_SPECIFICATION.md` §15, and D-037.

**Commit message after completion:** `Add dashboard threshold editor with history replay`

---

## 6. Phase 4 — Prometheus metrics endpoint

**Goal.** Let existing monitoring tools read resmon metrics without custom code.

### 6.1 Endpoint and access

- `GET /metrics` returns Prometheus text exposition format (`text/plain; version=0.0.4; charset=utf-8`).
- Config: `[metrics] enabled = false`. Env: `RESMON_METRICS_TOKEN`.
- Disabled endpoint returns 404.
- Access is allowed when the bearer token matches `RESMON_METRICS_TOKEN` (constant-time compare), or when auth is
  off locally and no token is set, or with an owner session when auth is on. In public demo mode, guests never get
  `/metrics`; they receive 401 (or demo-only metrics are not served). Prometheus scrapers should use the bearer
  token.
- Each scrape opens a read-only connection and reads the latest sample and counters. It does no heavy query.

### 6.2 Metrics

Emit current values for:

- `resmon_info{version="x"} 1`
- `resmon_cpu_percent`; memory used, total, available, swap used; disk read/write bytes per second; disk-space
  used/total; network sent/received bytes per second.
- Kernel metrics: context switches per second, interrupts per second, system calls per second, process count.
- `resmon_sample_age_seconds`, `resmon_collector_running`, `resmon_storage_writable`,
  `resmon_anomaly_events_open`, `resmon_samples_stored`.
- `resmon_metric_available{metric="cpu|memory|disk_io|network|..."} 1` or `0`.

Rules:

- Do not emit a value of `0` for an unavailable metric. Omit the value and mark availability `0`.
- Labels are bounded: only `version`, `state`, and metric-group names. Never add host name, paths, interface names,
  or process names.
- Help and type lines are included for every metric. Escaping follows the Prometheus text format.
- Output is deterministic for a fixed DB and clock.

### 6.3 Docs and examples

Add `docs/PROMETHEUS.md` with a scrape configuration, bearer-token example, and Grafana import steps. Add a small
Grafana dashboard JSON in `docs/examples/grafana-resmon.json` using the same metric names. Link the doc from
`README.md` and the documentation table at phase completion.

No new dashboard panel is required in this phase; docs show how to confirm the endpoint.

### 6.4 Acceptance checklist

- [x] `/metrics` is 404 when disabled; valid output and content type when enabled.
- [x] Bearer token works; missing or wrong token is rejected; auth and demo rules are covered by tests.
- [x] Text output parses cleanly and numeric values match the latest API sample for the same database.
- [x] Missing metrics are omitted and availability is 0, never a fake zero.
- [x] No secrets, host names, paths, interface names, or process names appear in labels or output.
- [x] Example Prometheus config and Grafana JSON are valid and use only emitted metric names.
- [x] No new Python dependency is added.

**Implementation note (2026-12-22).** `resmon/api/metrics.py` serves `GET /metrics` at the root path (outside
`/api/v1`, hidden from OpenAPI). `[metrics] enabled = false` by default; the token is read from
`RESMON_METRICS_TOKEN` when the app is created. A presented bearer token must match (`hmac.compare_digest`) and
never falls back to session rules; without one, auth-off mode is open only when no token is set and auth-on mode
needs an owner session. Demo and locked guests get `401` with `WWW-Authenticate: Bearer`. The bearer token always
returns real host data, never demo data. 22 gauges (one `HELP`/`TYPE` pair each) come from one read-only
connection and three small queries. A group whose newest-sample availability is not `ok` has all of its values
omitted and `resmon_metric_available{metric=…} 0`; a missing database yields `resmon_storage_writable 0` with the
counts omitted. `resmon_collector_running` reuses the `/health` running/stalled rule (`collector_state`). No
`/metrics` dashboard panel was added. See `PROMETHEUS.md`, `API_SPECIFICATION.md` §4.12, and D-038.

**Commit message after completion:** `Add Prometheus metrics endpoint and Grafana example`

---

## 7. Phase 5 — Per-volume storage and per-adapter network views

**Goal.** Show each disk or volume and each network adapter separately. This closes the v1 gap where only one
aggregate disk-space value and one network total exist.

### 7.1 Scope

This phase provides **current live breakdowns**, not long historical series. Per-interface history is out of scope
for this phase because it can grow the database past the v1 size budget; add it later only with a measured storage
plan. The total metrics stay unchanged and remain the chart source.

Collect:

- **Volumes:** `psutil.disk_partitions(all=False)` and `psutil.disk_usage(mountpoint)` for accessible local fixed
  volumes. Skip optical drives, empty card readers, and mounts that fail. Include `device` (mount point), `fstype`,
  `total_bytes`, `used_bytes`, `available_bytes`, and `used_percent`.
- **Interfaces:** per-interface network byte counters from `psutil.net_io_counters(pernic=True)`, converted to
  bytes/s with the same monotonic delta, gap, and counter-reset guards as total network rates. Include interface
  names, sent and received bytes/s, and `null` when unavailable.

Sample volumes at the existing disk-space stride (every 30th tick, C-03) and cache them. Interface counters are
cheap and can be read each tick, but they are kept only in the live snapshot. Use a separate helper or cached sample
so a slow or network mount cannot block the sampling loop. In `serve` mode, provide a cached live snapshot on
request (30 s cache) or return unavailable with a clear reason.

### 7.2 API and UI

| Endpoint | Response |
|---|---|
| `GET /api/v1/volumes` | `sampled_at_ms`, `stride_s`, and `volumes[]` with the fields above. |
| `GET /api/v1/interfaces` | `sampled_at_ms`, `interval_ms`, and `interfaces[]` with `name`, `sent_bps`, `recv_bps`, and availability. |

- Use existing auth and demo rules. Demo responses contain fictional volumes and adapters; real mount paths and
  adapter names never reach a guest.
- Existing `/api/v1/system` fields stay for compatibility. The dashboard uses the new endpoints.
- The dashboard adds two compact lower-panel tables: **Storage by volume** (used/total/percent with a small usage
  bar) and **Network by adapter** (sent/received rates). Both use binary units. Missing values show `unavailable`,
  never `0`. Tables have headers, captions, and no horizontal overflow on mobile.
- Document that interface totals can double-count VPN/virtual adapters, and that Windows does not count loopback
  traffic (L-04).

### 7.3 Acceptance checklist

- [x] Fake psutil sources return multiple volumes and interfaces. First interface sample has `null` rates; later
      samples are numeric. Gap and counter-reset cases match total-network rules.
- [x] A failing mount or a protected adapter is skipped without failing other metrics or crashing.
- [x] Demo mode returns only sample volumes and adapter names.
- [x] Volumes sample at the C-03 stride; interface snapshot refresh stays within the existing polling behavior.
- [x] Dashboard tables render normal, empty, unavailable, and demo states in light and dark themes.
- [x] Collector overhead remains within NFR-01 at the default interval; measure and record it.
- [x] No sample-table schema change and no database size increase from interface history.

**Implementation note (2026-12-22).** `resmon/collector/breakdowns.py` adds `BreakdownMonitor`, which runs two daemon
threads separate from the collector: `resmon-interfaces` (every interval) and `resmon-volumes` (every C-03 stride).
A hung mount stalls only the volume thread (tested). Adapter rates reuse `rates._rate`, with per-adapter baselines
and the total-network gap rule. `psutil.net_io_counters(pernic=True)` raises as a whole, not per adapter, so a
protected adapter makes the whole list `access_denied`/`error` without touching other metrics. `GET /api/v1/volumes`
and `GET /api/v1/interfaces` always return `200` with a `state` field. In `serve` mode the state is
`not_collecting`: this is the roadmap's "return unavailable with a clear reason" option, chosen because `serve` may
show a database from another machine. Measured extra CPU: 0.04–0.09 % of one core at 5 s and about 0.5 % at 1 s.
See `API_SPECIFICATION.md` §4.13, `RESOURCE_COLLECTION.md` §2.7, `DASHBOARD_SPECIFICATION.md` §16, and D-039.

**Commit message after completion:** `Add per-volume and per-adapter network views`

---

## 8. Phase 6 — Capacity forecast and standalone HTML reports

**Goal.** Tell the owner when a disk may fill up, and produce a report that can be shared or printed.

### 8.1 Forecast

Use the stored disk-space series for the monitored path (P-31). Fit a simple least-squares line of used bytes over
time for the selected window: `1h`, `6h`, `24h`, or `7d` (default `7d`, limited by available data). Ignore `null`
values and gap rows. Report:

- Current used bytes, total bytes, and used percent.
- Sample count, time span, and trend in bytes per day.
- State: `insufficient_data`, `not_rising`, or `rising`.
- Estimated time to 90 % and to 100 % when the state is `rising`. If the estimate is more than 10 years away, return
  `null` with a plain message instead of a fake date.
- Minimum data: `min_samples = 12` and `min_span_hours = 1` (defaults in `[forecast]`). Below either limit, state is
  `insufficient_data`.
- Message text explains the method in one sentence: simple linear trend from recorded samples, not a prediction of
  future workload.

Add `GET /api/v1/forecast?window=7d`. The dashboard adds a **Capacity forecast** panel with used percent, trend, and
ETA states. It must never show a forecast from too few samples or from a falling trend.

### 8.2 Standalone HTML report

CLI:

```text
resmon report --last 24h --format html [--out PATH] [--deliver webhook|email]
```

Also accept `--from`/`--to` using the same bounded range rules as export. Without `--out`, write HTML to stdout.
`--deliver` sends the report through the configured Phase 2 channels. A delivery failure gives a non-zero exit code
after the file is written. The report command reads the database read-only and works in `serve`/`collect`/`run`
installations.

API: `GET /api/v1/report?window=24h` (also bounded `from`/`to`) returns `text/html; charset=utf-8` with a download
filename. Apply the same data-source and auth rules as the dashboard. Guests in demo mode get only the fictional
sample report.

Report content:

- Title, generated timestamp, window, host facts (owner report only; sample facts in demo).
- Summary statistics and thresholds; anomaly episodes in the window.
- Inline SVG charts for CPU, memory, disk, and network, downsampled to at most 240 points per chart.
- Capacity forecast and unavailable-metric notes.
- Print CSS for A4. No external CSS, fonts, scripts, images, or network requests. No JavaScript is required to view
  it. Use plain ASCII text or HTML entities.

Scheduling: document an OS scheduler or Render Cron Job command that runs `resmon report --last 24h --format html
--deliver email` (or webhook). Do not add an in-process timer. Free Render instances sleep, so external scheduling
is the reliable path.

### 8.3 Acceptance checklist

- [x] Synthetic data with a known rising slope gives the expected ETA within rounding. Flat, falling, sparse, and
      gapped data give the correct state and no false ETA.
- [x] Forecast honors `min_samples` and `min_span_hours`, and uses no real sleep in tests.
- [x] API and CLI produce the same report HTML for the same range and clock.
- [x] Report is a standalone document: no external URLs, scripts, fonts, or images. It includes summary, events,
      charts, forecast, and limitations.
- [x] CLI writes to stdout/file; API sends the correct content type and filename; demo mode returns sample data only.
- [x] Report delivery uses Phase 2 fakes and reports failure with a non-zero exit code.
- [x] Auth, CSRF, and range-limit checks cover new routes.

**Implementation note (2026-12-22).** `resmon/forecast.py` fits the line with one SQL aggregate (sums of x, y, x²,
xy with x in days and y in bytes relative to the newest reading, so a 7-day window at 1 s keeps full precision).
Rows whose total size differs from the newest reading are left out, so a resized or swapped volume does not bend the
trend. `resmon/report.py` is the single renderer behind `GET /api/v1/report` and `resmon report`; the output is
ASCII with character references, and times are UTC because a report is read elsewhere. Email attaches the file; a
generic webhook gets the HTML in its JSON; Slack/Discord get a text summary because their incoming webhooks take no
file. Report deliveries are not stored, because the command opens the database read-only. Scheduling deviates from
§8.2 in one point: a Render Cron Job runs in its own container without the web service's disk, so it cannot read
that SQLite file. `DEPLOYMENT.md` §6 documents Task Scheduler and cron, and the hosted demo offers the download.
The demo disk now grows about 2 GiB per day instead of reaching its cap after about 1.6 hours. See
`API_SPECIFICATION.md` §4.14–4.15, `PROJECT_SPECIFICATION.md` §6.7, `DASHBOARD_SPECIFICATION.md` §17, and D-040.

**Commit message after completion:** `Add capacity forecast and HTML reports`

---

## 9. Phase 7 — `resmon watch` terminal view

**Goal.** Show live readings in a terminal. Useful over SSH or on a server without opening a browser.

### 9.1 Behavior and command

```text
resmon watch [--refresh-ms 2000] [--count N] [--once] [--no-color]
```

- Uses the global `--db` / config database path and opens SQLite read-only. It does not need the HTTP server and
  makes no network request. For remote use, SSH into the server and run it there.
- Each refresh prints: local time, sample age, CPU %, RAM %, disk read/write, network sent/received, and open anomaly
  counts. Use binary units and `n/a` for missing values. If the newest sample is older than 3 × the sampling
  interval, show `STALE` with its age.
- `--once` prints one frame and exits. `--count N` prints N frames and exits. Default runs until Ctrl+C.
- Clear the screen and use ANSI color only when stdout is a TTY, color is not disabled, and the platform supports
  VT sequences. Non-TTY output and tests contain no ANSI escape codes. Output stays ASCII except for plain labels.
- `--refresh-ms` has a floor of 500 ms. Handle missing DB, empty DB, and locked DB with a clear message and exit code
  2 (transient read errors retry once before exit).
- No new dependency.

### 9.2 Acceptance checklist

- [x] Seeded temp DB displays correct units, open anomaly counts, and stale warning.
- [x] Missing, empty, locked, and corrupt DB cases produce clear errors, not tracebacks.
- [x] `--once` and `--count` exit at the right time; Ctrl+C stops cleanly.
- [x] Captured non-TTY output has no ANSI escapes; `--no-color` removes color on a TTY.
- [x] Tests inject the clock and sleeper; no real sleep is used.
- [x] README and `DEPLOYMENT.md` show the command and its local-DB scope.

**Implementation note (2026-12-22).** `resmon/watch.py` has a pure `render_frame` and a `run` loop with an injected
clock, sleeper, and database opener; `cli.main` gained a `sleep` injection. Colour marks values at or above the
effective static limits (a saved dashboard override included) and open critical episodes; padding is applied
before colour, so columns line up either way (tested). `--no-color` keeps the screen clear on a terminal, because
clearing is not colour; `NO_COLOR` is honoured too. On Windows, VT processing is switched on through the console
API, and without a console the output has no escape codes. Ctrl+C exits with `0`. The frame also shows disk space,
which §9.1 did not list. Database errors are retried once after 0.5 s; a missing file is not retried. See
`PROJECT_SPECIFICATION.md` §6.8 and D-041.

**Commit message after completion:** `Add resmon watch terminal view`

---

## 10. Phase 8 — `resmon init` setup wizard

**Goal.** Let a new user create a valid config file with guided prompts, without copying and editing comments by
hand.

### 10.1 Behavior and command

```text
resmon init [--config PATH] [--force] [--non-interactive]
```

- Default output is `config.toml`. If it exists, stop with a clear message unless `--force` is given. With
  `--force`, save a timestamped backup such as `config.toml.bak-<timestamp>` before replacing it.
- Prompts and defaults come from the actual config defaults (never hard-coded copies):
  - Bind host and port (default `127.0.0.1`, `8000`). Warn if the user chooses a non-loopback host.
  - Sampling interval ms (default 5000; allowed 500–10000).
  - Sample retention days (default 7).
  - CPU, memory, disk, and network static thresholds (offer defaults; keep validation from the config).
  - Database path (default `data/resmon.db`).
- Ask for no passwords or secret tokens. Print next steps for enabling auth and alerts with environment variables.
- Run one probe reading with the selected settings and show a short summary to confirm collection works. If the probe
  fails for a platform metric, show the availability reason but still allow writing the config.
- Validate the complete config through the real loader before writing. Write to a temp file and atomically replace
  the target. `--non-interactive` uses all defaults without prompts. Invalid input re-asks in interactive mode.
- On success, print the next command: `python -m resmon run`. Mention `resmon calibrate` for later threshold tuning.

### 10.2 Acceptance checklist

- [x] Generated config loads through `load_config` with the selected values and no warnings.
- [x] Existing file is refused; `--force` writes a backup and replaces safely.
- [x] Invalid port, interval, retention, and threshold inputs re-ask or fail with code 2; no partial file remains.
- [x] `--non-interactive` works without stdin and matches defaults.
- [x] Probe failure is shown clearly and still allows config creation.
- [x] Tests inject input/output streams and a fake probe/clock; no real sleep and no dependence on host load.
- [x] README quickstart offers `resmon init` as the optional guided path.

**Implementation note (2026-12-22).** `resmon/init_wizard.py` asks each question from a table of config keys, reads
the default from `Config()`, and validates each answer by setting it on a candidate config and running the real
`validate`, so the wizard holds no copy of a limit. Rates are asked in MiB/s and stored in bytes/s. `init` is handled
in `cli.main` before any config is loaded, because the target may be missing or may be the file being replaced; it
honours both `resmon init --config PATH` and the global `--config`. The written file lists only the chosen keys
(float settings keep a decimal point) and is checked from a temporary file before `os.replace`. Exit `2` covers an
existing target without `--force`, input that ends early, and a write or validation failure. The probe also runs with
`--non-interactive`, so that mode takes one sampling interval. See `PROJECT_SPECIFICATION.md` §6.9 and D-042.

**Commit message after completion:** `Add resmon init setup wizard`

---

## 11. Phase 9 — Container-aware metrics from Linux cgroups (stretch)

**Goal.** Inside Linux containers, show CPU and memory against the container limit instead of the shared host or VM
view. This addresses the L-12 / OE-08 limitation.

### 11.1 Behavior

- Config: `collector.container_mode = "auto"` (default) or `"off"`. Env override `RESMON_CONTAINER_MODE`.
- On Linux, detect cgroup v2 under `/sys/fs/cgroup` first; support cgroup v1 as best effort. On Windows, macOS, or a
  Linux host without a cgroup limit, behave and report as v1.
- CPU: read usage delta from cgroup CPU accounting and `cpu.max` quota/period. Report CPU % relative to the quota,
  so 100 % means the full container CPU allowance. If quota is `max` or missing, use the host CPU counter and mark
  the source as `host`.
- Memory: use cgroup current/max for used/total/available when a numeric limit exists; otherwise use host memory and
  mark source `host`. Read swap from cgroup v2 swap files when available; otherwise keep existing swap behavior.
- Disk I/O, disk space, and network remain the counters visible inside the container. Cgroup-level disk/network
  limits are out of scope for this phase.
- Read errors, missing files, and permission errors fall back to v1 values and log one warning. Never invent `0` for
  an unavailable metric.

### 11.2 Visibility, data, and docs

- `/api/v1/system` adds a `container` object: `detected`, `cgroup_version`, `cpu_source`, `memory_source`,
  `cpu_quota_cores`, and `memory_limit_bytes`. `/api/v1/health` carries the availability summary.
- The dashboard masthead/status area shows a small line such as "Container limit: 0.1 CPU · 512 MiB" when active.
  Landing/docs explain that container values use the container limit.
- No sample-table schema change: the same metric columns store the container-aware values. If a database mixes rows
  from host mode and container mode, comparisons may be misleading. Document this and recommend a fresh DB when
  changing mode on old data.
- Update `RESOURCE_COLLECTION.md`, platform limitations, `DEPLOYMENT.md`, and the Render guide. On Render, test the
  live endpoint after deploy and record the source values.

### 11.3 Acceptance checklist

- [x] Fake cgroup v2 files give the expected CPU quota math and memory used/limit values.
- [x] Unlimited or missing limits fall back to host values with the correct source in `/api/v1/system`.
- [x] Unreadable/invalid cgroup files do not crash sampling; fallback works.
- [x] Non-Linux and cgroup-unavailable environments keep v1 behavior.
- [x] Demo mode uses fictional container facts only.
- [x] Collector overhead stays within NFR-01; record any change.
- [x] Docs and Render notes explain semantics and the mixed-mode limitation.

**Implementation note (2026-12-22).** `resmon/collector/container.py` has a `CgroupReader` (injectable root, so tests
use fake v2/v1 trees), `detect()`, a thread-safe `ContainerState`, and `ContainerSource`, which wraps `PsutilSource`
and replaces only `cpu_percent`, `memory` and `swap_used`. `cli._start_collector`, `resmon probe` and the `resmon
init` probe build it; an injected test source is never wrapped. Decisions beyond §11.1: memory "used" is usage
minus `inactive_file` (the working set), CPU % is clamped to 100, and a quota or limit at or above the host's CPUs or
RAM is treated as no limit. Checked on a real WSL2 cgroup v2 kernel under `systemd-run` scopes (0.5 and 2.0 CPU,
512 MiB). Not checked: Docker/Kubernetes namespaces, real cgroup v1, and the Render instance; §11.2's "test the live
endpoint after deploy" is left for the next deploy. See `RESOURCE_COLLECTION.md` §2.8, `PROJECT_SPECIFICATION.md`
§6.10, `DASHBOARD_SPECIFICATION.md` §18, and D-043.

**Commit message after completion:** `Add container-aware metrics from Linux cgroups`

---

## 12. Phase 10 — Multi-host agent mode and host selector (stretch)

**Goal.** Monitor several machines from one central resmon server. This is the largest phase and stays last.

### 12.1 Architecture

- The server stays the existing app with login. Each host has its own SQLite database under the server's hosts
  directory (`server.hosts_dir`, default `data/hosts`). The existing local database is the host `local`.
- A host registry (SQLite table or file) holds `id`, display name, token hash, created time, last seen time, and DB
  filename. Each host DB uses the normal schema and retention rules, so existing repository queries work per host.
- Agent command:

```text
resmon agent --server URL --host-id ID --token TOKEN [--interval-ms MS] [--processes]
```

- The agent runs the normal collector and anomaly detector against its local SQLite database, then a sync worker
  sends rows to the server in bounded batches. Local storage is the queue: samples and events wait while the server
  is down until local retention removes them. The sync state tracks the last acknowledged sample time and event
  changes.
- The server ingestion endpoint writes into the selected host DB in one transaction. Samples are deduplicated by
  `(host_id, ts_ms)`. Events are upserted by `(rule, metric, started_at_ms)` so open/close updates stay consistent
  across retries.
- Use `urllib.request` in the agent; add no HTTP client dependency. Retry with backoff and jitter.

### 12.2 API, CLI, and UI

| Interface | Behavior |
|---|---|
| `POST /api/v1/ingest` | Host-token auth (`Authorization: Bearer <host-token>`). Accepts a bounded batch of host metadata, run data, samples, and event upserts. Limit body size and batch count. Returns accepted/duplicate counts and `last_ts_ms`. |
| `GET /api/v1/hosts` | List hosts with last-seen time, status, and sample count. Owner session only in auth mode; demo returns only a fictional sample host. |
| `POST /api/v1/hosts` | Owner only. Adds a host and returns a new random token once. |
| `DELETE /api/v1/hosts/{id}` | Owner only. Revokes/deletes a host; local host cannot be removed. |
| Existing endpoints | Accept optional `?host=<id>`; default is `local`. Unknown host returns 404. Export also accepts `host`. |
| CLI | `resmon host add <name>`, `resmon host list`, `resmon host remove <name>` for server administration. |

- The dashboard adds a host selector in the header when more than one host exists. It stores the selection in the
  URL query or local state and passes `host` to every fetch, chart, table, export, and report.
- Status bar freshness uses the selected host's last sample time. Each host keeps its own thresholds? For this
  phase, effective thresholds are server settings applied to agents through their local config; display the
  threshold values reported by the host.
- Public demo mode never lists real hosts, host names, IP addresses, tokens, or process names.

### 12.3 Security, compatibility, and limits

- Generate host tokens with `secrets.token_urlsafe(32)`. Store only a SHA-256 hash. Compare in constant time. Show
  the token once at creation; never show it again.
- Require HTTPS in docs for remote agents. Keep token values in environment variables or config ignored by git.
  Never log tokens.
- Ingest requires host-token auth even when owner login is off. Owner-only host management APIs enforce auth and CSRF
  when auth is on (trusted local mode stays open, like the rest of the app).
- Validate all inputs: numeric ranges, timestamps within a future tolerance, bounded string lengths, batch size, and
  event fields. Reject unknown hosts and revoked tokens with 401/403.
- Single-host local behavior must stay unchanged when no extra hosts exist. The host selector is hidden with one host.
- Host clocks can differ. Timelines stay per host; do not merge series across hosts without time alignment. Document
  clock skew as a limitation.
- Storage grows with hosts: report per-host row counts and total size in docs and `resmon db stats`/host view.

### 12.4 Acceptance checklist

- [x] Two fake agents ingest into separate host DBs; local host stays intact; default API calls return `local`.
- [x] Each read route accepts `host`, rejects unknown hosts with 404, and returns isolated data.
- [x] Ingestion rejects missing, wrong, or revoked tokens; owner-only host management checks auth and CSRF.
- [x] Replayed batches do not duplicate samples or events; event close updates apply once.
- [ ] Server outage test shows local samples waiting and then syncing after recovery; accepted counts match.
- [ ] Dashboard host selector switches all panels and exports; stale state is per host.
- [ ] Demo mode never leaks real host names, tokens, or process names. No host selector appears for a single host.
- [x] Existing v1 tests pass with only the local host; no change to existing sample-table schema.
- [x] No new Python dependency is added (Part A).

Because this phase is large, split it only with owner approval (for example, server/ingest first, then agent/UI).
If split, each part still ends with its own commit message.

**Split (owner approved, 2026-12-22).** Part A: server side (registry, per-host databases, ingest, `/hosts`,
`?host=`, `resmon host`). Part B: `resmon agent` with sync and retry, the outage test, and the dashboard host
selector.

**Part A implementation note (2026-12-22).** `resmon/hosts.py` (registry, tokens), `resmon/ingest.py` (batch
validation), `repository.ingest_batch` (one transaction, dedupe/upserts), `resmon/api/multihost.py` (`/ingest`,
`/hosts`), host resolution in `routes.get_con` and the routes that open databases themselves, and `resmon host`.
Decisions beyond §12: the CLI takes an `id` plus `--name` (not a bare name), because ids appear in URLs and file
names; removal revokes the token and renames the database instead of deleting it; with login off, host management
over HTTP is limited to loopback clients because a token grants write access; reported thresholds are stored as
the host database's threshold override, so `/health` and reports show them, while the editor, alerts, processes and
live breakdowns stay local-only (400/404/`not_collecting` for agent hosts); `/health?host=` derives collector state
from the age of the newest ingested sample. Checked over real HTTP (`resmon serve` + `urllib`): 401 without token,
60 samples accepted then 60 duplicates on replay, per-host reads, `/hosts` status, token absent from the log and
the registry. See `API_SPECIFICATION.md` §4.16, `DATABASE_DESIGN.md` §12, `PROJECT_SPECIFICATION.md` §6.11, D-044.

**Commit message after Part A:** `Add multi-host server: host registry, ingest API and host-scoped reads`

**Commit message after completion:** `Add multi-host agents and host selector`

---

## 13. New configuration and secrets (summary)

Planned names and defaults. Confirm exact validation when each phase lands, then copy them into
`PROJECT_SPECIFICATION.md`, `config.example.toml`, and `DEPLOYMENT.md` in the same change.

| Phase | Key or env var | Default / rule |
|---|---|---|
| 1 | `RESMON_AUTH_PASSWORD` | Unset = auth off. Secret. Minimum 8 characters. |
| 1 | `RESMON_SESSION_SECRET` | Unset = random per process. Secret, at least 32 characters. |
| 1 | `api.public_demo` / `RESMON_PUBLIC_DEMO` | `"off"` default; `"sample"` for public demo. |
| 2 | `[alerts]` `enabled`, `cooldown_minutes`, `min_severity`, `notify_on_close` | `false`, `15`, `"warning"`, `false`. |
| 2 | `[alerts.webhook]` `enabled`, `kind`, `timeout_s` | `false`, `"generic"` (`generic`/`slack`/`discord`), `5`. |
| 2 | `[alerts.email]` `enabled`, `host`, `port`, `username`, `from`, `to`, `use_tls` | `false`, `""`, `587`, `""`, `""`, `[]`, `true`. |
| 2 | `RESMON_ALERT_WEBHOOK_URL`, `RESMON_SMTP_PASSWORD` | Unset. Secrets. |
| 3 | Saved threshold override in `app_settings` | DB row key `thresholds`, not a config key. Reset returns to config values. Bounds in C-04. |
| 4 | `[metrics] enabled` | `false`. |
| 4 | `RESMON_METRICS_TOKEN` | Unset. Secret bearer token for `/metrics`. |
| 6 | `[forecast] min_samples`, `min_span_hours` | `12`, `1`. |
| 9 | `collector.container_mode` / `RESMON_CONTAINER_MODE` | `"auto"`; `"off"` disables cgroup use. |
| 10 | `server.hosts_dir` / `RESMON_HOSTS_DIR` | `data/hosts`. |
| 10 | Host tokens | Created with `resmon host add` or owner API; stored hashed on server; token from env on agent. |

---

## 14. Documentation updates expected per phase

Each phase updates only what it changes, plus the common records:

| File | Update |
|---|---|
| `PROJECT_SPECIFICATION.md` | Scope, requirements, config keys, defaults, and acceptance criteria for landed behavior |
| `API_SPECIFICATION.md` | New routes, auth rules, errors, and response shapes |
| `DATABASE_DESIGN.md` | New tables, columns, indexes, and migrations |
| `DASHBOARD_SPECIFICATION.md` | New panels, controls, demo states, and read-only states |
| `RESOURCE_COLLECTION.md` | New per-volume, per-interface, or cgroup formulas and caveats |
| `DEPLOYMENT.md` / `README.md` | Setup, environment variables, Render notes, and feature list |
| `DECISIONS.md` | Decisions made during implementation, especially deviations from this roadmap |
| `CHANGELOG.md` | User-visible change and measured effects |
| `ROADMAP_V2.md` | Phase status and any approved scope change |

At the end of v2, run the full test suite, `ruff check .`, browser checks for light/dark/mobile states, and a live
Render check for env-driven settings. Record measured overhead and storage changes in `docs/evidence/measurements.md`.
Tag v2.0.0 only after every claimed phase is complete or explicitly moved out of scope.
