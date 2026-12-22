# Database Design

| Field | Value |
|---|---|
| Document status | Draft for review |
| Version | 0.1.0 |
| Depends on | `PROJECT_SPECIFICATION.md` §7 (units, retention), P-02/P-06…P-09/P-27, `RESOURCE_COLLECTION.md` (column meanings) |
| Implements | FR-06, FR-07, FR-11, FR-12, FR-17, NFR-06, NFR-08 |
| Last updated | 2026-12-22 |

Engine: **SQLite 3** through Python's stdlib `sqlite3`. One file, `data/resmon.db` (P-02). No ORM, no
migration framework: the schema is small, and the SQL is part of what the report explains.

---

## 1. Design principles

| Principle | Consequence |
|---|---|
| **One row per sample** | Wide `samples` table; one insert per tick; charts need all metrics together, so no joins on the hot path |
| **Bytes and bytes/second only** | No percentage columns for memory or disk space (specification §7); percentages are presentation-layer derivations |
| **`NULL` means "not measured"** | Never `0`; `0` must remain a real measurement (E-05, §7 conventions) |
| **UTC epoch milliseconds** | `INTEGER` timestamps; no text dates, no timezone conversion in SQL |
| **Append-mostly** | `samples` is insert-only (the only exception is pruning); an `anomaly_events` row is written once on open, updated while open only when `peak_value` grows or `severity` escalates, and finalized once on close (no per-second updates) |
| **Bounded growth** | Retention pruning (P-06…P-09) enforced by the app, not by wishful thinking |
| **Explainable gaps** | `collector_runs` records when the collector was running, so a gap in the chart can be attributed |
| **Forward-only schema evolution** | `PRAGMA user_version` + ordered migration functions; no downgrades |

---

## 2. Entity relationships

```mermaid
erDiagram
    COLLECTOR_RUNS ||--o{ SAMPLES : "covers (by time range)"
    COLLECTOR_RUNS ||--o{ ANOMALY_EVENTS : "observed during"

    COLLECTOR_RUNS {
        integer id PK
        integer started_at_ms
        integer ended_at_ms "NULL while running"
        text host
        text platform
        text python_version
        text psutil_version
        text app_version
        integer sample_interval_ms
        text exit_reason
    }

    SAMPLES {
        integer ts_ms PK "epoch ms UTC, unique"
        integer interval_ms
        real cpu_percent
        integer mem_total_bytes
        integer mem_used_bytes
        integer mem_available_bytes
        integer swap_used_bytes
        real disk_read_bps
        real disk_write_bps
        integer disk_space_used_bytes
        integer disk_space_total_bytes
        real net_sent_bps
        real net_recv_bps
        integer is_gap "0/1"
    }

    ANOMALY_EVENTS {
        integer id PK
        text rule
        text metric
        text severity
        integer started_at_ms
        integer ended_at_ms "NULL while open"
        real peak_value
        real threshold_value
        integer sample_count
        text end_reason
        text detail "JSON"
    }
```

There is **no foreign key** from `samples` to `collector_runs`, deliberately: attaching a `run_id` to every
row costs 8 bytes × 17 280 rows/day at the default 5 s interval (86 400 at 1 s) and creates an ordering problem
(the run row must exist before the first
sample). Attribution by time range is exact, cheap, and needs no join. `collector_runs` is a run **log**, and
its presence makes "was the app even running?" answerable without inference.

---

## 3. Schema (v1, normative DDL)

```sql
-- ============================================================
-- resmon schema v1     PRAGMA user_version = 1
-- ============================================================

CREATE TABLE IF NOT EXISTS samples (
    ts_ms                 INTEGER PRIMARY KEY,   -- epoch ms, UTC (P-27)
    interval_ms           INTEGER NOT NULL,      -- measured monotonic delta (RC-03)
    cpu_percent           REAL,                  -- 0..100 of total logical capacity
    mem_total_bytes       INTEGER,
    mem_used_bytes        INTEGER,
    mem_available_bytes   INTEGER,
    swap_used_bytes       INTEGER,
    disk_read_bps         REAL,                  -- bytes/s, NULL if unavailable/gap
    disk_write_bps        REAL,
    disk_space_used_bytes INTEGER,
    disk_space_total_bytes INTEGER,
    net_sent_bps          REAL,
    net_recv_bps          REAL,
    is_gap                INTEGER NOT NULL DEFAULT 0 CHECK (is_gap IN (0, 1))
);

CREATE TABLE IF NOT EXISTS anomaly_events (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    rule            TEXT    NOT NULL,            -- 'static_threshold' | 'zscore'
    metric          TEXT    NOT NULL CHECK (metric IN
                        ('cpu','memory','disk_read','disk_write','net_sent','net_recv')),
    severity        TEXT    NOT NULL CHECK (severity IN ('warning','critical')),
    started_at_ms   INTEGER NOT NULL,
    ended_at_ms     INTEGER,                     -- NULL while the episode is open
    peak_value      REAL    NOT NULL DEFAULT 0,
    threshold_value REAL    NOT NULL,
    sample_count    INTEGER NOT NULL DEFAULT 0,
    end_reason      TEXT    CHECK (end_reason IS NULL OR end_reason IN
                        ('cleared','collector_gap','shutdown_unknown','manual')),
    detail          TEXT,                        -- JSON: window stats, rule params, attribution
    CHECK (ended_at_ms IS NULL OR ended_at_ms >= started_at_ms)
);

CREATE TABLE IF NOT EXISTS collector_runs (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at_ms      INTEGER NOT NULL,
    ended_at_ms        INTEGER,                  -- NULL while running
    host               TEXT    NOT NULL,
    platform           TEXT    NOT NULL,
    python_version     TEXT    NOT NULL,
    psutil_version     TEXT    NOT NULL,
    app_version        TEXT    NOT NULL,
    sample_interval_ms INTEGER NOT NULL,
    exit_reason        TEXT,                     -- 'signal' | 'error' | 'shutdown_unknown' (see §5.4)
    CHECK (ended_at_ms IS NULL OR ended_at_ms >= started_at_ms)
);

-- Range scans on samples use the primary key; no extra index is needed.
CREATE INDEX IF NOT EXISTS idx_events_started   ON anomaly_events (started_at_ms);
CREATE INDEX IF NOT EXISTS idx_events_metric_ts ON anomaly_events (metric, started_at_ms);
-- Fast lookup of currently open episodes, and enforces at most one open episode
-- per (rule, metric) at the database level, not just in the detector.
CREATE UNIQUE INDEX IF NOT EXISTS uq_events_open
    ON anomaly_events (rule, metric) WHERE ended_at_ms IS NULL;

CREATE INDEX IF NOT EXISTS idx_runs_started ON collector_runs (started_at_ms);
```

**As implemented (v2, `PRAGMA user_version = 5`).** The DDL above is schema v1 of this document. The code
adds, in order: v2 — `samples.availability_text` (JSON of the per-group status, so `/samples/latest` can explain a
`NULL`); v3 — `samples.cpu_per_core BLOB` (one unsigned byte per logical CPU, whole percent),
`ctx_switches_ps REAL`, `interrupts_ps REAL`, `soft_interrupts_ps REAL`, `syscalls_ps REAL`,
`process_count INTEGER` (D-031); v4 — `alert_deliveries` and `alert_state` for v2 Phase 2 alert delivery (D-036);
v5 — `app_settings` for saved dashboard threshold overrides (v2 Phase 3, D-037).
Upgrades use `ALTER TABLE ... ADD COLUMN` for new columns and `CREATE TABLE/INDEX IF NOT EXISTS` for new tables;
old rows stay intact and keep `NULL` for added columns. A database from the prototype (whose `runs`/`episodes`
tables never held usable data) has those two tables dropped and its `samples` kept. Measured size: 218 B/row with
12 cores → 25 MiB for 7 days at 5 s, 126 MiB at 1 s (`docs/evidence/measurements.md`).

**Why `ts_ms` is the primary key.** It is unique by contract (one row per timestamp, §7.1), it is the only
column every query ranges over, and in SQLite a `INTEGER PRIMARY KEY` is the rowid itself — so range scans and
`ORDER BY ts_ms` use the table's B-tree with no secondary index. The cost is that duplicate timestamps must be
handled in the application (E-08: keep the first, skip the second).

**Why the partial unique index.** `uq_events_open` makes FR-11 ("never duplicate an open episode") a database
guarantee. If the detector has a bug and tries to insert a second open CPU episode, SQLite raises
`IntegrityError` instead of silently producing two open events. That failure is caught and logged, and the
detector's in-memory state is re-synced from the DB.

**Why `is_gap` is stored rather than inferred.** Inferring `is_gap` from `interval_ms > 3 × configured` at query
time would require knowing the configured interval for that historical row (which may have changed). Storing
one integer makes every row self-describing, including exported CSVs. The redundancy is one byte.

**Why `detail` is JSON text and not columns.** Rule parameters evolve (k, window, threshold, attribution
snapshot). A JSON blob keeps the schema stable while preserving why the episode fired. It is never queried by
field in v1, only displayed and exported.

### 3.1 Schema v4 additions (v2 Phase 2, normative for alert delivery)

Migration v3 → v4 only creates the tables and indexes below. Existing `samples`, `anomaly_events`, and
`collector_runs` rows are unchanged.

```sql
CREATE TABLE IF NOT EXISTS alert_deliveries (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id          INTEGER,                  -- NULL for test messages
    trigger           TEXT    NOT NULL CHECK (trigger IN ('open','escalated','closed','test')),
    channel           TEXT    NOT NULL CHECK (channel IN ('webhook','email')),
    status            TEXT    NOT NULL CHECK (status IN ('pending','sent','failed','suppressed')),
    attempts          INTEGER NOT NULL DEFAULT 0,
    last_error        TEXT,                     -- sanitized; never contains secrets
    reason            TEXT    CHECK (reason IS NULL OR reason IN ('muted','cooldown')),
    created_at_ms     INTEGER NOT NULL,
    sent_at_ms        INTEGER,
    next_retry_at_ms  INTEGER
);

CREATE TABLE IF NOT EXISTS alert_state (
    id              INTEGER PRIMARY KEY CHECK (id = 1),
    muted_until_ms  INTEGER,
    updated_at_ms   INTEGER NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_alert_deliveries_event
    ON alert_deliveries (event_id, trigger, channel) WHERE event_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_alert_deliveries_due
    ON alert_deliveries (status, next_retry_at_ms);
CREATE INDEX IF NOT EXISTS idx_alert_deliveries_created
    ON alert_deliveries (created_at_ms DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_alert_deliveries_event
    ON alert_deliveries (event_id);
```

- `alert_deliveries` has no foreign key to `anomaly_events`, so delivery history survives event pruning. The event
  rule and metric are read with a `LEFT JOIN` and are `NULL` when the event row is gone or for test rows.
- The partial unique index prevents duplicate `(event_id, trigger, channel)` rows. Test rows use `event_id IS
  NULL`, so repeated test messages are allowed.
- `alert_state` holds one row (`id = 1`). A mute is active while `muted_until_ms > now`; clearing sets
  `muted_until_ms` to `NULL` and updates `updated_at_ms`.
- `reason` records why a suppressed row was not sent (`muted` or `cooldown`). It was added during implementation
  so history is readable (D-036).
- Pending rows with `next_retry_at_ms IS NULL` or `<= now` are due; retry uses 4 total attempts with 10, 60, and
  300 s backoff, then stays `failed`. Pending rows resume after restart.

### 3.2 Schema v5 additions (v2 Phase 3, normative for saved dashboard settings)

Migration v4 → v5 only creates the table below. Existing `samples`, `anomaly_events`, `collector_runs`,
`alert_deliveries`, and `alert_state` rows are unchanged.

```sql
CREATE TABLE IF NOT EXISTS app_settings (
    key           TEXT    PRIMARY KEY,  -- 'thresholds' for the dashboard override
    value         TEXT    NOT NULL,     -- JSON object of the editable threshold values
    updated_at_ms INTEGER NOT NULL
);
```

- `key = 'thresholds'` holds one JSON object with all ten editable values (`cpu_percent`,
  `memory_percent`, `disk_read_bps`, `disk_write_bps`, `net_sent_bps`, `net_recv_bps`,
  `trigger_samples`, `clear_samples`, `clear_margin_pct`, `clear_margin_ratio`). Values use the same
  units as `anomaly_events` and the API (`%` and bytes/s).
- Saving the thresholds override and closing open `static_threshold` episodes with `end_reason = 'manual'`
  happen in one transaction (`repository.apply_thresholds_update`). The close time is the newest stored
  sample timestamp, or the request time when the database has no samples.
- Reset deletes the `thresholds` row. The table is available for other settings in later phases.
- An unreadable or invalid stored override is ignored with a warning, and the configured base values stay
  effective (D-037).

---

## 4. Connection and PRAGMA policy

```sql
PRAGMA journal_mode = WAL;        -- readers never block the writer
PRAGMA synchronous = NORMAL;     -- durable across process crash; may lose last tx on power loss
PRAGMA busy_timeout = 5000;      -- wait for short write/checkpoint contention
PRAGMA foreign_keys = ON;        -- convention; no FKs in v1
PRAGMA temp_store = MEMORY;      -- small sorts in GROUP BY stay in RAM
```

| Connection | Owner | Mode | Lifetime |
|---|---|---|---|
| Write connection | Collector thread | read-write | Process lifetime, created **inside** the collector thread |
| Read connections | API request handlers | **read-only** via URI `file:data/resmon.db?mode=ro` | Opened per request, closed in the same handler (context manager) |

- Python's `sqlite3` forbids using a connection across threads by default; the split above means no
  `check_same_thread=False` is ever needed.
- Read-only URI mode means an API bug cannot corrupt or prune data, and a missing DB file raises a clear
  error instead of silently creating an empty one. Python's `sqlite3` only honours the `file:…?mode=ro` form
  when the connection is opened with `uri=True` (`sqlite3.connect(uri, uri=True)`); without that flag the
  string is treated as a literal filename and the mode is silently ignored.
- WAL creates `-wal` and `-shm` files next to the database; both are git-ignored and are part of the DB's
  state for backup purposes (see §9).
- `wal_autocheckpoint` stays at the SQLite default (1000 pages ≈ 4 MB). The collector does not force
  checkpoints; a long-running reader could delay one, which is harmless at this scale.

---

## 5. Write paths

### 5.1 Sample insert

```sql
INSERT INTO samples (
    ts_ms, interval_ms, cpu_percent,
    mem_total_bytes, mem_used_bytes, mem_available_bytes, swap_used_bytes,
    disk_read_bps, disk_write_bps,
    disk_space_used_bytes, disk_space_total_bytes,
    net_sent_bps, net_recv_bps, is_gap
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
```

- One statement, one transaction per tick (default flush per sample; batching is configuration, not schema).
- `INSERT OR IGNORE` is **not** used: a duplicate timestamp should be detected and counted as
  `sample_skipped` (E-08), not silently swallowed. The collector catches `sqlite3.IntegrityError` specifically
  for this case.
- On `OperationalError` (locked/IO) after `busy_timeout`: the sample is dropped, `write_errors` increments,
  the loop continues (E-07). Dropping beats stalling the sampler; the subsequent gap is visible and honest.

### 5.2 Episode open

```sql
INSERT INTO anomaly_events
    (rule, metric, severity, started_at_ms, peak_value, threshold_value, sample_count, detail)
VALUES (?, ?, ?, ?, ?, ?, ?, ?);
```

### 5.3 Episode close (single UPDATE, guarded)

```sql
UPDATE anomaly_events
   SET ended_at_ms = ?, end_reason = ?, peak_value = ?, sample_count = ?, detail = ?
 WHERE id = ? AND ended_at_ms IS NULL;
```

The `AND ended_at_ms IS NULL` guard makes the close idempotent: a double close (or a shutdown racing the
detector) updates zero rows instead of rewriting history.

### 5.4 Run lifecycle

```sql
-- startup
INSERT INTO collector_runs
    (started_at_ms, host, platform, python_version, psutil_version, app_version, sample_interval_ms)
VALUES (?, ?, ?, ?, ?, ?, ?);

-- graceful shutdown
UPDATE collector_runs SET ended_at_ms = ?, exit_reason = ? WHERE id = ?;

-- startup repair of runs left open by a crash/kill (FR-21, E-10)
UPDATE collector_runs
   SET ended_at_ms = (SELECT COALESCE(MAX(ts_ms), started_at_ms) FROM samples),
       exit_reason  = 'shutdown_unknown'
 WHERE ended_at_ms IS NULL;
```

Closing orphans to `MAX(ts_ms)` (the last sample that run could have written) is more accurate than
"now", which would claim the collector was running during the downtime. `exit_reason` is written by the
application as `signal` on an ordered shutdown and `error` on a fatal fault; `killed` is deliberately **not**
a value, because a killed process cannot write its own row — the next start repairs it to `shutdown_unknown`.

Orphaned **episodes** are repaired in the same startup step (FR-21). They need the same "last known sample"
treatment, plus a guard: an open episode whose samples were already pruned must not be closed *before* it
started, which would violate the `ended_at_ms >= started_at_ms` CHECK and abort startup.

```sql
-- startup repair of episodes left open by a crash/kill (FR-21, E-10)
UPDATE anomaly_events
   SET ended_at_ms = MAX(started_at_ms,
                         COALESCE((SELECT MAX(ts_ms) FROM samples), started_at_ms)),
       end_reason  = 'shutdown_unknown'
 WHERE ended_at_ms IS NULL;
```

`MAX(a, b)` here is SQLite's two-argument scalar function, so the result is never earlier than
`started_at_ms`. The repaired row keeps its original `detail` (the trigger statistics that justified opening
it); `end_reason` carries the provenance of the close.

---

## 6. Read paths (the four queries that matter)

All timestamps in queries are epoch ms UTC; all parameters are bound, never interpolated.

### 6.1 Latest sample (live tiles)

```sql
SELECT * FROM samples ORDER BY ts_ms DESC LIMIT 1;
```

O(log n) via the PK B-tree. Called at the UI refresh rate (P-04). Returns `null` fields for absent metrics
instead of omitting keys, so the client's parsing is stable.

### 6.2 Raw range

```sql
SELECT ts_ms, cpu_percent, mem_total_bytes, mem_used_bytes, mem_available_bytes,
       disk_read_bps, disk_write_bps, net_sent_bps, net_recv_bps, is_gap
  FROM samples
 WHERE ts_ms BETWEEN ? AND ?
 ORDER BY ts_ms ASC
 LIMIT ?;                       -- hard cap, P-10 × 4, defense in depth
```

### 6.3 Bucketed range (the chart query)

```sql
SELECT (ts_ms / :bucket_ms) * :bucket_ms                       AS bucket_start_ms,
       AVG(cpu_percent)                                        AS cpu_percent,
       AVG(mem_total_bytes)                                    AS mem_total_bytes,
       AVG(mem_used_bytes)                                     AS mem_used_bytes,
       AVG(mem_available_bytes)                                AS mem_available_bytes,
       AVG(disk_read_bps)                                      AS disk_read_bps,
       AVG(disk_write_bps)                                     AS disk_write_bps,
       AVG(net_sent_bps)                                       AS net_sent_bps,
       AVG(net_recv_bps)                                       AS net_recv_bps,
       MAX(is_gap)                                             AS any_gap,
       COUNT(*)                                                AS sample_count
  FROM samples
 WHERE ts_ms BETWEEN :from_ms AND :to_ms
 GROUP BY bucket_start_ms
 ORDER BY bucket_start_ms ASC;
```

- Integer division on `INTEGER` columns truncates toward zero in SQLite, which is exactly the bucket boundary
  behavior needed (negative timestamps never occur).
- `AVG` ignores `NULL`, and a bucket whose values are all `NULL` stays `NULL` (§7 conventions), so an
  unsupported metric never becomes a fake zero after averaging.
- `MAX(is_gap)` marks a bucket that contained a gap; the chart renders a break there rather than a smoothed
  line across missing time.
- `mem_percent` is computed in Python from the **averaged** bytes, so percent and bytes in the same bucket
  always agree. Percent values (`cpu_percent`, `mem_percent`) are rounded to one decimal by the API layer
  (`API_SPECIFICATION.md` §1); rates are passed through unrounded because a 1-decimal rate would quantise a
  4 KiB/s trickle to `0.0`.
- Rows written under an earlier configuration may be coarser than the current interval. The bucket is never
  finer than the current configured interval, so such a bucket legitimately contains a single older row:
  the API reports it with `sample_count = 1` instead of interpolating a value that was never measured.

**Bucket selection (normative, P-10):**

```
range_ms      = to_ms - from_ms
min_bucket_ms = the configured interval          (never finer than the resolution of newly written rows)
bucket_ms     = max(min_bucket_ms, ceil(range_ms / max_points))
if the caller supplies bucket_ms:  bucket_ms = max(bucket_ms, ceil(range_ms / max_points))
```

The server therefore **never returns more than `max_points` (1200) buckets**; a too-fine requested bucket is
raised automatically and the effective value is reported as `bucket_applied_ms` in the response. This is why
no request can make the API allocate an unbounded response (R-05).

### 6.4 Events and stats

```sql
-- open episodes (banner)
SELECT * FROM anomaly_events WHERE ended_at_ms IS NULL ORDER BY started_at_ms DESC;

-- history with filters
SELECT * FROM anomaly_events
 WHERE started_at_ms <= :to_ms
   AND (ended_at_ms IS NULL OR ended_at_ms >= :from_ms)
   AND (:metric IS NULL OR metric = :metric)
   AND (:status = 'all'
        OR (:status = 'open'   AND ended_at_ms IS NULL)
        OR (:status = 'closed' AND ended_at_ms IS NOT NULL))
 ORDER BY started_at_ms DESC
 LIMIT :limit;

-- summary over a window (per metric, computed with explicit aggregates)
SELECT COUNT(*) AS n, MIN(cpu_percent), AVG(cpu_percent), MAX(cpu_percent)
  FROM samples WHERE ts_ms BETWEEN ? AND ? AND cpu_percent IS NOT NULL;
```

`p95` is computed with an offset on an ordered scan, not with a window function:

```sql
SELECT cpu_percent FROM samples
 WHERE ts_ms BETWEEN ? AND ? AND cpu_percent IS NOT NULL
 ORDER BY cpu_percent ASC
 LIMIT 1 OFFSET (SELECT CAST(COUNT(*) * 0.95 AS INTEGER)
                   FROM samples WHERE ts_ms BETWEEN ? AND ? AND cpu_percent IS NOT NULL);
```

Window functions would also work (SQLite ≥ 3.25), but the offset query is simpler to read and its cost is
bounded by the window size. It is executed at most once per metric per `summary` request.

---

## 7. Retention

Rules (specification §7.2): samples P-06 (7 d), events P-07 (90 d), runs P-08 (90 d); open episodes are
**never** pruned; pruning runs at startup and every P-09 (3600 s), plus on demand via `resmon db prune`.

Cutoffs are computed in Python (`now_ms - days × 86_400_000`) and passed as parameters. Wall-clock→SQL
conversion is avoided so there is exactly one place where time arithmetic happens.

Chunked delete, so pruning never holds the write lock long enough to stall sampling:

```sql
-- repeated until rowcount < chunk (chunk = 20_000)
DELETE FROM samples
 WHERE ts_ms IN (SELECT ts_ms FROM samples WHERE ts_ms < :cutoff ORDER BY ts_ms LIMIT :chunk);
```

```sql
DELETE FROM anomaly_events
 WHERE ended_at_ms IS NOT NULL AND started_at_ms < :cutoff;      -- open episodes survive

DELETE FROM collector_runs
 WHERE ended_at_ms IS NOT NULL AND started_at_ms < :cutoff;
```

- Each chunk is its own transaction; between chunks the collector can write.
- Deleted pages are reused by SQLite; the file does not shrink automatically. `resmon db prune --vacuum`
  runs `VACUUM` explicitly (documented as slow and requiring free space ≈ DB size) and is not automatic.
- `PRAGMA incremental_vacuum` is not enabled: it requires `auto_vacuum` at creation time and would complicate
  the schema for no requirement.
- `resmon db prune --dry-run` prints counts only (no delete), for the report and for safety.

---

## 8. Size model

| Component | Estimate | Basis |
|---|---|---|
| `samples` row payload | ≈ 110 B | 8 B `ts_ms` + 2 B `interval_ms` + 8 B `cpu_percent` + 32 B for the four REAL rate columns + ≈ 30 B for six INTEGER byte counters (SQLite stores an integer in 1–8 B by magnitude, not 8 B fixed) + 1 B `is_gap` + ≈ 15 B record header ≈ 96 B, rounded up to 110 B for varint/alignment overhead. Measured in Phase 2 |
| Page/index overhead | ≈ +30 % | B-tree fill factor, WAL frames |
| **Per day at the 5 s default** | **≈ 2.4 MB** | 17 280 rows × ≈ 140 B |
| 7 days at the default (P-06) | **≈ 17 MB** | Under NFR-06's 40 MB bound |
| 7 days at the supported 1 s interval | **≈ 85 MB** | 604 800 rows; under NFR-06's 150 MB bound, and the setting the report must flag if used for long sessions |
| Events | negligible | A few hundred rows per year at realistic rates |
| Runs | negligible | A few hundred rows per year |

These are **estimates** until T-DB-04 measures the actual file growth over a 10-minute run and extrapolates —
at the default interval and again at 1 s, because the two differ by 5×. If a measurement disagrees, this table
and NFR-06 are updated together; the number is not quietly dropped.

---

## 9. Migration, backup, and integrity

### 9.1 Migrations

- `PRAGMA user_version` holds the schema version; **v1** is the version in this document.
- Startup logic: read `user_version`; if `0` and no tables exist → apply v1 and set `user_version = 1`; if
  less than the code's version → apply migrations in order inside a transaction; if **greater** → refuse to
  start with "database was created by a newer version" (never guess).
- Before applying any migration, the file is copied to `data/backups/resmon-v{old}-{ts}.db`.
- Migrations are forward-only functions (`migrate_1_to_2()`); no downgrade path, no ORM autogeneration.
- Adding a metric later (OE-03) means `ALTER TABLE samples ADD COLUMN …` in a new migration plus a version
  bump — additive, so old rows keep `NULL` for the new column, which is the correct semantics.

### 9.2 Integrity

- `sqlite3` is opened with the default isolation level (`""` → implicit transactions); the collector uses an
  explicit `BEGIN IMMEDIATE … COMMIT` per flush so the write lock is acquired up front and `busy` handling is
  predictable.
- Startup runs `PRAGMA quick_check` (fast) and logs the result; a failure puts `/health` into `degraded` with
  a clear message and starts the app in read-only mode. `PRAGMA integrity_check` is available via
  `resmon db check` for a thorough (slow) run.
- NFR-08: killing the process mid-write is safe by construction (WAL + transaction); the acceptance test
  kills during a burst of writes and then opens the DB.

### 9.3 Backup / export

- Backup = copy `resmon.db` **plus** `-wal`/`-shm` while the app is stopped, or run
  `sqlite3 resmon.db ".backup data/resmon-backup.db"` while it runs (a consistent online copy).
- **Planned (OE-02, Phase 6, not in v1):** `resmon db export --from … --to … --format csv` writes one file per
  metric with `ts_ms,iso_utc,value` using the same range query the charts read, so a CSV in the report cannot
  disagree with a screenshot. Until it exists, `sqlite3 data/resmon.db "SELECT …" -csv` is the documented
  workaround.
- The database is the only durable state. Deleting `data/` resets history; the app recreates the schema.

---

## 10. Testing hooks

| Need | Mechanism |
|---|---|
| Isolated DB per test | `tmp_path` fixture constructs `Config(storage.path=tmp/…)` and calls `init_schema()`; no global state |
| Deterministic timestamps | Tests insert rows with explicit `ts_ms` values, never `time.time()` |
| Retention tests | Insert rows across a synthetic cutoff, run `prune()`, assert counts and that open episodes survive |
| Migration tests | Create a v1 DB from a fixture SQL script, bump the code version, assert the additive column exists and old rows read `NULL` |
| Query-plan checks | `EXPLAIN QUERY PLAN` asserts `samples` range queries use the PK and that the events query uses `idx_events_started` (guards against accidental scans as data grows) |
| Concurrency test | One thread inserting at the configured interval (accelerated) while another runs 100 range queries; assert no `SQLITE_BUSY` leaks to the caller and no rows are lost |

---

## 11. Rejected alternatives inside the database design

| Alternative | Why rejected |
|---|---|
| Per-metric tables (`cpu_samples`, `mem_samples`, …) | Every chart needs all four metrics over the same timeline; that becomes 4 queries or 3 joins per poll, plus 4 inserts per tick |
| Entity-attribute-value (`sample_id, metric, value`) | Flexible but unreadable SQL, 4× the rows, and no type safety; the metric set is known |
| Rollup/aggregate tables (1 min, 1 h) | Removes query-time work that is already cheap (720 rows for 1 h at the default, 3600 at 1 s); adds a second write path, backfill logic, and prune rules for no measurable gain at this scale |
| Storing cumulative counters and deriving rates in SQL | Duplicates the rate logic in two languages and makes gaps/resets unrepresentable per row |
| `DATETIME` text columns | String comparison cost, timezone ambiguity, no arithmetic without `strftime` |
| `REAL` Unix seconds | Floating-point timestamps drift and duplicate at ms precision |
| ORM (SQLAlchemy) + Alembic | Hides exactly the SQL the report needs to show; adds two dependencies and a configuration layer for 3 tables |
| Separate `metrics_meta` table per sample | The availability reason is per-run/per-transition, not per-row; it would multiply storage for information the health endpoint already provides |
| Storing `mem_percent` | Violates the single-source-of-truth rule (specification §7); two numbers must never be able to disagree |
| A `host_id` column in `samples` (multi-host, v2 Phase 10) | Changes the primary key and every query, index and migration; one file per host gives the same isolation with none of that (§12) |

## 12. Multiple hosts (v2 Phase 10)

The schema above is unchanged. Each host has its **own database file** with exactly this schema:

| File | Contents |
|---|---|
| `storage.path` (default `data/resmon.db`) | Host `local`: this server's own collector, alerts, threshold override |
| `<server.hosts_dir>/<id>.db` | One agent host: its ingested samples, events, collector runs, and two `app_settings` rows: `agent_system` (reported facts) and `thresholds` (reported effective values) |
| `<server.hosts_dir>/registry.db` | The host list (below). Not a monitoring database; never opened by the collector |

```sql
CREATE TABLE IF NOT EXISTS hosts (
    id            TEXT    PRIMARY KEY,          -- ^[a-z0-9][a-z0-9-]{0,31}$, never 'local'
    name          TEXT    NOT NULL,             -- display name, 1-64 printable characters
    token_hash    TEXT    NOT NULL UNIQUE,      -- SHA-256 hex of the token; the token is never stored
    created_at_ms INTEGER NOT NULL,
    last_seen_ms  INTEGER,                      -- last accepted batch
    db_file       TEXT    NOT NULL              -- file name inside hosts_dir
)
```

**Why one file per host.** Because `samples.ts_ms` stays the primary key, the key is effectively `(host, ts_ms)`
and every query in §6 runs unchanged on the chosen file. A busy host cannot hold a write lock over another,
a host can be copied or archived as one file, and single-host installs never create `hosts_dir` at all.

**Ingestion writes** (`repository.ingest_batch`, one transaction per batch):

| Table | Match key | On replay |
|---|---|---|
| `samples` | `ts_ms` | Counted as a duplicate; the stored row is not changed |
| `anomaly_events` | `(rule, metric, started_at_ms)` | Open rows take the newer peak, severity, count and end; closed rows are final. A new open episode closes an older open one for the same `(rule, metric)` with `shutdown_unknown`, so `uq_events_open` holds |
| `collector_runs` | `started_at_ms` | Inserted once; an open run is closed when the agent reports its end |
| `app_settings` | `key` | Replaced (`agent_system`, `thresholds`) |

**Retention.** Ingestion prunes a host database with the server's `storage.retention_days` at most once per
`storage.prune_interval_s` per host. **Removal** renames `<id>.db` (and `-wal`/`-shm`) to
`<id>.db.removed-<UTC stamp>`; deleting it is a manual step.
