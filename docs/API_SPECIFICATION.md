# API Specification

| Field | Value |
|---|---|
| Document status | Draft for review |
| Version | 0.1.0 (contract version `v1`) |
| Depends on | `PROJECT_SPECIFICATION.md` §7 (units, timestamps), P-10/P-29; `DATABASE_DESIGN.md` §6 (queries); `ANOMALY_DETECTION.md` (event fields) |
| Implements | FR-08, FR-09, FR-12, FR-16, FR-20, E-13…E-15, NFR-04 |
| Last updated | 2026-12-22 |

**Is a separate API needed?** Yes — but not a separate *service*. The dashboard is a static page that needs
data, so the application exposes a small read-only HTTP API. That API is the boundary between "measurement"
and "presentation", which is also why the charts cannot invent numbers of their own. There is **no second
process and no public/remote API**; the contract below is served by the same process that samples
(`SYSTEM_ARCHITECTURE.md` §1).

---

## 1. Conventions

| Topic | Rule |
|---|---|
| Base path | `/api/v1` (P-29). Breaking changes → `/api/v2`; additive fields do not bump the version |
| Base URL | `http://127.0.0.1:8000` (P-03) |
| Methods | History endpoints are `GET` only. v2 adds owner auth (`POST`) and alert management (`POST`, `DELETE`); these never change history rows |
| Content type | `application/json; charset=utf-8` (UTF-8, no BOM) |
| Timestamps in requests | **Epoch milliseconds as a decimal integer** (`from`, `to`, `bucket`). No ISO strings in query parameters: URLs then carry no timezone ambiguity or `+`/`:` encoding traps |
| Timestamps in responses | Both `ts_ms` (integer, epoch ms UTC) and `ts_iso` (ISO-8601 UTC, e.g. `2026-10-25T09:14:03.250Z`). Clients use `ts_ms` for arithmetic and `ts_iso` for display/debugging |
| Units in responses | Percent 0–100, rounded to 1 decimal (CPU as measured, memory and disk space derived server-side); bytes (integer); bytes/s (float, **unrounded** — a 1-decimal rate would quantise a 4 KiB/s trickle to `0.0`). **No MiB/MB conversion in the API** — the UI formats (specification §7) |
| Missing values | JSON `null`, never `0`, never an omitted key (stable shape for the client) |
| Naming | `snake_case` fields, plural resources, metric ids from `ANOMALY_DETECTION.md` §2 (`cpu`, `memory`, `disk_read`, `disk_write`, `net_sent`, `net_recv`) |
| Ordering | Series ascending by time; event lists descending by `started_at_ms` |
| Limits | Every array is bounded (P-10 for points, `limit` for events). No endpoint can return unbounded data |
| Auth | Four access modes (`open`, `owner`, `demo`, `locked`) from v2 Phase 1; see §4.9. Auth is off when `RESMON_AUTH_PASSWORD` is unset (local single user) |
| CORS | Not enabled: the dashboard is same-origin. A cross-origin client is not supported in v1 |
| Compression | Starlette's `GZipMiddleware` (not Uvicorn itself, which has none) may compress responses > 500 B; clients must not assume it |
| Rate limiting | Login failures and alert test sends are limited in memory (see §4.9 and §4.10). Read endpoints are not rate-limited; the expected load is one or two local tabs polling at ≤ 1 Hz |
| Interactive docs | `/openapi.json` is generated locally; `/api/docs` renders Swagger UI, whose JS/CSS assets are fetched **from a CDN by FastAPI's default template**. It is separate from the hand-written `/docs` page. The dashboard does not load it automatically, and NFR-10's offline claim applies to the dashboard, overview and documentation pages (T-E2E-01). For a strictly offline session use `/openapi.json` or set `api.docs_enabled = false` (the static `/docs` page remains) |

**Contract enforcement.** The Pydantic models in `resmon/api/schemas.py` are the machine-readable twin of this
document. `GET /openapi.json` must describe every endpoint below; a mismatch is a documentation defect found
by the contract test T-API-09, which asserts the presence and required fields of each path.

---

## 2. Endpoint summary

| # | Method | Path | Purpose | Polled by UI |
|---|---|---|---|---|
| 1 | GET | `/api/v1/health` | Liveness, collector state, storage state, metric availability | every 5 s |
| 2 | GET | `/api/v1/system` | Static host facts (CPU counts, RAM total, platform, interfaces, volumes) | once at load |
| 3 | GET | `/api/v1/samples/latest` | Most recent sample (live KPI tiles, live chart point) | every P-04 |
| 4 | GET | `/api/v1/samples` | Historical series for a range, auto-bucketed | on window change and every P-04 when following live |
| 5 | GET | `/api/v1/events` | Anomaly episodes, filtered | every P-04 (open) / on window change |
| 6 | GET | `/api/v1/events/{id}` | One episode with full `detail` | on marker click |
| 7 | GET | `/api/v1/summary` | Min/avg/max/p95 per metric over a window (report numbers) | on demand |
| 8 | GET | `/` and `/static/*` | Dashboard assets (not part of the JSON API) | browser |
| 9 | GET | `/api/v1/auth/session` | Current access mode and CSRF token for an owner session | once at load and after login |
| 10 | POST | `/api/v1/auth/login` | Owner login with a JSON password body | on the login page |
| 11 | POST | `/api/v1/auth/logout` | End the owner session (CSRF header required) | on Sign out |
| 12 | GET | `/api/v1/alerts` | Alert settings, channel state, mute state, and delivery counts | at load and periodically |
| 13 | GET | `/api/v1/alerts/deliveries` | Delivery history, newest first, optional `event_id` and `limit` | with alert panel |
| 14 | POST | `/api/v1/alerts/test` | Send one test message to a ready channel (owner only, rate-limited) | on Send test |
| 15 | POST | `/api/v1/alerts/mute` | Set the mute end time from `minutes` or `until_ms` (owner only) | on Mute |
| 16 | DELETE | `/api/v1/alerts/mute` | Clear the mute (owner only) | on Clear mute |
| 17 | GET | `/api/v1/thresholds` | Effective and configured thresholds, value sources, and bounds (owner only in auth mode) | when the Thresholds panel opens |
| 18 | PUT | `/api/v1/thresholds` | Validate, save, and live-apply a threshold override (owner only) | on Save |
| 19 | DELETE | `/api/v1/thresholds` | Remove the override and restore configured values (owner only) | on Reset |
| 20 | POST | `/api/v1/thresholds/preview` | Read-only history replay of current vs. proposed values (owner only) | on Preview |
| 21 | GET | `/metrics` | Prometheus text exposition, off by default (§4.12; not part of the JSON API) | never; scraped by Prometheus |
| 22 | GET | `/api/v1/volumes` | Live used/total space per local volume (§4.13; not stored) | every P-04 |
| 23 | GET | `/api/v1/interfaces` | Live send/receive rate per network adapter (§4.13; not stored) | every P-04 |
| 24 | GET | `/api/v1/forecast` | Linear disk-space trend and fill-up estimate for the monitored path (§4.14) | every 60 s |
| 25 | GET | `/api/v1/report` | Standalone HTML report download for a window or range (§4.15) | on click |
| 26 | POST | `/api/v1/ingest` | Agent batch upload with a host token (§4.16) | never; agents only |
| 27 | GET | `/api/v1/hosts` | Hosts with freshness, sample count and size (§4.16) | at load |
| 28 | POST | `/api/v1/hosts` | Register a host; returns its token once (§4.16) | on Add host |
| 29 | DELETE | `/api/v1/hosts/{id}` | Revoke a host and retire its database file (§4.16) | on Remove |

Deliberately absent: other mutation endpoints (pause/resume is OE-06), history delete endpoints (pruning is a CLI/ops
concern), per-process endpoints (OE-01), and export endpoints (OE-02) when not enabled. Mutations exist only for
owner login/logout, alert test, alarm mute, the threshold override, host management and agent ingestion.

---

## 3. Shared object schemas

### 3.1 `Sample`

```json
{
  "ts_ms": 1792286413123,
  "ts_iso": "2026-10-25T09:20:13.123Z",
  "interval_ms": 5003,
  "is_gap": false,
  "cpu_percent": 57.5,
  "mem_total_bytes": 17045676032,
  "mem_used_bytes": 9827139584,
  "mem_available_bytes": 7218544640,
  "mem_percent": 57.7,
  "swap_used_bytes": 1268723712,
  "disk_read_bps": 1424000.0,
  "disk_write_bps": 0.0,
  "disk_space_used_bytes": 201250991104,
  "disk_space_total_bytes": 511101108224,
  "disk_space_percent": 39.4,
  "net_sent_bps": 48213.0,
  "net_recv_bps": 1183721.5,
  "availability": {
    "cpu": "ok", "memory": "ok", "disk_io": "ok",
    "disk_space": "ok", "network": "ok"
  }
}
```

| Field | Type | Null? | Meaning |
|---|---|---|---|
| `ts_ms` | integer | no | Sample completion time, epoch ms UTC (P-27) |
| `ts_iso` | string | no | Same instant as ISO-8601 UTC with milliseconds and `Z` |
| `interval_ms` | integer | no | Measured monotonic interval for this sample (RC-03) |
| `is_gap` | boolean | no | True when the previous sample was more than P-11 earlier (P-11 is itself a gap threshold: gap factor × interval, 3 s by default) (RC-08) |
| `cpu_percent` | number | yes | 0–100 of total logical capacity |
| `mem_total_bytes` | integer | yes | Physical memory |
| `mem_used_bytes` | integer | yes | Memory in use as reported by the OS |
| `mem_available_bytes` | integer | yes | Memory obtainable without swapping |
| `mem_percent` | number | yes | **Derived server-side:** `(total − available) / total × 100`; `null` if either input is `null` |
| `swap_used_bytes` | integer | yes | Swap/pagefile in use |
| `disk_read_bps`, `disk_write_bps` | number | yes | Bytes/s across all block devices |
| `disk_space_used_bytes`, `disk_space_total_bytes` | integer | yes | Occupancy of the monitored path (P-31) |
| `disk_space_percent` | number | yes | **Derived server-side:** `used / total × 100` |
| `net_sent_bps`, `net_recv_bps` | number | yes | Bytes/s across all interfaces as reported by the OS (virtual adapters included; loopback is counted on Linux but not on Windows 11, L-04) |
| `availability` | object | no | Per-group status: `ok`, `unavailable`, `unsupported`, `access_denied`, `error` (groups: `cpu`, `memory`, `disk_io`, `disk_space`, `network`, and from v1.0 `kernel`) |
| `cpu_per_core` | array of number | yes | v1.0: utilization of each logical CPU, whole percent (stored as one byte per core, D-031) |
| `ctx_switches_ps`, `interrupts_ps` | number | yes | v1.0: context switches/s and hardware interrupts/s (all CPUs) |
| `soft_interrupts_ps` | number | yes | v1.0: soft interrupts/s; always `null` on Windows (psutil reports no value there) |
| `syscalls_ps` | number | yes | v1.0: system calls/s; always `null` on Linux (psutil reports no value there) |
| `process_count` | integer | yes | v1.0: number of processes at sample time |

The v1.0 fields are additive (§8: no version bump). Rows recorded before v1.0 carry `null` in them.
`SeriesPoint` (§3.2) carries bucket averages of the four kernel rates and of `process_count`, not
`cpu_per_core` — the per-core view has its own endpoint (§4.8c).

`mem_percent` and `disk_space_percent` appear only in API responses. They are **never stored**
(`DATABASE_DESIGN.md` §1), which is why they are flagged as derived here.

### 3.2 `SeriesPoint`

Used by `/samples` when bucketing is in effect. It carries the per-point values the four charts need
(`cpu_percent`, memory bytes + percent, disk and network rates), **not** `swap_used_bytes`,
`disk_space_*`, or `availability` — those are properties of an instant, read from `/samples/latest` and
`/health`. Additionally:

| Field | Type | Meaning |
|---|---|---|
| `sample_count` | integer | How many stored samples were averaged into this bucket (1 when `bucket_applied_ms` equals a single interval) |
| `any_gap` | boolean | At least one sample in the bucket was a gap; the UI must break the line here |

When a bucket average is computed, `mem_percent` is derived from the **averaged** bytes, so percent and bytes
in the same point always agree.

### 3.3 `Event`

```json
{
  "id": 41,
  "rule": "static_threshold",
  "metric": "cpu",
  "severity": "critical",
  "started_at_ms": 1792286701000,
  "started_iso": "2026-10-25T09:25:01.000Z",
  "ended_at_ms": 1792286754000,
  "ended_iso": "2026-10-25T09:25:54.000Z",
  "duration_ms": 53000,
  "peak_value": 98.2,
  "threshold_value": 85.0,
  "sample_count": 53,
  "is_open": false,
  "end_reason": "cleared"
}
```

| Field | Type | Null? | Meaning |
|---|---|---|---|
| `id` | integer | no | Database id, stable, used to fetch detail |
| `rule` | string | no | `static_threshold` \| `zscore` |
| `metric` | string | no | One of the six metric ids |
| `severity` | string | no | `warning` \| `critical` (per-sample max, `ANOMALY_DETECTION.md` §5.1) |
| `started_at_ms` / `started_iso` | integer / string | no | First triggering sample |
| `ended_at_ms` / `ended_iso` | integer / string | **yes** | Last abnormal sample; `null` while open |
| `duration_ms` | integer | yes | `ended − started`; `null` while open (the UI shows elapsed time itself) |
| `peak_value` | number | no | Maximum observed value during the episode |
| `threshold_value` | number | no | Limit in force at open (percent or bytes/s) |
| `sample_count` | integer | no | Evaluated non-`null` samples inside the episode |
| `is_open` | boolean | no | Convenience flag = `ended_at_ms is null` |
| `end_reason` | string | yes | `cleared` \| `collector_gap` \| `shutdown_unknown` \| `manual`; `null` while open |

`detail` (the JSON blob from `ANOMALY_DETECTION.md` §8) is **excluded** from list responses and returned only by
`/events/{id}`, to keep the list small.

### 3.4 `Error`

```json
{
  "error": {
    "code": "invalid_range",
    "message": "from must be less than to",
    "details": { "from": 1792286800000, "to": 1792286700000 }
  }
}
```

| Code | HTTP | When |
|---|---|---|
| `invalid_parameter` | 400 / 422 | Wrong type, out of range, unknown enum value (including FastAPI's own validation, remapped by an exception handler), or invalid threshold values in a `PUT /api/v1/thresholds` / preview request (422 with `details.fields`) |
| `invalid_range` | 400 | `from >= to`, or a range so large it exceeds the retention window by more than one allowed multiple |
| `alerts_disabled` | 400 | Alert delivery is off (`alerts.enabled = false`), so no test can be sent |
| `channel_not_configured` | 400 | The chosen channel is disabled or missing its required settings |
| `unauthorized` | 401 | Login required in auth mode, or wrong login credentials |
| `forbidden` | 403 | CSRF header missing or wrong on an owner write |
| `not_found` | 404 | Unknown event id, or unknown path |
| `rate_limited` | 429 | Too many failed logins or too many test messages; includes `Retry-After` |
| `delivery_failed` | 502 | The test message could not be sent; message text is sanitized |
| `storage_unavailable` | 503 | Database is missing, unreadable, or failed `quick_check` |
| `internal_error` | 500 | Unexpected failure; the message is generic and the traceback is only in the log (never leaked) |

Every error body uses the same envelope. FastAPI's default `{"detail": …}` shape is **not** returned, because
a client should not need two parsers. This is enforced by a custom `RequestValidationError` handler
(T-API-08).

---

## 4. Endpoints

### 4.1 `GET /api/v1/health`

Liveness and degradation report (FR-20, FR-16). Returns **200** whenever the process can answer; the `status`
field carries the verdict. (A 503 here would make the dashboard treat "collector stalled" as "server down",
which is the opposite of what a monitoring UI needs.)

```json
{
  "status": "ok",
  "app_version": "0.1.0",
  "uptime_s": 3120.4,
  "collector": {
    "state": "running",
    "run_id": 7,
    "interval_ms": 5000,
    "last_sample_ts_ms": 1792286413123,
    "last_sample_age_ms": 2140,
    "samples_written": 624,
    "samples_skipped": 0,
    "write_errors": 0,
    "metric_errors": 0
  },
  "storage": {
    "schema_version": 5,
    "writable": true,
    "size_bytes": 41263104,
    "last_prune_ts_ms": 1792282800000
  },
  "metrics_available": {
    "cpu": "ok", "memory": "ok", "disk_io": "ok",
    "disk_space": "ok", "network": "ok"
  },
  "thresholds": {
    "cpu_percent": 85.0,
    "memory_percent": 90.0,
    "disk_read_bps": 20971520.0,
    "disk_write_bps": 20971520.0,
    "net_sent_bps": 5242880.0,
    "net_recv_bps": 5242880.0,
    "trigger_samples": 3,
    "clear_samples": 5,
    "clear_margin_pct": 5.0,
    "clear_margin_ratio": 0.2
  },
  "warnings": []
}
```

| Field | Values | Rule |
|---|---|---|
| `status` | `ok` \| `degraded` \| `stalled` | Precedence, evaluated in order: (1) **`degraded`** if `storage.writable` is false, `write_errors > 0`, or any group is `error`; (2) **`stalled`** if a collector is expected in this process **and** `last_sample_age_ms > max(3 × interval_ms, 5000)`; (3) otherwise **`ok`**. `degraded` outranks `stalled` because a storage failure is what *causes* the staleness (E-06) and the red banner keys on it; the age remains visible in `last_sample_age_ms` |
| `collector.state` | `running` \| `stopped` \| `stalled` | `stopped` when the process runs in `serve`-only mode (no collector was started — expected, not a fault); `stalled` when a collector *is* expected but has not written within the stall threshold; `running` otherwise. In `serve` mode the age check in `status` is skipped, so a stopped collector reports `ok` rather than an alarm |
| `collector.run_id` | integer \| null | The `collector_runs` row being written; `null` in `serve` mode, where this process owns no run |
| `collector.samples_written`, `samples_skipped`, `write_errors`, `metric_errors` | integer | Per-process counters for the current run; all `0` in `serve` mode. They intentionally reset on restart — cumulative history belongs in the database (`collector_runs`), not in a health payload |
| `last_sample_age_ms` | integer \| null | `null` if there are no samples at all |
| `metrics_available.*` | `ok` \| `unavailable` \| `unsupported` \| `access_denied` \| `error` | Derived from the latest sample plus the run's platform; `unsupported` (e.g. macOS disk I/O, L-06) is expected and does **not** degrade health |
| `thresholds` | object | Effective threshold values in force (P-12…P-21), including a saved dashboard override (v2 Phase 3), so the UI can state them and draw limit lines without hardcoding. Edit them through `/api/v1/thresholds`; this field is read-only |
| `warnings` | array of strings | Human-readable, displayable as-is, e.g. `"disk I/O unsupported on this platform"` |

`storage.size_bytes` is the database file size (not including `-wal`).

### 4.2 `GET /api/v1/system`

Static host facts, fetched once per page load. No `psutil` calls per request beyond cheap cached values
collected at startup.

```json
{
  "host": "DESKTOP-ABC123",
  "platform": "Windows-11-10.0.22631-SP0",
  "python_version": "3.13.5",
  "psutil_version": "7.2.2",
  "boot_time_ms": 1792286413095,
  "ui_refresh_ms": 1000,
  "cpu": { "logical": 12, "physical": 8 },
  "mem_total_bytes": 17045676032,
  "swap_total_bytes": 4294967296,
  "volumes": [
    { "device": "D:\\", "fstype": "NTFS", "total_bytes": 511101108224, "used_bytes": 201250991104 }
  ],
  "interfaces": ["Wi-Fi", "Ethernet", "Loopback Pseudo-Interface 1"],
  "monitored_disk_space_path": "D:\\",
  "container": {
    "mode": "auto", "detected": false, "cgroup_version": null, "cpu_source": "host",
    "memory_source": "host", "cpu_quota_cores": null, "memory_limit_bytes": null,
    "reason": "not Linux", "fallbacks": {}
  }
}
```

`container` (v2 Phase 9) says which CPU and memory view the collector in this process uses. Inside a limited
Linux container it reads, for example, `"detected": true, "cgroup_version": 2, "cpu_source": "cgroup",
"memory_source": "cgroup", "cpu_quota_cores": 0.5, "memory_limit_bytes": 536870912`. `cpu_source` and
`memory_source` are `cgroup` or `host`; `reason` explains a host view (`not Linux`, `container_mode = off`,
`no cgroup hierarchy found`, `no CPU quota or memory limit below the host`, or a file error). `fallbacks` lists
metrics that switched to the host value after a read failure during the run. `mem_total_bytes` and `cpu` stay the
host values; the limits are in `container`. `resmon serve` reports `"reason": "not_collecting"` with null sources,
and demo guests get fictional facts (`"reason": "sample data: not a container"`). `/api/v1/health` adds
`container` with `detected`, `cgroup_version`, `cpu_source`, `memory_source`, and a warning per fallback.

`interfaces` is informational only; the aggregate network metric covers all of them (L-04). Fields that cannot
be determined on the platform are `null` (e.g. `cpu.physical` on some systems) — never guessed.
`ui_refresh_ms` (P-04) seeds the dashboard's refresh selector; it is informational and never affects collection.
Everything here is captured once at startup, so this endpoint costs no `psutil` calls per request.

### 4.3 `GET /api/v1/samples/latest`

The newest stored sample (FR-08). This is the only endpoint the live KPI tiles need.

| Status | Body |
|---|---|
| 200 | a `Sample` |
| 404 | `not_found` with `message: "no samples recorded yet"` (startup before the first tick, or an empty DB) |

The UI must handle 404 as "collecting…", not as an error (§5 of `DASHBOARD_SPECIFICATION.md`).

### 4.4 `GET /api/v1/samples`

Historical series for charts (FR-09). Returns one array of points covering all metrics, not one array per
metric: the charts share a timeline, and a single response keeps the four panels aligned.

| Parameter | Type | Default | Rules |
|---|---|---|---|
| `from` | integer (epoch ms) | `to − 5 min` | Must be < `to` |
| `to` | integer (epoch ms) | `now_ms` | A value beyond `now + 60 s` is clamped to that bound (not rejected), tolerating small client-clock skew |
| `bucket` | integer (ms) | auto | Minimum 1; if omitted or too small, the server raises it so that points ≤ P-10 (1200) |

Response `200`:

```json
{
  "from_ms": 1792286113000,
  "to_ms": 1792286413000,
  "requested_bucket_ms": 0,
  "bucket_applied_ms": 5000,
  "max_points": 1200,
  "point_count": 60,
  "retention_limited": false,
  "interval_ms": 5000,
  "points": [
    {
      "ts_ms": 1792286113000,
      "ts_iso": "2026-10-25T09:15:13.000Z",
      "sample_count": 1,
      "any_gap": false,
      "cpu_percent": 31.2,
      "mem_total_bytes": 17045676032,
      "mem_used_bytes": 9000000000,
      "mem_available_bytes": 8045676032,
      "mem_percent": 52.8,
      "disk_read_bps": 0.0,
      "disk_write_bps": 189440.5,
      "net_sent_bps": 12000.0,
      "net_recv_bps": 480000.0
    }
  ]
}
```

| Field | Meaning |
|---|---|
| `requested_bucket_ms` | What the client asked for (`0` = auto) |
| `bucket_applied_ms` | What the server actually used (P-10 enforcement) |
| `point_count` | `points.length`, so the client need not trust its own parse |
| `retention_limited` | True when `from_ms` is older than the retention cutoff; the series starts at the oldest surviving row (E-13). Not an error |
| `interval_ms` | Configured sampling interval at request time (informational; historical rows may have used a different one) |

Empty range → `200` with `"points": []`, `"point_count": 0` (E-14). The UI shows a "no data in this range"
message; it must not render an empty chart as if the value were zero.

Validation errors → `400 invalid_range` / `invalid_parameter` (E-15).

### 4.5 `GET /api/v1/events`

Anomaly episodes (FR-12).

| Parameter | Type | Default | Rules |
|---|---|---|---|
| `from` | integer ms | `now − 24 h` | Include episodes that **overlap** the range (started before `to`, ended after `from`, or still open) |
| `to` | integer ms | `now` | |
| `metric` | string | all | One of the six ids; unknown → `400 invalid_parameter` |
| `rule` | string | all | `static_threshold` \| `zscore` |
| `status` | string | `all` | `all` \| `open` \| `closed` |
| `limit` | integer | 100 | 1–1000; values above 1000 are clamped, not rejected |

```json
{
  "from_ms": 1792282813000,
  "to_ms": 1792286413000,
  "count": 2,
  "open_count": 1,
  "events": [ { "id": 41, "rule": "static_threshold", "metric": "cpu", "…": "…" } ]
}
```

- Ordered by `started_at_ms` **descending** (newest incident first).
- `count` is the number returned; `open_count` is the number of open episodes in the result (the banner uses
  it to avoid parsing every event).
- No `detail` in list items (payload discipline).

### 4.6 `GET /api/v1/events/{id}`

One episode including `detail` (the JSON from `ANOMALY_DETECTION.md` §8, parsed into an object, not a string).

| Status | Body |
|---|---|
| 200 | `Event` + `"detail": { … }` (or `null` if the row predates the detail field) |
| 404 | `not_found` |

```json
{
  "id": 41, "rule": "zscore", "metric": "net_recv", "severity": "warning",
  "started_at_ms": 1792286701000, "started_iso": "2026-10-25T09:25:01.000Z",
  "ended_at_ms": null, "ended_iso": null, "duration_ms": null,
  "peak_value": 4194304.0, "threshold_value": 2211840.0, "sample_count": 17,
  "is_open": true, "end_reason": null,
  "detail": {
    "rule": "zscore", "metric": "net_recv",
    "params": { "k": 3.0, "window": 300, "min_samples": 60, "min_value": 2097152 },
    "trigger": { "value": 4194304.0, "mean": 412876.8, "stddev": 620000.0, "z": 6.1, "samples_in_window": 300 }
  }
}
```

### 4.7 `GET /api/v1/summary`

Aggregate statistics for a window, used by the report and by the dashboard's "session facts" strip (FR-09
supporting read; NFR-04).

| Parameter | Type | Default | Rules |
|---|---|---|---|
| `window` | string | `1h` | `5m` \| `15m` \| `1h` \| `6h` \| `24h` — matches the dashboard's selectable windows exactly |
| `from` / `to` | integer ms | — | Optional alternative to `window`; if given, both are required and `window` is ignored |

```json
{
  "from_ms": 1792282813000,
  "to_ms": 1792286413000,
  "sample_count": 720,
  "gap_count": 0,
  "open_events": 1,
  "metrics": {
    "cpu":     { "min": 3.1,  "avg": 42.7, "max": 98.2, "p95": 91.4, "unit": "percent", "samples": 720 },
    "memory":  { "min": 44.0, "avg": 57.1, "max": 88.9, "p95": 71.2, "unit": "percent", "samples": 720 },
    "disk_read":  { "min": 0.0, "avg": 210133.0, "max": 9200000.0, "p95": 4100000.0, "unit": "bytes_per_second", "samples": 720 },
    "disk_write": { "min": 0.0, "avg": 1048576.0, "max": 21000000.0, "p95": 12000000.0, "unit": "bytes_per_second", "samples": 720 },
    "net_sent":   { "min": 0.0, "avg": 90000.0, "max": 5200000.0, "p95": 1200000.0, "unit": "bytes_per_second", "samples": 720 },
    "net_recv":   { "min": 0.0, "avg": 240000.0, "max": 8100000.0, "p95": 2200000.0, "unit": "bytes_per_second", "samples": 720 }
  }
}
```

- `avg` is the arithmetic mean of non-`null` values; `p95` is the nearest-rank 95th percentile
  (`DATABASE_DESIGN.md` §6.4).
- `samples` is the count of non-`null` values used for that metric; `0` with `null` aggregates when a metric
  was never collected in the window.
- `gap_count` counts rows with `is_gap = 1` in the window — evidence for "how much of the window is
  trustworthy".
- `unit` is informational so a client can format without knowing the metric id.

### 4.8a `GET /api/v1/processes` (OE-01, opt-in)

Top 5 processes by CPU and by resident memory from a snapshot refreshed every 2 s on its own thread; the handler
never scans. `404 not_found` unless the server runs with `--processes` / `api.expose_processes = true`;
`503 not_ready` until the first two scans exist. Fields per process: `pid`, `name`, `cpu_percent` (share of
the **whole machine**, same 0-100 scale as `Sample.cpu_percent`; `null` until a second scan), `rss_bytes`,
`mem_percent`. Snapshot fields: `ts_ms`, `age_ms`, `refresh_ms`, `warming_up`, `process_count`,
`skipped_access_denied`, `scan_ms`, `backend`, `top_cpu`, `top_memory`. No command lines or usernames.
When a `cpu` or `memory` episode opens with the monitor on, the snapshot's top 5 are stored as
`detail.attribution`.

### 4.8b `GET /api/v1/export` (OE-02)

Streams a bounded range as a download. `from` and `to` are **required** (at most 31 days apart; otherwise
`400 invalid_range`). `format` = `csv` (default) | `json`; `dataset` = `samples` (default) | `events`;
`layout` = `long` (default: `timestamp, ts_ms, is_gap, metric, value, unit`) | `wide` (one column per metric).
Values keep their stored units; `null` is an empty CSV field, never `0`. Same as `resmon db export`.

### 4.8c `GET /api/v1/cores` (v1.0)

Per-logical-core CPU over a range for the heatmap: `from`/`to` as in §4.4 (default last 5 minutes),
`columns` 10–400 (default 120). Response: `from_ms`, `to_ms`, `bucket_ms`, `columns`, `cores`, `matrix`
(`cores` rows × `columns` cells of bucket-average percent, `null` where no sample exists — never 0),
`column_samples` (samples averaged per column).

### 4.8 Static dashboard assets

| Path | Serves | Caching |
|---|---|---|
| `/` | `landing.html` (overview page) | `Cache-Control: no-cache` (so a redeploy is picked up) |
| `/dashboard` | `index.html` (live dashboard) | `Cache-Control: no-cache` |
| `/docs` | `docs.html` (hand-written documentation page) | `Cache-Control: no-cache` |
| `/static/app.js`, `/static/styles.css` | Dashboard code | `no-cache` (small files, must not go stale during development) |
| `/static/site.css`, `/static/site.js`, `/static/logo*.svg`, `/static/favicon.svg` | Overview and documentation assets | `no-cache` |
| `/static/vendor/chart.umd.min.js` | Pinned Chart.js 4 | `Cache-Control: public, max-age=86400` |
| `/api/docs`, `/openapi.json` | Swagger UI / contract docs (when `api.docs_enabled`) | `no-cache` |

Unknown paths → the `Error` envelope with `404 not_found`, not an HTML error page, for `/api/*`; a plain 404
is acceptable for non-API paths.

### 4.9 Authentication and public sample demo mode (v2 Phase 1)

Authentication is off when `RESMON_AUTH_PASSWORD` is unset. Local single-user behavior is then unchanged. When the
password is set (minimum 8 characters), access uses one of four modes returned by `GET /api/v1/auth/session`:

| Mode | Meaning | `/dashboard` | Other `/api/v1/*` routes |
|---|---|---|---|
| `open` | No auth password configured | 200 | Allowed, as in v1 |
| `owner` | Valid owner session | 200, real data | Allowed; writes need `X-Resmon-CSRF` |
| `demo` | Guest, auth on, `api.public_demo = "sample"` | 200, sample data with demo banner | Read-only GET/HEAD with sample data; writes return 401 |
| `locked` | Guest, auth on, demo off | 302 to `/login?next=/dashboard` | 401 `unauthorized` |

**Auth endpoints**

- `GET /api/v1/auth/session` returns `mode`, `authenticated`, `auth_enabled`, `demo_enabled`, and `csrf_token`
  (null unless the request is an owner session).
- `POST /api/v1/auth/login` requires `Content-Type: application/json` with `{"password": "..."}`. On success it
  returns `{ok, mode: "owner", csrf_token, expires_in_s}` and sets the `resmon_session` cookie. Wrong password:
  `401 unauthorized` (generic message). Missing/invalid JSON: `400 invalid_request`. More than 10 failures from
  one client in 60 s: `429 rate_limited` with `Retry-After` header.
- `POST /api/v1/auth/logout` requires an owner session and a matching `X-Resmon-CSRF` header. It revokes the
  session and clears the cookie. Returns `{"ok": true}`; missing/wrong CSRF: `403 forbidden`.
- Session cookies are `HttpOnly`, `SameSite=Lax`, `Path=/`, `Max-Age=604800`, and `Secure` over HTTPS. Values are
  signed with `RESMON_SESSION_SECRET` (or a random per-process secret when unset); a login rotates the session.
- `GET /api/v1/health` always returns 200. In `locked` mode it returns only `{"status": "ok", "app_version": "..."}`.
  In `demo` mode it returns a full demo health payload with no real host details.
- When auth is enabled, `/api/docs` and `/openapi.json` require an owner session (guest `/api/docs` redirects to
  `/login`; `/openapi.json` returns 401). The static `/docs` page, `/`, `/login`, and static assets stay public.
- In `demo` mode, `/api/v1/system` returns fictional host facts (`host: "demo-node"`, `demo: true`), and
  `/api/v1/processes` returns fictional `demo-*` processes. Real host names, paths, database rows, and process
  names are never read for guest requests.
- When auth is enabled, all `/api/v1/alerts` and `/api/v1/thresholds` paths require the `owner` mode, including
  `GET` and preview. Guests in `demo` and `locked` modes get `401 unauthorized` without alert settings, history,
  real threshold values, or replay results.

### 4.10 Alert delivery management (v2 Phase 2)

Alert delivery is off by default. `GET /api/v1/alerts` and the routes below expose non-secret settings, channel
state, mute state, and delivery history. They never return the webhook URL or SMTP password. In open local mode
they are available without login; in auth mode a valid owner session is required (writes also need `X-Resmon-CSRF`).

**`GET /api/v1/alerts`**

```json
{
  "enabled": true,
  "cooldown_minutes": 15,
  "min_severity": "warning",
  "notify_on_close": false,
  "channels": [
    {"name": "webhook", "enabled": true, "configured": true, "status": "ready",
     "kind": "generic", "timeout_s": 5.0},
    {"name": "email", "enabled": true, "configured": false, "status": "not_configured",
     "reason": "missing RESMON_SMTP_PASSWORD", "host": "smtp.example.com", "port": 587,
     "username": "alerts@example.com", "from": "alerts@example.com",
     "to": ["owner@example.com"], "use_tls": true}
  ],
  "mute": {"muted": false, "muted_until_ms": null, "updated_at_ms": null},
  "deliveries": {"pending": 0, "sent": 1, "failed": 0, "suppressed": 0, "total": 1},
  "retry": {"max_attempts": 4, "backoff_s": [10, 60, 300]}
}
```

Channel `status` is `disabled` (master switch or channel off), `not_configured` (enabled but missing settings, with a
non-secret `reason`), or `ready`. Webhook channel objects never include the URL. Email `to` is a list of addresses;
the SMTP password is never returned. `mute.muted` is true only while `muted_until_ms` is in the future.

**`GET /api/v1/alerts/deliveries?event_id=&limit=`**

`event_id` is an optional positive integer; `limit` defaults to 50, minimum 1, and is capped at 200. Response:
`{"count": N, "limit": L, "deliveries": [...]}` ordered newest first by `created_at_ms` then `id`.

| Field | Type | Meaning |
|---|---|---|
| `id` | integer | Delivery row id |
| `event_id` | integer or null | Anomaly event id; `null` for a test message |
| `trigger` | string | `open` \| `escalated` \| `closed` \| `test` |
| `channel` | string | `webhook` \| `email` |
| `status` | string | `pending` \| `sent` \| `failed` \| `suppressed` |
| `attempts` | integer | Send attempts made so far |
| `last_error` | string or null | Sanitized failure text; never contains secrets |
| `reason` | string or null | `muted` \| `cooldown` for suppressed rows |
| `created_at_ms` / `created_iso` | integer / string | Creation time |
| `sent_at_ms` / `sent_iso` | integer / string or null | Successful send time |
| `next_retry_at_ms` / `next_retry_iso` | integer / string or null | Next retry time when pending |
| `rule`, `metric` | string or null | From the event; `null` for a test message |

**`POST /api/v1/alerts/test`**

Request body is optional JSON. `{"channel": "webhook"|"email"}` picks a channel; if the body is omitted, the
single ready channel is used. No ready channel or an unknown channel: `400 invalid_parameter` with details. A chosen
channel that is not ready: `400 channel_not_configured`; alerts disabled: `400 alerts_disabled`. Rate limit: 5 sends
per client per 60 s, then `429 rate_limited` with `Retry-After` and details `retry_after_s`. The send runs
synchronously and stores a final `sent` or `failed` row (`attempts: 1` for a test). Success: `200` with
`{"ok": true, "channel": "...", "delivery": {...}}`. Send failure: `502 delivery_failed` with details
`channel` and optional `delivery_id`; the error text is sanitized and holds no URL or password.

**`POST /api/v1/alerts/mute`**

JSON body must contain exactly one of `minutes` (number greater than 0) or `until_ms` (positive whole epoch ms).
Otherwise `400 invalid_parameter`. Success returns the full `GET /api/v1/alerts` payload plus `"ok": true`.

**`DELETE /api/v1/alerts/mute`**

Clears the mute and returns the full settings payload plus `"ok": true`.

### 4.11 Threshold editor and history replay (v2 Phase 3)

The owner can edit the ten static/hysteresis settings from the dashboard: CPU percent, memory percent,
disk read/write bytes/s, network sent/received bytes/s, trigger samples, clear samples, clear margin percent,
and clear margin ratio. Z-score settings stay in the configuration file. All four routes are owner-only in auth
mode (including GET and preview in `demo` and `locked` modes); writes also need `X-Resmon-CSRF`.

**Precedence and sources.** Effective value order is saved dashboard override > environment > `config.toml` >
built-in default. No environment key exists for these ten values in this phase, so the base source is
`environment`, `config`, or `default`; a value stored in the override row reports `ui`. A stored override is one
JSON object in `app_settings` under key `thresholds`.

**Validation bounds (422 `invalid_parameter` with `details.fields` on failure).** Percent thresholds are greater
than 0 and at most 100. Rate thresholds are greater than 0 and at most 10 GiB/s (C-01). Trigger and clear samples
are whole numbers from 1 to 100. Clear margin percent is 0 to 50 and less than every percent threshold. Clear
margin ratio is 0 to 0.99. Unknown keys and non-numeric values are rejected. Invalid requests write nothing and
keep the old effective values.

**`GET /api/v1/thresholds`**

```json
{
  "effective": {
    "cpu_percent": 70.0, "memory_percent": 90.0,
    "disk_read_bps": 10485760.0, "disk_write_bps": 20971520.0,
    "net_sent_bps": 5242880.0, "net_recv_bps": 5242880.0,
    "trigger_samples": 3, "clear_samples": 5,
    "clear_margin_pct": 5.0, "clear_margin_ratio": 0.2
  },
  "base": {
    "cpu_percent": 85.0, "memory_percent": 90.0,
    "disk_read_bps": 20971520.0, "disk_write_bps": 20971520.0,
    "net_sent_bps": 5242880.0, "net_recv_bps": 5242880.0,
    "trigger_samples": 3, "clear_samples": 5,
    "clear_margin_pct": 5.0, "clear_margin_ratio": 0.2
  },
  "override": {"cpu_percent": 70.0, "memory_percent": 90.0,
               "disk_read_bps": 10485760.0, "disk_write_bps": 20971520.0,
               "net_sent_bps": 5242880.0, "net_recv_bps": 5242880.0,
               "trigger_samples": 3, "clear_samples": 5,
               "clear_margin_pct": 5.0, "clear_margin_ratio": 0.2},
  "sources": {"cpu_percent": "ui", "memory_percent": "ui",
              "disk_read_bps": "ui", "disk_write_bps": "ui",
              "net_sent_bps": "ui", "net_recv_bps": "ui",
              "trigger_samples": "ui", "clear_samples": "ui",
              "clear_margin_pct": "ui", "clear_margin_ratio": "ui"},
  "bounds": {
    "cpu_percent": {"min": 0, "max": 100, "min_exclusive": true, "unit": "%", "type": "number"},
    "trigger_samples": {"min": 1, "max": 100, "min_exclusive": false, "unit": "samples", "type": "integer"},
    "clear_margin_pct": {"min": 0, "max": 50, "min_exclusive": false, "unit": "%", "type": "number",
                         "must_be_less_than": ["cpu_percent", "memory_percent"]}
  }
}
```

`override` is `null` when no saved override exists. `bounds` contains one entry per editable value; the example
shows three entries for brevity. A corrupt or invalid stored override is ignored and `override` is `null`.

**`PUT /api/v1/thresholds`**

JSON body is `{"values": {...}}` with a non-empty object; it may contain all ten values or a subset. Proposed
values merge over the current effective values, are validated as one set, then saved as the complete effective
override. Success returns the `GET` payload plus `"ok": true` and `"closed_events": N`. When any effective
value changed, every open `static_threshold` episode closes in the same transaction with `end_reason = "manual"`
and `ended_at_ms` at the newest stored sample time (or the request time when no samples exist); open z-score
episodes stay open. The live collector applies the new rules before its next detection step without a restart;
static trigger/clear counters reset and z-score windows stay untouched. Saving identical values stores the
override row without closing episodes. Saving with validation errors returns `422 invalid_parameter` and
`details.fields` mapping each field to a plain message, with no DB write and no live change.

**`DELETE /api/v1/thresholds`**

Deletes the `thresholds` override row and restores the configured base values. Returns the `GET` payload plus
`"ok": true` and `"closed_events": N`. Resetting to different effective values closes open static episodes with
`manual` and applies the base rules live in the same way as `PUT`. A missing override row is not an error.

**`POST /api/v1/thresholds/preview`**

JSON body is `{"values": {...}, "window": "1h"|"6h"|"24h"|"7d"}`. `values` has the same rules as `PUT`
(proposed values merged over current effective values); `window` defaults to `24h`. Unknown windows return
`400 invalid_parameter` with `allowed`. Invalid values return `422 invalid_parameter` with `details.fields`.

The route opens a read-only SQLite connection and replays stored samples in the window through the same pure
replay function used by `resmon calibrate` (extracted to `resmon/replay.py`). It never writes data and does not
touch live detector state. Response:

```json
{
  "window": "24h",
  "from_ms": 1792286413000,
  "to_ms": 1792372813000,
  "sample_count": 17280,
  "current": {"values": {"cpu_percent": 85.0, "...": "..."},
              "episodes": {"cpu": 0, "memory": 0, "disk_read": 2,
                           "disk_write": 0, "net_sent": 0, "net_recv": 0}},
  "proposed": {"values": {"cpu_percent": 70.0, "...": "..."},
               "episodes": {"cpu": 3, "memory": 0, "disk_read": 2,
                            "disk_write": 0, "net_sent": 0, "net_recv": 0}}
}
```

`episodes` counts static-threshold episodes per metric that each configuration would raise over the returned
`[from_ms, to_ms]` range. `current.values` are the effective values before the proposal; `proposed.values` are
the complete proposed effective set. The preview window is bounded to 7 days by the allowed `window` values.

### 4.12 `GET /metrics` — Prometheus exposition (v2 Phase 4)

Served at the root path, outside `/api/v1`, because it is not part of the JSON contract. Hidden from the OpenAPI
schema. Full operator guide: `PROMETHEUS.md`.

| Condition | Response |
|---|---|
| `[metrics] enabled = false` (default) | `404 not_found` (JSON envelope) |
| `Authorization: Bearer <token>` equal to `RESMON_METRICS_TOKEN` (constant-time compare) | `200` |
| Bearer token present but wrong, or present while no token is configured | `401 unauthorized` |
| No bearer; auth off and no token configured | `200` |
| No bearer; auth off and a token configured | `401 unauthorized` |
| No bearer; auth on and an owner session | `200` |
| No bearer; demo guest or locked visitor | `401 unauthorized` |

Every `401` carries `WWW-Authenticate: Bearer realm="resmon"`. A `200` has content type
`text/plain; version=0.0.4; charset=utf-8` and always reports the real host, never demo data.

Body: one `# HELP` and one `# TYPE … gauge` line per metric, then its sample line. Metric names, units, and the
availability rule are listed in `PROMETHEUS.md` §3. Each scrape opens one read-only connection and runs three
small queries (newest sample, sample row count, open episode count).

- A missing value is omitted, never written as `0` (same rule as API-04). `resmon_metric_available{metric=…}` is
  `0` for a group whose availability in the newest sample is not `ok`, and all of that group's values are omitted.
- If the database cannot be opened, the response is still `200` with `resmon_storage_writable 0`; the count
  metrics are omitted.
- Labels are limited to `version` and `metric` (the five fixed group names). No host, path, interface, or process
  name appears in the body.
- `resmon_collector_running` uses the same running/stalled/stopped rule as `/api/v1/health`.

### 4.13 `GET /api/v1/volumes` and `GET /api/v1/interfaces` — live breakdowns (v2 Phase 5)

Current snapshots only, kept in memory by two helper threads in `resmon run` (`resmon/collector/breakdowns.py`).
Nothing is written to the database. The aggregate totals in `Sample` stay unchanged and remain the chart source.
Both routes follow the normal access rules: `locked` → `401 unauthorized`; `demo` → fixed fictional volumes and
adapters (real mount paths and adapter names never reach a guest); `open`/`owner` → the real host.

`state` is one of `ok`, `warming_up` (no snapshot yet), `not_collecting` (no collector in this process, e.g.
`resmon serve`; `reason` says how to start one), `unsupported`, `access_denied`, or `error` (the whole list could
not be read; `reason` is the exception type). Both always return `200`; the list is empty unless `state` is `ok` or,
for interfaces, `warming_up` with adapters listed.

```json
{
  "state": "ok", "reason": null,
  "sampled_at_ms": 1797889168912, "stride_s": 150.0, "skipped": 0,
  "volumes": [
    {"device": "C:\\", "fstype": "NTFS", "total_bytes": 258399531008, "used_bytes": 232685064192,
     "available_bytes": 25714466816, "used_percent": 90.0}
  ]
}
```

- `stride_s` = 30 × `collector.interval_ms` (C-03); volumes are rescanned at that stride.
- `skipped` counts mounts that failed or reported zero size. Optical drives are skipped without being read.
- Sorted by `device`, case-insensitive.

```json
{
  "state": "ok", "reason": null, "sampled_at_ms": 1797889173942, "interval_ms": 5000,
  "interfaces": [
    {"name": "Wi-Fi", "sent_bps": 968.7, "recv_bps": 43939.7, "availability": "ok"},
    {"name": "Tailscale", "sent_bps": null, "recv_bps": null, "availability": "warming_up"}
  ]
}
```

- Rates are bytes/s over the measured interval with the total-network guards: no baseline for that adapter →
  `null` + `warming_up`; `dt <= 0` or `dt > gap_factor × interval` → `null` + `gap`; counter went backwards →
  `0.0` (RC-09). An adapter that disappears is dropped; when it returns it warms up again.
- Sorted by `name`, case-insensitive. Adapter rates can double-count VPN/virtual traffic, and Windows does not
  count loopback traffic (L-04).
- `/api/v1/system` keeps its startup `volumes` and `interfaces` fields for compatibility.

### 4.14 `GET /api/v1/forecast` — capacity forecast (v2 Phase 6)

Query: `window` = `1h` | `6h` | `24h` | `7d` (default `7d`); anything else → `422 invalid_parameter`. The window
ends at the server's current time. Read-only; `locked` → `401`; `demo` → the sample disk from the demo database.

Method: an ordinary least-squares line through the stored `disk_space_used_bytes` of non-gap samples, computed in
one SQL aggregate. Rows whose `disk_space_total_bytes` differs from the newest reading (the volume was resized or
replaced) and rows with a null value are left out. It is a trend of recorded usage, not a prediction of workload.

```json
{
  "window": "7d", "from_ms": 1797284373942, "to_ms": 1797889173942,
  "method": "Simple linear trend (least squares) of recorded used space; it is not a prediction of future workload.",
  "min_samples": 12, "min_span_hours": 1.0,
  "current": {"ts_ms": 1797889168912, "used_bytes": 129385934848, "total_bytes": 274877906944, "used_percent": 47.1},
  "samples": 4332, "span_hours": 6.0, "trend_bytes_per_day": 2040109465.6,
  "state": "rising", "message": "Used space is rising by about 1.9 GiB per day.",
  "targets": [
    {"percent": 90, "state": "estimated", "eta_ms": 1802806968912, "days": 56.9, "message": null},
    {"percent": 100, "state": "estimated", "eta_ms": 1803951768912, "days": 70.2, "message": null}
  ]
}
```

- `state`: `insufficient_data` (fewer than `forecast.min_samples` readings, or less than `forecast.min_span_hours`
  between the first and last; `trend_bytes_per_day` is `null`), `not_rising` (slope ≤ 0; no targets), or `rising`.
- `targets` are only present for `rising`. Each is `estimated` (with `eta_ms`/`days` measured from the newest
  reading), `reached` (already at or above the target), or `beyond_horizon` (more than 10 years away; `eta_ms` null).
- `current` is the newest valid reading in the window, or `null` when there is none.

### 4.15 `GET /api/v1/report` — standalone HTML report (v2 Phase 6)

Query: either `window` = `1h` | `6h` | `24h` | `7d` (default `24h`) or `from` (+ optional `to`, default now) in epoch
ms. Mixing both, `to` without `from`, `from >= to` or a range over 31 days → `400` (`invalid_parameter` for a bad
window, else `invalid_range`). Response: `200`, `Content-Type: text/html; charset=utf-8`,
`Content-Disposition: attachment; filename="resmon-report-YYYYMMDD-HHMMSSZ-YYYYMMDD-HHMMSSZ.html"` (UTC).

The document is one self-contained ASCII file: inline CSS with A4 print rules, inline SVG charts (≤ 240 points each,
broken at gaps), no scripts, fonts, images or links. It holds host facts from the newest collector run, summary
statistics, the effective thresholds (including a saved dashboard override), anomaly episodes (newest 200), the
capacity forecast over the report range, and notes on unavailable metrics and gaps. Times are UTC. `resmon report`
renders the same bytes for the same database, range and clock.

`locked` → `401`. `demo` → a sample report from the demo database with fictional host facts and default
thresholds; the real host never appears.

---

### 4.16 Multiple hosts: `?host=`, `/api/v1/hosts` and `POST /api/v1/ingest` (v2 Phase 10)

**`?host=<id>` on read routes.** `/health`, `/system`, `/samples/latest`, `/samples`, `/events`, `/events/{id}`,
`/summary`, `/cores`, `/forecast`, `/report` and `/export` accept an optional `host`. Absent or `local` means this
server's own database, so every v1 client keeps working unchanged. An unknown id is `404 not_found`. Demo guests
can only see the sample host; any other id is 404 for them, so real host ids are never revealed.

| Route with `host=<agent>` | Behaviour |
|---|---|
| `/samples*`, `/events*`, `/summary`, `/cores`, `/forecast`, `/export` | Read that host's database. `/samples` buckets by the agent's interval. |
| `/report` | Built from that host's database: host facts from its collector runs, thresholds as reported. |
| `/system` | The facts the agent reported, plus `host_id`; `404` until the first report. `processes_enabled` is false. |
| `/health` | `host: {id, kind: "agent"}`; collector state from the age of the newest ingested sample (stalled after 3 intervals); thresholds as reported. |
| `/volumes`, `/interfaces` | `state: "not_collecting"`, empty lists (live breakdowns are local only). |
| `/processes` | `404` (process data is local only). |
| `/thresholds*`, `/alerts*` | `400 invalid_parameter`: the editor and alert delivery act on this server only. |

**`GET /api/v1/hosts`** (owner in auth mode; open in local mode; demo: one fictional host).

```json
{"hosts": [
  {"id": "local", "name": "local", "kind": "local", "created_at_ms": null, "last_seen_ms": null,
   "last_sample_ts_ms": 1797913869325, "sample_count": 120960, "interval_ms": 5000,
   "db_size_bytes": 31457280, "status": "ok"},
  {"id": "lab-pi", "name": "Lab Pi", "kind": "agent", "created_at_ms": 1797913500000,
   "last_seen_ms": 1797913870001, "last_sample_ts_ms": 1797913869325, "sample_count": 60,
   "interval_ms": 5000, "db_size_bytes": 98304, "status": "ok", "reported_host": "lab-pi.lan"}
]}
```

`status`: `ok` (newest sample within 3 intervals, at least 5 s), `stale`, `waiting` (no samples yet) or
`unavailable` (database unreadable). Tokens and hashes are never returned.

**`POST /api/v1/hosts`** body `{"id": "lab-pi", "name": "Lab Pi"}` (name optional, 1–64 printable characters).
`id`: 1–32 of `a-z 0-9 -`, starting with a letter or digit, not `local`. `201` returns `{"host": {...}, "token":
"rmh_...", "note": ...}`. **The token is in this response only.** `409 conflict` for a duplicate id (or an existing
file with that name), `422` for an invalid id or name. Owner session plus `X-Resmon-CSRF` with auth on; with auth
off, only loopback clients (`403` otherwise; use `resmon host add` on the server).

**`DELETE /api/v1/hosts/{id}`** revokes the token at once and renames the database `<id>.db.removed-<UTC stamp>`
(its `-wal`/`-shm` too). Nothing is deleted. `400` for `local`, `404` for an unknown id, `409` if the file is busy.
Same access rule as `POST`.

**`POST /api/v1/ingest`** — `Authorization: Bearer <host token>` is always required, even with owner login off;
the route is exempt from the owner/CSRF gate because the token is the credential. Body (JSON, at most 4 MiB):

| Field | Limits |
|---|---|
| `host_id` | Must equal the token's host, else `403`. |
| `samples` | ≤ 2000 `Sample` objects (§3.1 fields). `ts_ms` from 2000-01-01 to now + 5 min, unique within the batch; `interval_ms` 1 ms–1 h; percentages 0–100; byte counts whole numbers ≥ 0; rates finite ≥ 0; `cpu_per_core` ≤ 1024 values; `availability` ≤ 16 short entries. |
| `events` | ≤ 500 `Event` objects (§3.3): known `rule`/`metric`/`severity`; `end_reason` exactly when `ended_at_ms` is set, and not before `started_at_ms`; `detail` ≤ 8 KiB. |
| `runs` | ≤ 20 collector runs (`started_at_ms`, `host`, `platform`, versions, `sample_interval_ms`, optional `ended_at_ms`/`exit_reason`). |
| `system` | Optional object ≤ 32 KiB, shown by `/system?host=`. |
| `thresholds` | Optional editable threshold values (§4.11 keys), validated like the editor; shown in `/health` and reports. |

The first invalid field rejects the whole batch with `422 invalid_payload` and `details.path` (for example
`samples[3].cpu_percent`); nothing is written. A valid batch is written in one transaction:

- samples already stored for that `ts_ms` count as `duplicates` and are not changed;
- events are matched on `(rule, metric, started_at_ms)`: new ones are inserted, open ones updated, closed ones
  final; a new open episode closes an older open one for the same rule and metric (`shutdown_unknown`);
- runs are matched on `started_at_ms`.

```json
{"host_id": "lab-pi", "accepted": 60, "duplicates": 0, "events_inserted": 0, "events_updated": 0,
 "events_unchanged": 0, "last_ts_ms": 1797913869325}
```

`last_ts_ms` is the newest stored sample, so an agent can resume after an outage. Errors: `401` (missing, unknown
or revoked token, with `WWW-Authenticate: Bearer`), `400 invalid_json`, `413 payload_too_large`, `422`, and `503
storage_unavailable` (retry). Host databases follow the server's retention, pruned at most once per
`storage.prune_interval_s` during ingestion.

---

## 5. Behaviour that clients may rely on

| ID | Guarantee |
|---|---|
| API-01 | Every JSON response is UTF-8 and snake_case; unknown fields are absent, never `undefined`-like |
| API-02 | All value fields are present in every `Sample`/`SeriesPoint`, with `null` for missing measurements — a client never needs `if ("cpu_percent" in obj)` |
| API-03 | `ts_ms` is strictly increasing within a series; the client may binary-search or append |
| API-04 | A `null` value is never `0`; rendering code must show "unavailable"/a gap |
| API-05 | No endpoint returns more than `max_points` (1200) series points or 1000 events |
| API-06 | `bucket_applied_ms >= interval_ms`, so a point is never narrower than the resolution of newly written rows. A bucket may still contain a single coarser row written under an older configuration; it is reported with `sample_count = 1`, never interpolated |
| API-07 | Errors always use the §3.4 envelope, including framework validation failures |
| API-08 | Response time for a 1-hour window (720 rows at the 5 s default, 3600 at 1 s) is ≤ 150 ms p95 on the reference machine (NFR-04); this is a target verified by T-PERF-02, not a promise for arbitrary machines |
| API-09 | The live endpoints (`latest`, `open events`, `health`) read committed data only; a sample becomes visible at most one interval + flush delay after measurement (NFR-03) |

---

## 6. Examples

```bash
# health and availability
curl -s http://127.0.0.1:8000/api/v1/health | python -m json.tool

# newest sample
curl -s http://127.0.0.1:8000/api/v1/samples/latest

# last 15 minutes, server-chosen bucket
curl -s "http://127.0.0.1:8000/api/v1/samples?to=$(date +%s%3N)&from=$(( $(date +%s%3N) - 900000 ))"

# last hour, 5-second buckets
curl -s "http://127.0.0.1:8000/api/v1/samples?from=1792286113000&to=1792289713000&bucket=5000"

# open anomalies only
curl -s "http://127.0.0.1:8000/api/v1/events?status=open"

# summary for the report
curl -s "http://127.0.0.1:8000/api/v1/summary?window=1h"
```

Windows note: `date +%s%3N` works in Git Bash, which is the documented shell for this project
(`DEPLOYMENT.md`). PowerShell users can compute epoch ms themselves; the API never requires a particular
shell.

---

## 7. Deliberate omissions and their reasons

| Omitted | Reason |
|---|---|
| `POST`/`PATCH` endpoints | History is append-only; pausing the collector (OE-06) is optional and would add mutable runtime state to a read-only contract |
| Per-metric endpoints (`/samples/cpu`) | The charts need all four panels on one timeline; one response is one query |
| WebSocket/SSE | Polling is sufficient at a 1 s display granularity and is stateless (`TECH_STACK.md` §6.3) |
| Cursor pagination | A bounded `limit` with a time range covers every real query; events are rare |
| Multi-user accounts and API tokens | v2 Phase 1 adds one shared owner password with session cookies; multiple accounts and long-lived tokens stay out of scope |
| Write endpoints for other settings | v2 Phase 3 made the ten static/hysteresis thresholds editable (§4.11) and closes open static episodes on change so episodes stay comparable; z-score and other settings stay in `config.toml` |

---

## 8. Versioning and change policy

- The path version (`v1`) changes only for breaking changes: removing/renaming a field, changing a unit,
  changing a status code's meaning.
- Adding a field, an endpoint, or a new enum value is additive and does not bump the path.
- Every behavior change in this document requires: an update here → an update in
  `DASHBOARD_SPECIFICATION.md` if it affects rendering → a `CHANGELOG.md` entry → the contract test updated.
- The generated OpenAPI document is the arbiter of the implemented contract; if it disagrees with this file,
  the file is corrected in the same change (not in a "later cleanup").
