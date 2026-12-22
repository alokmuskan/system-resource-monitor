# Dashboard Specification

| Field | Value |
|---|---|
| Document status | Draft for review |
| Version | 0.1.0 |
| Depends on | `PROJECT_SPECIFICATION.md` (FR-13…FR-16, P-04/P-05/P-10, §7 units), `API_SPECIFICATION.md`, `ANOMALY_DETECTION.md` |
| Implements | FR-13, FR-14, FR-15, FR-16, NFR-03, NFR-10 |
| Last updated | 2026-12-22 |

The dashboard is a **single page of static files** (`resmon/api/static/`) served by the application: no build
step, no framework, no CDN. It is served from the same origin as the API, so there is no CORS configuration
and no second server.

---

## 1. Design goals and constraints

| Goal | Consequence |
|---|---|
| Answer "is the machine healthy right now?" in under two seconds of looking | Four KPI tiles above the fold; an active-anomaly banner at the top |
| Answer "what happened in the last hour?" without a reload | Time-window selector that loads stored history |
| Never lie about missing data | `null` renders as "unavailable" + explanation; gaps break lines; staleness is shown |
| Stay explainable | Plain ES modules, one file of app logic, Chart.js for drawing only |
| Work offline | All assets local (NFR-10); no fonts, analytics, or CDN calls |
| Readable on a laptop and a projector | High contrast, large axis labels, 2×2 grid that collapses to 1 column |

Explicit non-goals: drag-to-select ranges, per-process panels, alert channel setup in the UI (channel settings
stay in `config.toml`; the v2 panel only tests and mutes), mobile-native layout, i18n. A course demo does not need
them, and each would compete with correctness for time.

---

## 2. Layout

```text
┌──────────────────────────────────────────────────────────────────────────────────────────┐
│  System Resource Monitor        [ 5m ][ 15m ][ 1h ][ 6h ][ 24h ]    refresh [1s ▾]      │  header
│  Windows 11 · 12 logical CPUs · 15.9 GiB RAM                    ● live · 2 s old         │
├──────────────────────────────────────────────────────────────────────────────────────────┤
│  ⚠ ACTIVE: CPU critical · 98.2 % peak · started 09:25:01 · static threshold 85 %    [×]  │  banner
├──────────────────┬──────────────────┬──────────────────┬──────────────────────────────────┤
│ CPU              │ Memory           │ Disk space       │ Network (current)                │  KPI tiles
│ 57.5 %           │ 57.7 %           │ 39.4 %           │ ↓ 1.13 MiB/s  ↑ 47 KiB/s         │
│ ▁▂▅▇▅▂▁ sparkline│ 9.1 / 15.9 GiB   │ 187.4 / 476.0 GiB│ all interfaces (as reported)     │
├──────────────────┴──────────────────┴──────────────────┴──────────────────────────────────┤
│ CPU utilization (%)                                                    [0–100 fixed axis] │
│  ┌────────────────────────────────────────────────────────────────────────────────────┐  │
│  │            ╱╲      ▓ anomaly band                                                  │  │
│  │  ╱╲___╱╲__╱  ╲____╱                                                               │  │
│  └────────────────────────────────────────────────────────────────────────────────────┘  │
├───────────────────────────────────────────┬───────────────────────────────────────────────┤
│ Memory used (%)                           │ Disk throughput (MiB/s)                       │
│  0–100 fixed axis, GiB in tooltip         │  read ── green · write ── amber, auto scale   │
├───────────────────────────────────────────┼───────────────────────────────────────────────┤
│ Network throughput (MiB/s)                │ Anomaly events (this window)                  │
│  ↓ recv ── cyan · ↑ sent ── magenta        │  09:25:01 CPU critical  53 s  98.2 %          │
│                                           │  09:12:40 NET_RECV warning 12 s 4.0 MiB/s     │
├───────────────────────────────────────────┴───────────────────────────────────────────────┤
│ ● collector running · 5 s · 1,248 samples · DB 3.1 MB · disk I/O ok · 2 events (1 open)    │  status
└──────────────────────────────────────────────────────────────────────────────────────────┘
```

Grid rules:

| Breakpoint | Layout |
|---|---|
| ≥ 1200 px | KPI strip: 4 columns; charts: 2 × 2; events list beside the network chart |
| 900–1199 px | KPI strip: 2 × 2; charts: 2 × 2 |
| < 900 px | Single column, in order: banner, KPI strip, CPU, memory, disk, network, events, status |

Every region has an accessible name (`<section aria-labelledby>`), and the chart canvases have an
`aria-label` plus an adjacent text summary of the latest value (§7.4).

---

## 3. Panels

### 3.1 Header

| Element | Content | Source |
|---|---|---|
| Title | "System Resource Monitor" | static |
| Subtitle | `host · N logical CPUs · X GiB RAM` | `/api/v1/system` |
| Window selector | `5m` `15m` `1h` `6h` `24h` (P-05 default `5m`) | local state (not persisted) |
| Refresh selector | `1s` `2s` `5s` (initial value from `/api/v1/system` → `ui_refresh_ms`, P-04) | local state |
| Live indicator | green dot "live", amber "N s old", red "disconnected" | `/api/v1/health`, latest sample age |

The window selector changes **all four charts and the event list** to a consistent range. It is a segmented
control of buttons, not a dropdown, so the current range is always visible on a projector.

### 3.2 KPI tiles

| Tile | Primary value | Secondary | Visual |
|---|---|---|---|
| CPU | `cpu_percent` as `57.5 %` | 60-sample sparkline (from the current series) | Value text colour shifts to warning/critical when a matching open episode exists |
| Memory | `mem_percent` as `57.7 %` | `mem_used_bytes / mem_total_bytes` in GiB | Thin occupancy bar |
| Disk space | `disk_space_percent` as `39.4 %` | `used / total` in GiB | Occupancy bar; bar turns amber at ≥ 85 %, red at ≥ 95 % (display-only thresholds, **not** anomaly rules) |
| Network | `net_recv_bps` "↓" and `net_sent_bps` "↑" | "all interfaces as reported by the OS" caption (L-04) | No chart sparkline (two series in a tiny space is unreadable) |

Rules:

- A `null` value renders as the literal text **"unavailable"** in muted style, with the reason from
  `availability` as the `title`/tooltip (e.g. "disk I/O is not supported on macOS"). Never `0`.
- If `/samples/latest` returned 404 ("no samples yet"), all tiles show "collecting…" in the same muted style.
- Percentages are formatted with **one decimal**; bytes with **binary units** (KiB/MiB/GiB, one decimal), per
  specification §7 and P-28. Formatting helpers live in `app.js` and are the only place divided by 1024.
- The disk-space amber/red thresholds are a **visual affordance only**. They are deliberately not anomaly
  rules (`ANOMALY_DETECTION.md` §10) and must not create events.

### 3.3 Charts

Four Chart.js line charts, all sharing the selected window as their x-axis.

| Chart | Series | Y-axis | Notes |
|---|---|---|---|
| CPU utilization | `cpu_percent` (blue `#2563eb`) | **fixed 0–100 %** | A fixed axis keeps a 30 % machine visibly calm instead of maximising noise |
| Memory used | `mem_percent` (violet `#7c3aed`) | **fixed 0–100 %** | Tooltip shows `used / total GiB` from the same point |
| Disk throughput | `disk_read_bps` (green `#059669`), `disk_write_bps` (amber `#d97706`) | auto, 0 → nice max in MiB/s | Both series in MiB/s so the legend is honest |
| Network throughput | `net_recv_bps` (cyan `#0891b2`), `net_sent_bps` (magenta `#c026d3`) | auto, 0 → nice max in MiB/s | Caption repeats the interface caveat |

Shared chart configuration (normative):

| Setting | Value | Reason |
|---|---|---|
| `animation` | `false` | At a 1 s demo interval, animation is a permanent jitter source; also reduces CPU on the demo laptop |
| `parsing` | `false`, data passed as `{x, y}` arrays | Avoids re-parsing 1200 points per update |
| `normalized` | `true` | Points are already sorted by the API |
| `spanGaps` | `false` | **A gap must break the line** (RC-08). Connecting across it would invent data |
| Point radius | `0` | 1200 visible dots is noise |
| Line width | `2` | Legible on a projector |
| Tooltip mode | `index`, `intersect: false` | Hovering anywhere in a column shows all series of that timestamp |
| Time tick format | `HH:MM:SS` for ≤ 1 h; `HH:MM` for 6 h/24 h | Readability |
| Max points | Server-enforced 1200 (P-10); client asserts `points.length ≤ 1200` and logs a warning | Defence in depth |
| Decimation | None client-side | The server already bucketed; a second downsampler would hide the server's `bucket_applied_ms` |
| Empty data | Canvas replaced by a placeholder: "No data in this range" | An empty axis looks like zero usage (E-14) |

**Unit conversion rule:** throughput values arrive in **bytes/s** and are converted to MiB/s **only** in the
axis/tooltip formatters. Percentages arrive already computed (`mem_percent`, `disk_space_percent`) and are
never recomputed in JS — one formula, one place (API §3.1).

**Anomaly markers.** For each event returned by `/api/v1/events` that overlaps the window, the chart draws a
translucent vertical band (Chart.js plugin, no external annotation plugin) from `started_at_ms` to
`ended_at_ms` (or to "now" for open episodes), coloured amber (`warning`) or red (`critical`), behind the
series. Bands are capped at 40 per chart; if more exist, the oldest are dropped and the events list shows the
count the API returned, so the visual never claims completeness it does not have. The legend caption explains the band
colour once, under the CPU chart.

### 3.4 Anomaly banner

| State | Content |
|---|---|
| No open episodes | Hidden entirely (no empty alert bar) |
| One open episode | `⚠ ACTIVE: <METRIC> <severity> · <peak> <unit> · started <HH:MM:SS> · <rule label> <threshold>` |
| Multiple open | Same for the most severe/most recent, plus `and N more` (the events list has the rest) |
| Dismissed | A `×` hides the banner **for that episode id** until page reload; it does not stop detection and does not hide the markers |

The banner reads only `status=open` data. Colour: `#fef3c7` background/`#92400e` text for warning,
`#fee2e2`/`#991b1b` for critical — with the literal words "warning"/"critical" in the text, so colour is never
the only signal.

### 3.5 Events list

Rows from `/api/v1/events` for the selected window, newest first:

```text
09:25:01  CPU       critical  static  53 s   98.2 %   (85 %)
09:12:40  NET_RECV  warning   zscore  12 s   4.0 MiB/s (2.1 MiB/s)
```

| Column | Content |
|---|---|
| Started | local `HH:MM:SS` (date added if the window crosses midnight) |
| Metric | uppercase id → display name map (`CPU`, `MEMORY`, `DISK READ`, …) |
| Severity | text badge, not colour-only |
| Rule | `static` / `zscore` (short label with a `title` tooltip giving the full rule) |
| Duration | `ended − started`, or "ongoing" for open episodes |
| Peak | value + unit |
| Threshold | in parentheses, same unit |

Clicking a row opens an inline detail panel (fetches `/events/{id}`) showing `detail.trigger` statistics for
z-score episodes or the limit/params for static ones, plus `end_reason`. This is how a viewer can audit *why*
the tool fired — a course requirement in spirit even if not in writing.

Empty list → "No anomalies in this window", with a secondary line listing the thresholds in force:
"Thresholds: CPU 85 %, RAM 90 %, disk 20 MiB/s, network 5 MiB/s". These values come from
`health.thresholds` (API §4.1), never from hardcoded constants in the client.

### 3.6 Status bar

| Element | Value | Source |
|---|---|---|
| Collector state | `running` / `stopped` / `stalled` dot | `/health` |
| Sample age | "1 s" or "12 s old" (amber when > 3 × interval) | `/health` |
| Samples written | count since start | `/health` |
| DB size | MiB/GiB | `/health` |
| Availability | "disk I/O: unsupported" when a group is not `ok` | `/health` |
| Event counts | "N events (M open)" | `/events` or `/health` |
| Reconnect notice | "disconnected — retrying in N s" | client state |

The status bar is the place where degradation is stated in words. It is not a tooltip-only affordance.

---

## 4. Data fetching

```text
on load:
  GET /api/v1/system        once
  GET /api/v1/health        then every 5 s
  GET /api/v1/samples/latest + /samples + /events     then every effective refresh

on window change:
  GET /api/v1/samples?from&to   (bucket omitted → server decides)
  GET /api/v1/events?from&to
  clear + redraw all charts, keep the newest KPI values

on refresh tick:
  GET /api/v1/samples/latest    → tiles, live indicator, availability
  GET /api/v1/samples?from&to   → replace series, redraw with animation off
  GET /api/v1/events?from&to    → banner, bands, list
```

| Rule | Value | Reason |
|---|---|---|
| Effective refresh interval | `max(user selection, sampling interval, window floor)`, where the window floor is 1 s for 5m/15m, 2 s for 1h, 5 s for 6h/24h. The sampling interval is read from `/health` (`collector.interval_ms`), so the client cannot poll faster than data can arrive | At the 5 s default the sampling interval dominates and each poll returns a new point. At the 1 s demo interval the floors matter: re-querying a 24 h window every second would scan 86 400 rows per second, so the floor keeps server CPU predictable while still feeling live |
| Requests in flight | At most one per endpoint at a time; a tick that arrives while a request is outstanding is skipped (never queued) | Prevents a slow response from creating a backlog (E-16) |
| `from`/`to` | Recomputed each tick as a sliding relative window (`now − W`, `now`) | "Last 5 minutes" must mean that, not a frozen range |
| `torigin` source | `Date.now()` (client clock) | The server clamps a future `to` (API §4.4); clock skew therefore cannot empty the chart |
| Tab hidden | Polling stops (`document.visibilityState`) and resumes with an immediate fetch on visibility | No background request storms (E-16) |
| Error handling | Exponential backoff 1 s → 5 s → 15 s (cap), banner "disconnected", charts keep last data; the first successful response resets the backoff | A frozen chart with a clear notice is better than a cleared chart |
| Health failures | Do not stop data polling (health is diagnostic, not an authority) | Redundant failure domains |
| `cache` | `cache: "no-store"` on API fetches | Never show a cached sample as live |
| Concurrency | Requests fired in parallel with `Promise.allSettled`; one failing endpoint does not blank the others | Partial degradation should look partial |

A client-side state machine, kept in `app.js`:

```mermaid
stateDiagram-v2
    [*] --> Loading
    Loading --> Live : system + first sample OK
    Loading --> Collecting : latest returns 404
    Collecting --> Live : first sample arrives
    Live --> Degraded : health degraded/stalled, or a metric unavailable
    Degraded --> Live : health ok again
    Live --> Disconnected : fetch fails
    Disconnected --> Live : fetch succeeds
    Disconnected --> Disconnected : retry (backoff)
```

The states are visible, never silent: `Collecting` = "collecting…", `Degraded` = amber status dot + word,
`Disconnected` = red dot + banner.

---

## 5. State matrix (must be implemented explicitly)

| State | Trigger | UI |
|---|---|---|
| Initial load | Page open, no data yet | Skeleton tiles ("—"), chart placeholders "loading…", spinner suppressed after 3 s |
| No samples at all | `/samples/latest` 404 | "collecting…" in all tiles; charts show "waiting for first sample" |
| Normal | health `ok`, data present | §2 layout with live dot |
| Metric unavailable | `availability.disk_io = unsupported` | That chart shows "disk I/O unavailable on this platform" + reason; other charts unaffected |
| Metric erroring | `availability.* = error` | Chart shows "temporarily unavailable"; status bar lists the metric; **not** a red full-page error |
| Stalled collector | health `stalled` (a collector is expected but silent — at the 5 s default this starts after 15 s) | Amber dot + "no sample for N s"; charts keep last data; banner explains |
| Collector stopped | health `collector.state = stopped` (a `resmon serve` process) | Grey dot + "collector not running — showing stored history"; no alarm styling and no banner, because a deliberately stopped collector is not a fault; window switching works normally |
| Degraded storage | health `degraded`, `storage.writable = false` | Red banner "storage unavailable — collection stopped"; history still readable |
| No data in range | `points: []` | Chart placeholder "no data in this range"; event list "none in this window" |
| Retention limited | `retention_limited: true` | Small note under the window selector: "history starts <time> (retention: 7 days)" |
| Disconnected | fetch rejection | Red dot + "disconnected — retrying"; no modal, no cleared charts |
| Anomaly active | open event present | Amber/red banner + bands + counts |
| Warming up | z-score window still filling | **Not rendered in v1** (D-022): the fill level lives in detector memory and the API has no route into it, so the client could only guess. The dashboard shows nothing rather than a fabricated progress bar |

Every state above is a testable rendering condition listed in `TESTING_PLAN.md` T-UI-* cases.

---

## 6. Interaction summary

| Action | Effect | Persistence |
|---|---|---|
| Select window | All charts, bands, and event list reload for that range | Session only |
| Select refresh | Polling cadence changes immediately; the window's floor still applies | Session only |
| Hover a chart | Tooltip: timestamp + all series values of that column, formatted units | — |
| Click an event row | Inline detail with rule parameters and trigger statistics | — |
| Dismiss banner | Hides that episode id until reload | Session only |
| Reload page | Everything is re-derived from the API; no client state is authoritative | — |

No keyboard-only blocking interactions; the window/refresh controls are real `<button>`s in a group, event rows
are `<button>`s, and focus order follows visual order.

---

## 7. Visual and accessibility rules

### 7.1 Formatting

| Quantity | Format | Example |
|---|---|---|
| Percent | one decimal + `%` | `57.5 %` |
| Bytes | binary, one decimal + unit | `9.1 GiB`, `187.4 GiB` |
| Throughput | binary, one decimal, per second | `1.13 MiB/s` |
| Duration | compact | `53 s`, `4 m 12 s`, `1 h 03 m` |
| Timestamp | local 24 h clock | `09:25:01` |
| Missing | the word "unavailable" | `unavailable` |

### 7.2 Colour and contrast

- Chart series colours are fixed per metric and repeated in legends; colour never identifies a metric alone
  (legend text does).
- Severity is always words + colour.
- Text contrast ≥ 4.5:1 against its background; chart gridlines ≤ 1 px at low contrast so they do not compete
  with data.
- The palette avoids red/green as the *only* distinction between the two disk directions: read is green with a
  solid line, write is amber with a dashed line, and both are labelled.

### 7.3 Motion

- `animation: false` everywhere; no transitions longer than 150 ms for hover/focus.
- `@media (prefers-reduced-motion: reduce)` removes even those, though the charts are already static.
- No auto-scrolling ticker, no blinking alerts. A banner that flashes is hostile on a projector.

### 7.4 Accessibility

| Requirement | Implementation |
|---|---|
| Charts are not the only representation | Each chart has a one-line text summary element with the latest and window-max value, updated with the data |
| Canvas has a name | `aria-label="CPU utilization chart, last 5 minutes"` |
| Controls are operable | Native buttons, visible `:focus-visible` outline (2 px) |
| Status changes are announced | The status bar and banner live in `aria-live="polite"` regions; the banner text includes severity words |
| Units in text | Axis labels and tooltips include units; never bare numbers |

### 7.5 Browser support

| Browser | Support |
|---|---|
| Chrome/Edge 120+ | Target, verified |
| Firefox 120+ | Target, verified |
| Safari 17+ | Best effort (canvas + ES modules are supported) |
| IE / Edge Legacy | Not supported |

Requires: ES2020 modules, `fetch`, `Intl.NumberFormat`, canvas 2D. No polyfills are shipped.

---

## 8. File structure and implementation constraints

```
resmon/api/static/
├── index.html          semantic structure, <script type="module" src="app.js">
├── app.js              state, fetch loop, formatters, chart setup, marker plugin
├── styles.css          layout grid, tiles, banner, list, print-ish simplicity
└── vendor/
    └── chart.umd.min.js   Chart.js 4.x, pinned, committed (MIT)
```

| Constraint | Rule |
|---|---|
| Dependencies | Only Chart.js. No jQuery, no date library, no CSS framework |
| Build step | None. Files are served as written |
| Globals | `app.js` uses ES module scope; no global variables except the Chart.js UMD `Chart` |
| DOM access | `getElementById`/`querySelector` on a fixed, known structure (no templating engine) |
| Network | Only same-origin `/api/v1/*` and the static files |
| Secrets | None; no keys, tokens, or analytics ids |
| Size budget | `app.js` ≤ 600 lines, `styles.css` ≤ 400 lines; above that, split by panel with a `CHANGELOG` note |
| Error surface | Never `alert()`/`console.error` as the only signal; user-visible state required (§5) |

---

## 9. Performance budget (client)

| Metric | Target |
|---|---|
| First meaningful paint | < 1 s on loopback |
| Request volume at default view | 3 requests per effective refresh (latest, series, events) — under 1 request/s at the 5 s default — plus 1 health every 5 s |
| JSON per refresh | ≤ 100 KB for 5m/15m/1h; ≤ 250 KB for 24h at its 5 s floor |
| JS main-thread work per update | < 30 ms for ≤ 1200 points × 5 series on the reference machine |
| Memory | No unbounded arrays: the client holds only the current window's points, and replaces them each tick |
| CPU while idle | Charts are not animated; polling is the only work |

---

## 10. Acceptance checks specific to the dashboard

| Check | Expected |
|---|---|
| FR-13 | All four charts update without a page reload; tiles match the newest sample; the newest point is ≤ 1.5 × max(refresh, sampling interval) old at p95 |
| FR-14 | Switching to 1 h shows stored history including rows written before the last restart |
| FR-15 | An injected CPU overload shows the banner, a band on the CPU chart, and one row in the list, all referring to the same episode id |
| FR-16 | With disk I/O forced to `null` (fixture or macOS), the disk chart shows "unavailable" with the reason and no other panel is affected |
| Gap rendering | A gap row produces a visual break, not a straight line and not a spike |
| No-data rendering | A range with no rows shows the placeholder, not `0 %` |
| Staleness | Stopping the collector turns the dot amber within ~3 intervals and states the age in words |
| Disconnect | Killing the server shows the disconnected state and recovers automatically when it returns |
| Units | Memory tile reads GiB while the API returned bytes; throughput reads MiB/s while the API returned bytes/s |
| Accessibility | Tab reaches window buttons, refresh, event rows; charts expose text summaries |

---

## 11. Resolved and deferred items

No open question affects an essential requirement (FR-13…FR-16). Items that were open, and their resolutions:

| Item | Resolution |
|---|---|
| How the UI learns the active thresholds | D-016 — read-only `thresholds` in `/api/v1/health` |
| Disk-space amber/red levels | D-017 — display-only constants, not configurable, never anomaly rules |
| Z-score warmup progress in the UI | D-022 — not shown in v1; the fill level has no API source, and the dashboard must not invent one. `resmon db stats` reports baseline sample counts for calibration |

---

## 12. v2 Phase 1: login and public sample demo

The dashboard and site share one access model from `GET /api/v1/auth/session`:

| Mode | What the user sees |
|---|---|
| `open` | v1 behavior: no login controls, live data from the server |
| `owner` | Real host data; toolbar shows **Sign out**; all controls work |
| `demo` | Sample data; a banner reads **Demo mode · sample data, read-only** with an owner sign-in link; toolbar shows **Sign in**; the browser-alert button is disabled; no alerts fire for sample events |
| `locked` | `/dashboard` redirects to `/login?next=/dashboard`; visitors never see a dashboard with empty or real data |

The login page at `/login` uses the shared site top bar, theme toggle, and panel styles. It posts a JSON password to
`/api/v1/auth/login`, shows plain errors for wrong password, too many attempts, or server failure, and redirects to
a same-site `next` path (default `/dashboard`). Sign out calls `POST /api/v1/auth/logout` with the `X-Resmon-CSRF`
header; if demo mode is on, the page returns to the demo view, otherwise it goes to `/login`.

When a dashboard request gets 401 (expired or revoked session), the page goes to `/login?next=/dashboard`. Demo mode
never shows real host names, paths, process names, or database rows. Its sample database provides fictional samples,
events, core values, processes, and host facts, topped up every 5 s while the process runs.

The landing page live card also reads `/api/v1/auth/session`:

- `demo`: copy switches to sample-data text, host shows `Sample data · demo-node`, and the label reads **Sample demo data**.
- `locked`: the card shows **Owner sign in required** and does not request protected data as if it were empty.
- `open`/`owner`: original server-readings copy remains.

---

## 13. Print and login asset notes

The login page uses `login.html` and `login.js` with the shared `site.css`; it loads no external assets. The dashboard
keeps the same print behavior in demo mode, with sample host facts in the printed header.

---

## 14. v2 Phase 2: alert delivery panel

A full-width **Alert delivery** panel (`#alerts-panel`) sits below the anomaly events table and above window
statistics. Its heading has figure index **09**; window statistics moved to **10** in Phase 2 and to **11** after
Phase 3 added the Thresholds panel. It reads `GET /api/v1/alerts`
and `GET /api/v1/alerts/deliveries?limit=50`; it refreshes about every 5 s while the page polls, never in demo or
locked mode.

| Area | Behavior |
|---|---|
| Heading metadata | `loading…`, `delivery off`, `delivery on · warning+ · cooldown 15 min`, or `unavailable` |
| Disabled note | Visible when `enabled` is false: alert delivery is off and needs `[alerts]` plus channel settings in the config |
| Channel table | One row per channel with name, status badge (`ready`, `not configured`, `disabled`), non-secret details, and **Send test** |
| Mute controls | **Mute for 1 hour** (`minutes: 60`) calls `POST /api/v1/alerts/mute`; **Clear mute** calls `DELETE /api/v1/alerts/mute`. Hidden/disabled as appropriate. Muted text shows the local end time |
| Action line | Plain status words for sending, success, failure, mute, and clear mute; failures show the API error message and never a secret |
| Delivery history | Newest 50 rows: created time, channel, trigger, status (plus suppression reason), event id or `test`, and detail (`reason`, sanitized error, attempt count, retry time). Empty state: `No alert deliveries yet.` Error state: `Could not load delivery history.` |
| Load failure | If settings fail to load: `Could not load alert settings. Check the database and try again.` and the channels are cleared |

State rules:

- **`open` and `owner`:** full panel. **Send test** is enabled only when `enabled` is true, the channel status is
  `ready`, and no request is busy. Writes include `X-Resmon-CSRF` when the session has a CSRF token. A 401 sends
  the page to `/login?next=/dashboard`.
- **`demo`:** only `Sign in as owner to manage alert delivery and see delivery history for this host.` The page
  must not request `GET /alerts` or delivery history, because guest alert requests return 401 and would redirect
  to login. No channel, mute, or history data is shown.
- **`locked`:** `/dashboard` redirects to `/login` before the panel is used.

- Secrets and full webhook URLs never appear in the panel, DOM text, or error messages. The email channel shows
  host, port, sender, and recipients only; the SMTP password is never returned by the API.
- In print/PDF output the panel stays, but the interactive mute/test controls are hidden.
- On narrow screens the channel and history tables scroll horizontally inside `.table-scroll`; buttons wrap
  without overlapping text.

---

## 15. v2 Phase 3: threshold editor panel

A full-width **Thresholds** panel (`#thresholds-panel`) sits below **Alert delivery** and above **Window
statistics** (figure index **10**; window statistics is **11**). It reads `GET /api/v1/thresholds` once after
session load and refills the form after each successful save or reset. It never refreshes on the polling timer, so
it cannot overwrite values the owner is typing.

| Area | Behavior |
|---|---|
| Heading metadata | `loading…`, `configured values`, `saved override active`, `unavailable`, or `owner only` |
| Static limit fields | CPU limit (`%`), memory limit (`%`), disk read/write limit (`MiB/s`), network sent/received limit (`MiB/s`). API values are bytes/s; the form shows binary MiB/s and converts on save and preview |
| Hysteresis fields | Trigger samples, clear samples, clear margin (percent limits, `%`), clear margin (rate limits, ratio) |
| Source line | Per field, shows `source: saved override`, `environment`, `config.toml`, `built-in default`, or `command line` from `sources` |
| Inline errors | `422 invalid_parameter` responses map `details.fields` to the matching field's error line and set `aria-invalid`; the action line says `Check the highlighted values.` |
| Preview controls | Window select `1h`, `6h`, `24h` (default), `7d`; button text follows the selection (`Preview last 24h` by default) |
| Preview result | Read-only replay table with metric, current episode count, proposed episode count, plus `last <window> · <N> samples`. Empty sample window: `No samples in this window. Nothing was changed.` |
| Save | Calls `PUT /api/v1/thresholds` with `{values}` and the CSRF header when present. Success updates the form, clears preview, shows `Saved. Effective thresholds updated.` (or the count of closed static episodes), then refreshes `/health` and charts so limit lines use the effective values |
| Reset | Calls `DELETE /api/v1/thresholds`, restores base values in the form, clears preview, and refreshes health/charts |
| Pre-save warning | Always visible before Save: saving closes open static-threshold episodes with end reason `manual` and resets trigger/clear counters; z-score state is not reset. Preview changes nothing |
| Load failure | `Could not load thresholds. Check the database and try again.` and controls are disabled |

State rules:

- **`open` and `owner`:** full editor. Fields, buttons, and preview window are disabled while a request is busy or
  after a load failure. Writes include `X-Resmon-CSRF` when the session has a CSRF token. A 401 sends the page to
  `/login?next=/dashboard`.
- **`demo`:** only `Sign in as owner to edit thresholds for this host.` The page must not request
  `GET /api/v1/thresholds` or any threshold write/preview route, because guests get `401 unauthorized`. The
  dashboard still draws the fixed sample threshold lines from the demo health payload.
- **`locked`:** `/dashboard` redirects to `/login` before the panel is used.
- In print/PDF output the panel stays, but the interactive controls and action line are hidden.
- On narrow screens the field grids collapse to two columns, then one column below 460 px; the preview table
  scrolls inside `.table-scroll`; buttons wrap without overlapping text.

## 16. v2 Phase 5: storage by volume and network by adapter

Two half-width lower panels after **08 Anomaly events**: **09 Storage by volume** and **10 Network by adapter**.
Alert delivery, Thresholds, and Window statistics are renumbered 11, 12, and 13. Below 1040 px both panels take the
full width.

| Panel | Columns | Meta line |
|---|---|---|
| Storage by volume | Volume (mono, wraps), Used, Total (binary units), Use (bar + percent; bar turns critical at ≥ 90 %) | `checked HH:MM:SS · every 150 s[ · N skipped]` |
| Network by adapter | Adapter (mono, wraps), Sent, Received (binary units per second) | `N adapters · every 5 s · live only, not stored` |

Both tables use `table-layout: fixed`, a visually hidden `<caption>`, and `scope="col"` headers. Long names wrap
(`overflow-wrap: anywhere`), so a 390 px screen has no horizontal overflow. The adapter panel always shows the
double-counting / Windows loopback note.

State rules (both panels fetch on every poll; the endpoints read only an in-memory snapshot):

| `state` from the API | Shown |
|---|---|
| `ok` with rows | Table. A missing value reads `unavailable`; an adapter still warming up reads `measuring…`; never `0` |
| `ok` with no rows | `No accessible local volumes found.` / `No network adapters reported.` |
| `warming_up` | `first reading in progress…` (the adapter table shows once adapters are listed) |
| `not_collecting` | `Live breakdowns need the collector on this machine. Start with python -m resmon run.` |
| `unsupported`, `access_denied`, `error`, or no answer | `unavailable: …` with the reason |
| Demo guest | The fixed sample volumes and adapters from the API; no real names |

## 17. v2 Phase 6: capacity forecast and HTML report link

A full-width panel **11 Capacity forecast** after the two breakdown panels; Alert delivery, Thresholds, and Window
statistics are renumbered 12, 13, and 14. It reads `GET /api/v1/forecast?window=7d` once at load and then at most
every 60 s (the trend changes slowly and disk space is sampled at the C-03 stride).

| Area | Content |
|---|---|
| Left | Used percent of the monitored volume (large mono), `used of total` underneath |
| Right | State label in bold (`Rising.` / `Not rising.` / `Not enough data.`) followed by the API message |
| List | `Trend` (signed, per day; hidden while data is insufficient), `Reaches 90 %` and `Reaches 100 %` (only when `rising`: a local date and `in N days/months`, or the API's `beyond the horizon` / `already reached` text), `Data used` (samples and span) |
| Footer | The method sentence from the API: a linear trend of recorded usage, not a workload prediction |

No date is ever shown for a flat, falling, or sparse series. No answer from the server shows
`unavailable: the server did not answer`. Below 720 px the two areas stack.

The Window statistics download row gains **HTML report**, a link to `GET /api/v1/report?from=…&to=…` for the
selected window; the browser downloads one self-contained file (§4.15 of the API specification). Demo guests get
the sample report.

## 18. v2 Phase 9: container limit line

When `/api/v1/system` reports `container.detected`, a second masthead line under the host facts reads
`Container limit: 0.5 CPU · 512.0 MiB — CPU and memory are shown against this limit` (only the limits that apply;
`(CPU: host view)` or `(memory: host view)` when one of them is not limited or fell back). It is hidden otherwise,
including on Windows, macOS, `resmon serve`, and for demo guests. The CPU and memory tiles and charts need no other
change: the stored values already use the limit as 100 % and as total. The host line keeps the host CPU count and
RAM so both views stay visible.

