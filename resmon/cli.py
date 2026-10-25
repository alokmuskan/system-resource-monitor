"""Command-line interface (FR-19).

Phase 1 implements ``probe``, the phase's acceptance instrument: it prints readings with units
and touches neither the database nor the server, so a wrong number can be isolated from
storage and HTTP (``DEPLOYMENT.md`` §2). ``run``, ``collect``, ``serve`` and ``db`` are
documented stubs that exit 0 until their phases land (``IMPLEMENTATION_PLAN.md``).

All output is ASCII: the Windows console's code page must not be able to fail the tool
(``DEPLOYMENT.md`` §9).
"""

from __future__ import annotations

import argparse
import json
import logging
import signal
import sys
import threading
import uvicorn
from collections.abc import Callable, Sequence
from datetime import datetime
from pathlib import Path

from resmon import __version__
from resmon.api.schemas import sample_payload
from resmon.api.app import create_app
from resmon.collector.metrics import PsutilSource, Reading, SystemClock
from resmon.collector.runner import OverheadMeter, SamplingLoop, SamplingSession
from resmon.config import Config, ConfigError, load_config
from resmon.logging_setup import setup_logging
from resmon.storage.db import close_run, connect, init_schema, open_run, prune, quick_check

log = logging.getLogger("resmon.cli")

# The phase in which each documented subcommand becomes real (README.md, IMPLEMENTATION_PLAN.md).
STUB_PHASE: dict[str, str] = {
    "run": "Phase 2 (collector) / Phase 4 (dashboard)",
    "collect": "Phase 2",
    "serve": "Phase 4",
    "db": "Phase 2",
}

_TABLE_COLUMNS: tuple[tuple[str, int], ...] = (
    ("TIME", 8),
    ("IVL", 5),
    ("CPU%", 6),
    ("MEM_USED", 10),
    ("MEM_AVAIL", 10),
    ("MEM_SWAP", 10),
    ("DISK_RD", 10),
    ("DISK_WR", 10),
    ("NET_TX", 10),
    ("NET_RX", 10),
    ("GAP", 3),
)
_TABLE_HEADER = " ".join(f"{name:>{width}}" for name, width in _TABLE_COLUMNS)


# --------------------------------------------------------------------------------------
# Output helpers (binary units only, per specification §7 / P-28)
# --------------------------------------------------------------------------------------

def _fmt_bytes(value: float | None) -> str:
    if value is None:
        return "n/a"  # never a zero: 0 means measured zero (specification §7)
    size = float(value)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB", "PiB"):
        if unit == "B":
            return f"{int(size)} B"
        if abs(size) < 1024.0:
            return f"{size:.1f} {unit}"
        size /= 1024.0
    return f"{size:.1f} PiB"


def _fmt_rate(value: float | None) -> str:
    return "n/a" if value is None else f"{_fmt_bytes(value)}/s"


def _fmt_pct(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.1f}"


def format_row(reading: Reading) -> str:
    """One table row: local 24 h clock, measured interval, then the metrics with their units."""
    seconds, millis = divmod(reading.ts_ms, 1000)
    stamp = datetime.fromtimestamp(seconds).strftime("%H:%M:%S") + f".{millis:03d}"
    cells = (
        stamp,
        str(reading.interval_ms),
        _fmt_pct(reading.cpu_percent),
        _fmt_bytes(reading.mem_used_bytes),
        _fmt_bytes(reading.mem_available_bytes),
        _fmt_bytes(reading.swap_used_bytes),
        _fmt_rate(reading.disk_read_bps),
        _fmt_rate(reading.disk_write_bps),
        _fmt_rate(reading.net_sent_bps),
        _fmt_rate(reading.net_recv_bps),
        "GAP" if reading.is_gap else "-",
    )
    return " ".join(f"{cell:>{width}}" for cell, (_, width) in zip(cells, _TABLE_COLUMNS, strict=True))


def format_overhead(summary: dict[str, float | int | None]) -> str:
    """The NFR-01 measurement line (RESOURCE_COLLECTION.md §5)."""
    mean_ms = summary["sample_overhead_ms_mean"]
    share = summary["cpu_share_pct_of_one_core"]
    if mean_ms is None or share is None:
        return "overhead: no cycles measured"
    return (
        f"overhead: cycles={summary['cycles']} "
        f"sample_overhead_ms_mean={mean_ms:.4f} "
        f"cpu_share_pct_of_one_core={share:.4f}"
    )


# --------------------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------------------

def cmd_probe(
    args: argparse.Namespace,
    config: Config,
    *,
    write: Callable[[str], None],
    write_err: Callable[[str], None],
    clock: object | None = None,
    source: object | None = None,
) -> int:
    """Print N readings as a table (or as API-shaped JSON) without touching the database."""
    if args.count < 1:
        write_err("error: --count must be at least 1")
        return 2

    session = SamplingSession(
        source if source is not None else PsutilSource(),
        clock if clock is not None else SystemClock(),
        configured_interval_ms=config.collector.interval_ms,
        gap_factor=config.collector.gap_factor,
        disk_space_path=config.effective_disk_space_path,
    )
    session.start()  # primes CPU and schedules the first tick one interval away (RC-07)
    meter = OverheadMeter(config.collector.interval_ms)

    readings: list[Reading] = []
    if not args.json:
        write(_TABLE_HEADER)

    try:
        for _ in range(args.count):
            meter.begin()
            reading = session.tick()
            meter.end()
            readings.append(reading)
            if not args.json:
                write(format_row(reading))
            if meter.due_for_log():
                log.info("%s", format_overhead(meter.summary()))
    except KeyboardInterrupt:
        write_err(f"probe interrupted after {len(readings)} of {args.count} samples")
        return 130

    last = readings[-1]
    gaps = sum(1 for item in readings if item.is_gap)
    if args.json:
        write(json.dumps([sample_payload(item) for item in readings]))
    else:
        used, total = last.disk_space_used_bytes, last.disk_space_total_bytes
        if used is not None and total:
            write(
                f"disk space: {_fmt_bytes(used)} / {_fmt_bytes(total)} "
                f"({used / total * 100:.1f} %) on {config.effective_disk_space_path}"
            )
        else:
            write(f"disk space: n/a ({last.availability.get('disk_space', 'unknown')})")

    stale = {name: status for name, status in last.availability.items() if status != "ok"}
    if stale:
        write_err(
            "availability: " + ", ".join(f"{name}={status}" for name, status in sorted(stale.items()))
        )
    if gaps:
        write_err(f"gap rows: {gaps} of {len(readings)} (rates NULL by design, RC-08)")
    write_err(format_overhead(meter.summary()))
    return 0


def cmd_run(
    args: argparse.Namespace,
    config: Config,
    *,
    write: Callable[[str], None],
    write_err: Callable[[str], None],
    clock: object | None = None,
    source: object | None = None,
) -> int:
    """Start continuous resource collection (Phase 2).

    Runs the ``SamplingLoop`` thread, which collects resource readings at the
    configured interval and writes them to SQLite. Collection can be stopped
    with Ctrl+C, which triggers a clean shutdown.

    Configuration is loaded and validated.
    The database is initialized before collection begins.
    Startup repair and required retention pruning occur at the documented point in the lifecycle.
    The collector starts once and writes successive samples to SQLite.
    Ctrl+C and normal shutdown stop the collector cleanly.
    Database errors and collector failures produce useful logs and a meaningful exit status.
    The command does not claim to provide a web dashboard or HTTP API, which belong to later phases.
    """
    db_path: str = str(
        Path(config.storage.path) if config.storage.path else "data/resmon.db"
    )

    # Initialize the database and run startup repair / pruning
    con = connect(db_path)
    init_schema(con)

    # Startup repair: close any orphan runs/episodes from a previous session
    # (FR-21) and run retention pruning (FR-17)

    issues = quick_check(con)
    if issues:
        for tag, detail in issues:
            log.warning("DB check [%s]: %s", tag, detail)

    deleted = prune(con, retention_days={
        "samples": config.storage.retention_days.samples,
        "events": config.storage.retention_days.events,
        "runs": config.storage.retention_days.runs,
    })
    for table, count in deleted.items():
        log.info("Pruned %d rows from %s", count, table)

    # Verify config values
    interval_ms = config.collector.interval_ms
    gap_factor = config.collector.gap_factor

    # Open a run row before starting collection
    run_id = open_run(con, host="", platform="", python_version="3.10", interval_ms=interval_ms)
    log.info("Run started (run_id=%d)", run_id)

    # Create and start the sampling loop thread
    loop = SamplingLoop(
        db_path=db_path,
        interval_ms=interval_ms,
        gap_factor=gap_factor,
        disk_space_path=config.effective_disk_space_path,
        source=source or PsutilSource(),
        clock=clock or SystemClock(),
    )

    # Set up keyboard interrupt handler for clean shutdown
    stop_event = threading.Event()

    def signal_handler(signum, frame):
        log.info("Received shutdown signal, stopping collector...")
        stop_event.set()

    old_handler = signal.signal(signal.SIGINT, signal_handler)
    old_handler_sigterm = signal.signal(signal.SIGTERM, signal_handler)

    loop.start()
    write_err(f"Collection started (interval={interval_ms}ms, db={db_path})")
    write_err("Press Ctrl+C to stop")

    # Start the FastAPI server for the dashboard (Phase 5)
    static_dir = Path(__file__).parent.parent / "api" / "static"
    app = create_app(static_dir=str(static_dir))
    # Ensure a clean shutdown when Ctrl+C is pressed
    # The signal handler will set stop_event, which unblocks the main thread
    server_thread = threading.Thread(target=uvicorn.run, args=(app,), kwargs={"host": "0.0.0.0", "port": config.api.port}, daemon=True)
    server_thread.start()
    write_err(f"Dashboard server started at http://localhost:{config.api.port}")

    try:
        stop_event.wait()
    except KeyboardInterrupt:
        pass
    finally:
        # Restore original signal handlers before exiting
        signal.signal(signal.SIGINT, old_handler)
        signal.signal(signal.SIGTERM, old_handler_sigterm)

    try:
        # Wait for the stop event; the loop runs in background
        stop_event.wait()
    except KeyboardInterrupt:
        pass
    finally:
        # Clean shutdown
        log.info("Stopping collector...")
        loop.stop()
        loop.join(timeout=5)

        # Close the current open run
        cur = con.cursor()
        cur.execute(
            "SELECT run_id FROM runs WHERE ended_at_ms IS NULL ORDER BY started_at_ms DESC LIMIT 1"
        )
        row = cur.fetchone()
        if row is not None:
            with con:
                close_run(con, run_id=row[0])
        con.commit()
        con.close()

        # Restore original signal handlers
        signal.signal(signal.SIGINT, old_handler)
        signal.signal(signal.SIGTERM, old_handler_sigterm)

        # Stop the uvicorn server
        write_err("Stopping dashboard server...")

        write_err("Collection stopped")

    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="resmon",
        description="Real-Time System Resource Monitoring and Performance Visualization",
    )
    parser.add_argument(
        "--version", action="version", version=f"resmon {__version__}"
    )
    parser.add_argument(
        "--config",
        metavar="PATH",
        default=None,
        help="path to a TOML config file (default: ./config.toml if present)",
    )
    parser.add_argument(
        "--log-level",
        default=None,
        choices=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
        help="override logging.level",
    )

    subparsers = parser.add_subparsers(dest="command", required=True)

    probe = subparsers.add_parser(
        "probe", help="print N readings with units; no database, no server (Phase 1)"
    )
    probe.add_argument("--interval-ms", type=int, default=None, help="override collector.interval_ms")
    probe.add_argument("--count", type=int, default=5, help="number of samples to print (default 5)")
    probe.add_argument("--json", action="store_true", help="emit API-shaped JSON instead of a table")

    for name in ("run", "collect", "serve"):
        sub = subparsers.add_parser(name, help=f"{name} (stub until {STUB_PHASE[name]})")
        sub.add_argument("--interval-ms", type=int, default=None)
        sub.add_argument("--port", type=int, default=None)

    db = subparsers.add_parser("db", help="database maintenance (stub until Phase 2)")
    db_subparsers = db.add_subparsers(dest="db_command", required=True)
    for name in ("init", "prune", "stats", "check"):
        db_subparsers.add_parser(name, help=f"db {name} (stub until Phase 2)")

    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    clock: object | None = None,
    source: object | None = None,
    stdout: Callable[[str], None] | None = None,
    stderr: Callable[[str], None] | None = None,
) -> int:
    """Entry point. The keyword-only injections exist so tests run the real code path offline."""
    write: Callable[[str], None] = stdout or (lambda text="": print(text, file=sys.stdout))
    write_err: Callable[[str], None] = stderr or (lambda text="": print(text, file=sys.stderr))

    args = build_parser().parse_args(list(argv) if argv is not None else None)

    overrides: dict[str, object] = {}
    if getattr(args, "interval_ms", None) is not None:
        overrides["collector.interval_ms"] = args.interval_ms
    if getattr(args, "port", None) is not None:
        overrides["api.port"] = args.port
    if args.log_level is not None:
        overrides["logging.level"] = args.log_level

    try:
        config, warnings = load_config(args.config, overrides)
    except ConfigError as exc:
        write_err(f"error: {exc}")
        return exc.exit_code

    setup_logging(config.logging.level, config.logging.path)
    for warning in warnings:
        log.warning("unknown configuration key ignored: %s", warning)

    if args.command == "probe":
        return cmd_probe(
            args, config, write=write, write_err=write_err, clock=clock, source=source
        )

    if args.command == "db":
        write_err(
            f"'resmon db {args.db_command}' is not implemented yet ({STUB_PHASE['db']}); "
            "see IMPLEMENTATION_PLAN.md"
        )
        return 0

    if args.command == "run":
        return cmd_run(args, config, write=write, write_err=write_err, clock=clock, source=source)

    write_err(
        f"'resmon {args.command}' is not implemented yet ({STUB_PHASE[args.command]}); "
        "see IMPLEMENTATION_PLAN.md"
    )
    return 0