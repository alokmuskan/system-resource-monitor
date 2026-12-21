"""SQLite connections, schema and migrations (DATABASE_DESIGN.md §3, §4, §9).

Two kinds of connection exist (§4):

* the **write connection**, owned by the collector thread for the process lifetime;
* **read-only connections**, opened per API request with ``file:...?mode=ro`` so an API bug can
  never modify or prune history, and a missing database is an error instead of a new empty file.

Schema version history (``PRAGMA user_version``):

* ``1`` — the early prototype schema (``runs`` / ``episodes`` tables). It never stored an anomaly
  episode and its run rows carried placeholder metadata, so migration drops those two tables and
  keeps ``samples`` (whose columns are compatible).
* ``2`` — the normative schema of DATABASE_DESIGN.md §3 (``samples``, ``anomaly_events``,
  ``collector_runs``), plus the per-row ``availability_text`` JSON used by the live endpoint.
* ``3`` — kernel activity columns on ``samples`` (per-core CPU as one byte per core, 0-100 %;
  context switches/s,
  interrupts/s, soft interrupts/s, system calls/s, process count), added with ``ALTER TABLE``.
  Older rows keep ``NULL`` there, which the API and charts show as "no data", never as 0.
* ``4`` — v2 Phase 2 alert delivery tables (``alert_deliveries`` and ``alert_state``).
  Existing rows stay unchanged; the migration only creates the new tables.
* ``5`` — v2 Phase 3 ``app_settings`` key/value table (saved threshold overrides).
  Existing rows stay unchanged; the migration only creates the new table.
"""

from __future__ import annotations

import logging
import sqlite3
from pathlib import Path

log = logging.getLogger("resmon.storage.db")

SCHEMA_VERSION = 5

# Columns added in v3, as (name, SQL type). Applied with ALTER TABLE when missing.
SAMPLE_COLUMNS_V3: tuple[tuple[str, str], ...] = (
    ("cpu_per_core", "BLOB"),  # one byte per logical CPU, 0-100 %
    ("ctx_switches_ps", "REAL"),
    ("interrupts_ps", "REAL"),
    ("soft_interrupts_ps", "REAL"),
    ("syscalls_ps", "REAL"),
    ("process_count", "INTEGER"),
)

_PRAGMAS = (
    "PRAGMA synchronous = NORMAL",
    "PRAGMA busy_timeout = 5000",
    "PRAGMA foreign_keys = ON",
    "PRAGMA temp_store = MEMORY",
)

_DDL = (
    """
    CREATE TABLE IF NOT EXISTS samples (
        ts_ms                  INTEGER PRIMARY KEY,
        interval_ms            INTEGER NOT NULL,
        cpu_percent            REAL,
        mem_total_bytes        INTEGER,
        mem_used_bytes         INTEGER,
        mem_available_bytes    INTEGER,
        swap_used_bytes        INTEGER,
        disk_read_bps          REAL,
        disk_write_bps         REAL,
        disk_space_used_bytes  INTEGER,
        disk_space_total_bytes INTEGER,
        net_sent_bps           REAL,
        net_recv_bps           REAL,
        is_gap                 INTEGER NOT NULL DEFAULT 0,
        availability_text      TEXT NOT NULL DEFAULT '{}'
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS anomaly_events (
        id              INTEGER PRIMARY KEY AUTOINCREMENT,
        rule            TEXT    NOT NULL CHECK (rule IN ('static_threshold','zscore')),
        metric          TEXT    NOT NULL CHECK (metric IN
                            ('cpu','memory','disk_read','disk_write','net_sent','net_recv')),
        severity        TEXT    NOT NULL CHECK (severity IN ('warning','critical')),
        started_at_ms   INTEGER NOT NULL,
        ended_at_ms     INTEGER,
        peak_value      REAL    NOT NULL DEFAULT 0,
        threshold_value REAL    NOT NULL,
        sample_count    INTEGER NOT NULL DEFAULT 0,
        end_reason      TEXT    CHECK (end_reason IS NULL OR end_reason IN
                            ('cleared','collector_gap','shutdown_unknown','manual')),
        detail          TEXT,
        CHECK (ended_at_ms IS NULL OR ended_at_ms >= started_at_ms)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS collector_runs (
        id                 INTEGER PRIMARY KEY AUTOINCREMENT,
        started_at_ms      INTEGER NOT NULL,
        ended_at_ms        INTEGER,
        host               TEXT    NOT NULL,
        platform           TEXT    NOT NULL,
        python_version     TEXT    NOT NULL,
        psutil_version     TEXT    NOT NULL,
        app_version        TEXT    NOT NULL,
        sample_interval_ms INTEGER NOT NULL,
        exit_reason        TEXT,
        CHECK (ended_at_ms IS NULL OR ended_at_ms >= started_at_ms)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS alert_deliveries (
        id                INTEGER PRIMARY KEY AUTOINCREMENT,
        event_id          INTEGER,
        trigger           TEXT    NOT NULL CHECK (trigger IN ('open','escalated','closed','test')),
        channel           TEXT    NOT NULL CHECK (channel IN ('webhook','email')),
        status            TEXT    NOT NULL CHECK (status IN ('pending','sent','failed','suppressed')),
        attempts          INTEGER NOT NULL DEFAULT 0,
        last_error        TEXT,
        reason            TEXT    CHECK (reason IS NULL OR reason IN ('muted','cooldown')),
        created_at_ms     INTEGER NOT NULL,
        sent_at_ms        INTEGER,
        next_retry_at_ms  INTEGER
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS alert_state (
        id              INTEGER PRIMARY KEY CHECK (id = 1),
        muted_until_ms  INTEGER,
        updated_at_ms   INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS app_settings (
        key           TEXT    PRIMARY KEY,
        value         TEXT    NOT NULL,
        updated_at_ms INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_events_started ON anomaly_events (started_at_ms)",
    "CREATE INDEX IF NOT EXISTS idx_events_metric_ts ON anomaly_events (metric, started_at_ms)",
    (
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_events_open "
        "ON anomaly_events (rule, metric) WHERE ended_at_ms IS NULL"
    ),
    "CREATE INDEX IF NOT EXISTS idx_runs_started ON collector_runs (started_at_ms)",
    (
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_alert_deliveries_event "
        "ON alert_deliveries (event_id, trigger, channel) WHERE event_id IS NOT NULL"
    ),
    (
        "CREATE INDEX IF NOT EXISTS idx_alert_deliveries_due "
        "ON alert_deliveries (status, next_retry_at_ms)"
    ),
    (
        "CREATE INDEX IF NOT EXISTS idx_alert_deliveries_created "
        "ON alert_deliveries (created_at_ms DESC, id DESC)"
    ),
    (
        "CREATE INDEX IF NOT EXISTS idx_alert_deliveries_event "
        "ON alert_deliveries (event_id)"
    ),
)

REQUIRED_TABLES = (
    "samples", "anomaly_events", "collector_runs", "alert_deliveries", "alert_state",
    "app_settings",
)


class StorageUnavailable(Exception):
    """The database is missing, unreadable or not a resmon database (API code 503)."""


def connect(db_path: str | Path) -> sqlite3.Connection:
    """Open the read-write connection, creating the parent directory and schema if needed."""
    path = Path(db_path)
    if str(path) != ":memory:":
        path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path), timeout=5.0)
    if str(path) != ":memory:":
        con.execute("PRAGMA journal_mode = WAL")
    for pragma in _PRAGMAS:
        con.execute(pragma)
    init_schema(con)
    return con


def connect_readonly(db_path: str | Path) -> sqlite3.Connection:
    """Open a read-only connection (§4). Raises :class:`StorageUnavailable` if it cannot."""
    path = Path(db_path)
    if not path.is_file():
        raise StorageUnavailable(f"database not found: {path}")
    uri = path.resolve().as_uri() + "?mode=ro"
    try:
        # FastAPI may run a sync dependency and its endpoint on different threadpool threads.
        # The connection is still used by exactly one request, sequentially, and is read-only,
        # so relaxing the same-thread check is safe here (never for the write connection).
        con = sqlite3.connect(uri, uri=True, timeout=5.0, check_same_thread=False)
        con.execute("PRAGMA busy_timeout = 5000")
        con.execute("PRAGMA query_only = ON")
        version = con.execute("PRAGMA user_version").fetchone()[0]
    except sqlite3.Error as exc:
        raise StorageUnavailable(f"database cannot be opened: {exc}") from exc
    if version != SCHEMA_VERSION:
        con.close()
        raise StorageUnavailable(
            f"schema version {version}, expected {SCHEMA_VERSION}; run 'resmon db init'"
        )
    return con


def _tables(con: sqlite3.Connection) -> set[str]:
    rows = con.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    return {row[0] for row in rows}


def init_schema(con: sqlite3.Connection) -> None:
    """Create or migrate the schema to :data:`SCHEMA_VERSION`. Idempotent."""
    version = con.execute("PRAGMA user_version").fetchone()[0]
    tables = _tables(con)
    if version == SCHEMA_VERSION and all(name in tables for name in REQUIRED_TABLES):
        # Trust the version only if the v5 table, v4 columns and v3 columns are really there (a
        # pre-release build could have written the same version with a different column set).
        columns = {row[1] for row in con.execute("PRAGMA table_info(samples)")}
        delivery_columns = {row[1] for row in con.execute("PRAGMA table_info(alert_deliveries)")}
        if (
            all(name in columns for name, _ in SAMPLE_COLUMNS_V3)
            and "reason" in delivery_columns
        ):
            return

    with con:
        # v1 prototype -> v2: drop the two tables that never held usable data.
        for legacy in ("runs", "episodes"):
            if legacy in tables:
                log.warning("migration: dropping legacy table %s", legacy)
                con.execute(f"DROP TABLE {legacy}")
        for index in ("ix_samples_ts", "ix_samples_is_gap", "ix_episodes_run_rule",
                      "ix_episodes_metric"):
            con.execute(f"DROP INDEX IF EXISTS {index}")
        if "samples" in tables:
            columns = {row[1] for row in con.execute("PRAGMA table_info(samples)")}
            if "availability_text" not in columns:
                con.execute(
                    "ALTER TABLE samples ADD COLUMN availability_text TEXT NOT NULL DEFAULT '{}'"
                )
        for statement in _DDL:
            con.execute(statement)
        # v2 -> v3: kernel activity columns (a fresh table gets them here too).
        columns = {row[1] for row in con.execute("PRAGMA table_info(samples)")}
        for name, sql_type in SAMPLE_COLUMNS_V3:
            if name not in columns:
                con.execute(f"ALTER TABLE samples ADD COLUMN {name} {sql_type}")
        con.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def quick_check(con: sqlite3.Connection) -> list[tuple[str, str]]:
    """Integrity and schema check. Returns a list of ``(tag, detail)`` problems; empty = healthy."""
    issues: list[tuple[str, str]] = []
    result = con.execute("PRAGMA quick_check").fetchone()[0]
    if result != "ok":
        issues.append(("quick_check", str(result)))
    version = con.execute("PRAGMA user_version").fetchone()[0]
    if version != SCHEMA_VERSION:
        issues.append(("schema_version", f"user_version is {version}, expected {SCHEMA_VERSION}"))
    tables = _tables(con)
    for name in REQUIRED_TABLES:
        if name not in tables:
            issues.append(("missing_table", f"required table '{name}' is missing"))
    if "samples" in tables:
        columns = {row[1] for row in con.execute("PRAGMA table_info(samples)")}
        missing = [name for name, _ in SAMPLE_COLUMNS_V3 if name not in columns]
        if missing:
            issues.append(("missing_column", f"samples lacks {', '.join(missing)}; run 'resmon db init'"))
    return issues


def journal_mode(con: sqlite3.Connection) -> str:
    return str(con.execute("PRAGMA journal_mode").fetchone()[0]).lower()
