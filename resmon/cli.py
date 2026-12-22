"""Command-line interface (FR-19, DEPLOYMENT.md §4).

=================  ===========================================================================
``probe``          print readings with units; touches neither the database nor the server
``run``            collector thread + dashboard/API server in one process (the default mode)
``collect``        collector only, no HTTP
``serve``          dashboard/API over an existing database, no collector
``db``             ``init`` / ``stats`` / ``prune`` / ``check`` maintenance commands
=================  ===========================================================================

All output is ASCII: the Windows console's code page must not be able to fail the tool
(``DEPLOYMENT.md`` §9).
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path

from resmon import __version__
from resmon.alerts import AlertDispatcher, AlertService
from resmon.api.schemas import sample_payload
from resmon.collector.breakdowns import BreakdownMonitor
from resmon.collector.container import ContainerState, build_source
from resmon.collector.metrics import Reading, SystemClock
from resmon.collector.processes import ProcessMonitor
from resmon.collector.runner import (
    CollectorStatus,
    OverheadMeter,
    SamplingLoop,
    SamplingSession,
)
from resmon.config import Config, ConfigError, load_config_with_sources
from resmon.logging_setup import setup_logging
from resmon.thresholds import ThresholdManager

log = logging.getLogger("resmon.cli")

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
    if abs(size) < 1024.0:
        return f"{int(size)} B"
    for unit in ("KiB", "MiB", "GiB", "TiB"):
        size /= 1024.0
        if abs(size) < 1024.0:
            return f"{size:.1f} {unit}"
    return f"{size / 1024.0:.1f} PiB"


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
        _container_source(config, source, write_err)[0],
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


def _start_processes(config: Config, write_err: Callable[[str], None]) -> ProcessMonitor | None:
    """OE-01 is opt-in (``--processes`` / ``api.expose_processes``): process names are visible
    to anyone who can reach the API."""
    if not config.api.expose_processes:
        return None
    monitor = ProcessMonitor()
    monitor.start()
    write_err(f"process monitor on (top processes every {monitor.refresh_s:.0f} s, "
              f"backend {type(monitor.sampler.table).__name__})")
    return monitor


def _container_source(config: Config, source: object | None,
                      write_err: Callable[[str], None]) -> tuple[object, ContainerState]:
    """v2 Phase 9: the real source, wrapped for cgroup limits when they apply."""
    if source is not None:  # an injected (test) source is used as is
        return source, ContainerState(mode=config.collector.container_mode,
                                      reason="custom source")
    wrapped, state = build_source(config)
    if state.detected:
        cpu = f"{state.cpu_quota_cores:g} CPU" if state.cpu_source == "cgroup" else "host CPU"
        memory = (_fmt_bytes(state.memory_limit_bytes) if state.memory_source == "cgroup"
                  else "host memory")
        write_err(f"container limits: {cpu}, {memory} (cgroup v{state.cgroup_version}); "
                  "CPU and memory are shown against them")
    return wrapped, state


def _start_collector(config: Config, *, source: object | None, clock: object | None,
                     write_err: Callable[[str], None], max_ticks: int | None = None,
                     processes: ProcessMonitor | None = None,
                     alerts: AlertService | None = None,
                     thresholds: ThresholdManager | None = None) -> SamplingLoop | int:
    container = _container_source(config, source, write_err)
    loop = SamplingLoop(config, source=container[0], clock=clock, max_ticks=max_ticks,  # type: ignore[arg-type]
                        processes=processes, alerts=alerts, thresholds=thresholds)
    loop.container = container[1]  # type: ignore[attr-defined]
    loop.start()
    loop.ready.wait(timeout=30)
    if loop.error is not None:
        write_err(f"error: collector failed to start: {loop.error}")
        loop.join(timeout=5)
        return getattr(loop.error, "exit_code", 1)
    write_err(
        f"collector running: interval={config.collector.interval_ms} ms, "
        f"db={config.storage.path}, run_id={loop.status.run_id}"
    )
    return loop


def _stop_collector(loop: SamplingLoop, write_err: Callable[[str], None]) -> int:
    loop.stop()
    loop.join(timeout=15)
    written = loop.status.samples_written
    write_err(f"collector stopped: {written} samples written this run")
    return 1 if loop.error is not None else 0


def _serve(config: Config, collector: CollectorStatus | None,
           write_err: Callable[[str], None], processes: ProcessMonitor | None = None,
           alerts: AlertService | None = None,
           thresholds: ThresholdManager | None = None,
           breakdowns: BreakdownMonitor | None = None,
           container: ContainerState | None = None) -> int:
    """Run Uvicorn in the main thread; it owns SIGINT/SIGTERM and returns on Ctrl+C."""
    import uvicorn

    from resmon.api.app import create_app
    from resmon.api.auth import AuthConfigError

    try:
        app = create_app(config, collector=collector, processes=processes, alerts=alerts,
                         thresholds=thresholds, breakdowns=breakdowns, container=container)
    except AuthConfigError as exc:
        write_err(f"error: {exc}")
        return exc.exit_code
    host, port = config.api.host, config.api.port
    shown = "127.0.0.1" if host in ("0.0.0.0", "::") else host
    write_err(f"dashboard: http://{shown}:{port}/   (Ctrl+C to stop)")
    if host not in ("127.0.0.1", "localhost", "::1") and not app.state.auth.enabled:
        write_err("warning: the API has no authentication and is reachable from the network")
    server = uvicorn.Server(uvicorn.Config(app, host=host, port=port, log_level="warning",
                                           access_log=False))
    try:
        server.run()
    except SystemExit as exc:  # uvicorn exits when the port cannot be bound
        write_err(f"error: web server could not start on {host}:{port}")
        return int(exc.code or 1)
    return 0 if server.started else 1


def cmd_run(args: argparse.Namespace, config: Config, *, write_err: Callable[[str], None],
            clock: object | None = None, source: object | None = None,
            sources: dict[str, str] | None = None) -> int:
    """Collector thread + dashboard server in one process (DEPLOYMENT.md §4.1)."""
    alerts = AlertService(config)
    dispatcher = AlertDispatcher(alerts) if config.alerts.enabled else None
    thresholds = ThresholdManager(config, sources=sources)
    processes = _start_processes(config, write_err)
    loop = _start_collector(config, source=source, clock=clock, write_err=write_err,
                            processes=processes, alerts=alerts, thresholds=thresholds)
    if isinstance(loop, int):
        if processes is not None:
            processes.stop()
        return loop
    if dispatcher is not None:
        dispatcher.start()
    # Live per-volume / per-adapter views (v2 Phase 5): own threads, so a slow mount never
    # delays a sample. Only `run` has them; `serve` may show a database from another machine.
    breakdowns = BreakdownMonitor(interval_ms=config.collector.interval_ms,
                                  gap_factor=config.collector.gap_factor)
    breakdowns.start()
    try:
        server_rc = _serve(config, loop.status, write_err, processes, alerts=alerts,
                           thresholds=thresholds, breakdowns=breakdowns,
                           container=getattr(loop, "container", None))
    finally:
        breakdowns.stop()
        collector_rc = _stop_collector(loop, write_err)
        if dispatcher is not None:
            dispatcher.stop()
            dispatcher.join(timeout=10)
        if processes is not None:
            processes.stop()
    return server_rc or collector_rc


def cmd_collect(args: argparse.Namespace, config: Config, *, write_err: Callable[[str], None],
                clock: object | None = None, source: object | None = None) -> int:
    """Collector only, no HTTP (DEPLOYMENT.md §4.2). Stops on Ctrl+C or after --count samples."""
    alerts = AlertService(config)
    dispatcher = AlertDispatcher(alerts) if config.alerts.enabled else None
    processes = _start_processes(config, write_err)
    loop = _start_collector(config, source=source, clock=clock, write_err=write_err,
                            max_ticks=getattr(args, "count", None), processes=processes,
                            alerts=alerts)
    if isinstance(loop, int):
        if processes is not None:
            processes.stop()
        return loop
    if dispatcher is not None:
        dispatcher.start()
    try:
        write_err("press Ctrl+C to stop")
        try:
            while loop.is_alive():
                loop.join(timeout=0.5)
        except KeyboardInterrupt:
            write_err("stopping...")
        return _stop_collector(loop, write_err)
    finally:
        if dispatcher is not None:
            dispatcher.stop()
            dispatcher.join(timeout=10)
        if processes is not None:
            processes.stop()


def cmd_serve(args: argparse.Namespace, config: Config, *,
              write_err: Callable[[str], None],
              sources: dict[str, str] | None = None) -> int:
    """Dashboard over an existing database, no collector (DEPLOYMENT.md §4.3)."""
    if not Path(config.storage.path).is_file():
        write_err(f"warning: {config.storage.path} does not exist yet; "
                  "run 'resmon run' or 'resmon collect' to record data")
    thresholds = ThresholdManager(config, sources=sources)
    processes = _start_processes(config, write_err)
    try:
        return _serve(config, None, write_err, processes, thresholds=thresholds)
    finally:
        if processes is not None:
            processes.stop()


# --------------------------------------------------------------------------------------
# resmon db ...
# --------------------------------------------------------------------------------------


def _fmt_ts(ts_ms: int | None) -> str:
    if ts_ms is None:
        return "-"
    return datetime.fromtimestamp(ts_ms / 1000).strftime("%Y-%m-%d %H:%M:%S")


def cmd_db(args: argparse.Namespace, config: Config, *, write: Callable[[str], None],
           write_err: Callable[[str], None]) -> int:
    import os
    import sqlite3
    import statistics
    import time

    from resmon.anomaly.detector import METRICS, metric_values
    from resmon.storage import repository
    from resmon.storage.db import SCHEMA_VERSION, connect, journal_mode, quick_check

    db_path = config.storage.path
    if args.db_command != "init" and not Path(db_path).is_file():
        write_err(f"error: database not found: {db_path} (run 'resmon db init')")
        return 1
    try:
        con = connect(db_path)
    except sqlite3.Error as exc:
        write_err(f"error: cannot open {db_path}: {exc}")
        return 1
    try:
        if args.db_command == "init":
            write(f"schema version {SCHEMA_VERSION} ready at {db_path}")
            return 0

        if args.db_command == "check":
            issues = quick_check(con)
            mode = journal_mode(con)
            if mode != "wal":
                issues.append(("journal_mode", f"journal_mode is {mode}, expected wal"))
            try:
                with con:
                    con.execute("CREATE TEMP TABLE _write_test (x INTEGER)")
                    con.execute("DROP TABLE _write_test")
            except sqlite3.Error as exc:
                issues.append(("write_test", str(exc)))
            for tag, detail in issues:
                write(f"FAIL {tag}: {detail}")
            if not issues:
                write(f"ok: quick_check passed, schema v{SCHEMA_VERSION}, journal_mode={mode}, "
                      "write test passed")
            return 1 if issues else 0

        if args.db_command == "export":
            return _db_export(args, db_path, write=write, write_err=write_err)

        if args.db_command == "prune":
            retention = config.storage.retention_days
            result = repository.prune(
                con, samples_days=retention.samples, events_days=retention.events,
                runs_days=retention.runs, now_ms=int(time.time() * 1000), dry_run=args.dry_run,
            )
            verb = "would delete" if args.dry_run else "deleted"
            write(f"{verb}: samples={result['samples']} events={result['events']} "
                  f"runs={result['runs']}")
            if args.vacuum and not args.dry_run:
                write("vacuuming (stop the collector first; needs free space ~ DB size)...")
                con.execute("VACUUM")
                write("vacuum complete")
            return 0

        # stats
        counts = repository.table_counts(con)
        size = os.path.getsize(db_path)
        write(f"database      {db_path} ({_fmt_bytes(size)})")
        write(f"samples       {counts['samples']} rows, {counts['gap_rows']} gap rows")
        write(f"range         {_fmt_ts(counts['oldest_ts_ms'])} -> {_fmt_ts(counts['newest_ts_ms'])}")
        write(f"events        {counts['events']} ({counts['open_events']} open)")
        write(f"runs          {counts['runs']}")
        rows = repository.recent_metric_rows(con, config.anomaly.zscore.window)
        write(f"baseline over the last {len(rows)} samples (z-score window "
              f"{config.anomaly.zscore.window}, needs {config.anomaly.zscore.min_samples}):")
        for metric in METRICS:
            values = [v for v in (metric_values(r)[metric] for r in rows) if v is not None]
            if len(values) < 2:
                write(f"  {metric:<11} n={len(values)}")
                continue
            mean, sd = statistics.fmean(values), statistics.pstdev(values)
            if metric in ("cpu", "memory"):
                write(f"  {metric:<11} n={len(values):<4} mean={mean:6.1f} %   sd={sd:6.2f} "
                      f"max={max(values):6.1f} %")
            else:
                write(f"  {metric:<11} n={len(values):<4} mean={_fmt_rate(mean):>12} "
                      f"sd={_fmt_rate(sd):>12} max={_fmt_rate(max(values)):>12}")
        return 0
    finally:
        con.close()


def _db_export(args: argparse.Namespace, db_path: str, *, write: Callable[[str], None],
               write_err: Callable[[str], None]) -> int:
    """OE-02: stream a bounded range to a file (or stdout with ``-o -``)."""
    import time

    from resmon import export
    from resmon.storage.db import connect_readonly

    now = int(time.time() * 1000)
    try:
        if args.last:
            from_ms, to_ms = export.parse_time(f"-{args.last}", now_ms=now), now
        else:
            from_ms = None if args.from_ is None else export.parse_time(args.from_, now_ms=now)
            to_ms = now if args.to is None else export.parse_time(args.to, now_ms=now)
        export.validate(from_ms, to_ms, fmt=args.format, layout=args.layout,
                        dataset=args.dataset)
    except export.ExportError as exc:
        write_err(f"error: {exc}")
        return 2
    assert from_ms is not None and to_ms is not None

    con = connect_readonly(db_path)
    try:
        chunks = export.stream(con, from_ms=from_ms, to_ms=to_ms, fmt=args.format,
                               layout=args.layout, dataset=args.dataset)
        if args.output == "-":
            for chunk in chunks:
                sys.stdout.write(chunk)
            return 0
        path = Path(args.output or export.filename(from_ms, to_ms, fmt=args.format,
                                                   dataset=args.dataset))
        size = 0
        with path.open("w", encoding="utf-8", newline="") as handle:
            for chunk in chunks:
                handle.write(chunk)
                size += len(chunk)
    finally:
        con.close()
    write(f"exported {args.dataset} {_fmt_ts(from_ms)} -> {_fmt_ts(to_ms)} "
          f"({args.format}, {args.layout if args.dataset == 'samples' else 'events'}) "
          f"to {path} ({_fmt_bytes(size)})")
    return 0


def cmd_report(args: argparse.Namespace, config: Config, *, write_err: Callable[[str], None],
               clock: object | None = None) -> int:
    """v2 Phase 6: standalone HTML report from a read-only database.

    Exit codes: 0 ok; 1 storage unavailable or delivery failed (the file is still written);
    2 invalid range. HTML goes to stdout unless ``--out`` is given; messages go to stderr.
    """
    import time

    from resmon import export, report
    from resmon.alerts import AlertError, AlertService
    from resmon.storage.db import StorageUnavailable, connect_readonly

    wall_ms = getattr(clock, "wall_ms", None)
    now = int(wall_ms()) if callable(wall_ms) else int(time.time() * 1000)
    try:
        if args.last:
            from_ms: int | None = export.parse_time(f"-{args.last}", now_ms=now)
            to_ms: int | None = now
        elif args.from_ is not None or args.to is not None:
            from_ms = None if args.from_ is None else export.parse_time(args.from_, now_ms=now)
            to_ms = None if args.to is None else export.parse_time(args.to, now_ms=now)
        else:
            from_ms, to_ms = now - report.WINDOWS_MS[report.DEFAULT_WINDOW], now
        start, end = report.resolve_range(window=None, from_ms=from_ms, to_ms=to_ms,
                                          now_ms=now)
    except (export.ExportError, report.ReportError) as exc:
        write_err(f"error: {exc}")
        return 2

    try:
        con = connect_readonly(config.storage.path)
    except StorageUnavailable as exc:
        write_err(f"error: {exc}")
        return 1
    try:
        inputs = report.owner_inputs(con, config, from_ms=start, to_ms=end, now_ms=now)
        document = report.build(con, inputs)
        text = report.summary_text(con, inputs)
    finally:
        con.close()

    name = report.filename(start, end)
    if args.out:
        Path(args.out).write_text(document, encoding="ascii", newline="\n")
        write_err(f"report {_fmt_ts(start)} -> {_fmt_ts(end)} written to {args.out} "
                  f"({_fmt_bytes(len(document))})")
    else:
        sys.stdout.write(document)
        sys.stdout.flush()

    if args.deliver:
        try:
            AlertService(config).send_report(
                args.deliver, subject=f"resmon report {_fmt_ts(start)} - {_fmt_ts(end)}",
                text=text, html_doc=document, filename=name, from_ms=start, to_ms=end)
        except AlertError as exc:
            write_err(f"error: report delivery failed: {exc}")
            return 1
        write_err(f"report delivered via {args.deliver}")
    return 0


def cmd_init(args: argparse.Namespace, *, write: Callable[[str], None],
             write_err: Callable[[str], None], clock: object | None = None,
             source: object | None = None, ask: Callable[[str], str] | None = None) -> int:
    """v2 Phase 8: guided ``config.toml`` creation; exit 2 when nothing could be written."""
    from resmon import init_wizard

    def now() -> datetime:
        wall_ms = getattr(clock, "wall_ms", None)
        return datetime.fromtimestamp(wall_ms() / 1000) if callable(wall_ms) else datetime.now()

    return init_wizard.run(
        target=args.init_config or args.config, force=args.force,
        interactive=not args.non_interactive, ask=ask or input, say=write, err=write_err,
        now=now, source=source, clock=clock,
    )


def cmd_watch(args: argparse.Namespace, config: Config, *, write_err: Callable[[str], None],
              clock: object | None = None, sleep: Callable[[float], None] | None = None) -> int:
    """v2 Phase 7: live terminal view of the local database (read-only, no HTTP)."""
    import os
    import time

    from resmon import watch

    if args.refresh_ms < watch.MIN_REFRESH_MS:
        write_err(f"note: --refresh-ms raised to the {watch.MIN_REFRESH_MS} ms minimum")
    wall_ms = getattr(clock, "wall_ms", None)
    now_ms: Callable[[], int] = (wall_ms if callable(wall_ms)
                                 else lambda: int(time.time() * 1000))
    ansi = watch.ansi_supported(sys.stdout)
    return watch.run(
        config, out=sys.stdout, err=write_err, now_ms=now_ms, sleep=sleep or time.sleep,
        refresh_ms=args.refresh_ms, count=1 if args.once else args.count, ansi=ansi,
        color=not watch.color_disabled(args.no_color, os.environ),
    )


def cmd_host(args: argparse.Namespace, config: Config, *, write: Callable[[str], None],
             write_err: Callable[[str], None], clock: object | None = None) -> int:
    """v2 Phase 10: manage agent hosts on this server. The token is printed once, by ``add``.

    Exit codes: 0 ok; 1 storage error; 2 invalid id or name, duplicate, or unknown host.
    """
    import sqlite3

    from resmon.hosts import HostError, HostRegistry, UnknownHost
    from resmon.storage import repository
    from resmon.storage.db import StorageUnavailable, connect_readonly

    now = clock.wall_ms() if clock is not None else SystemClock().wall_ms()  # type: ignore[attr-defined]
    registry = HostRegistry(config.server.hosts_dir, config.storage.path)
    try:
        if args.host_command == "add":
            host, token = registry.add(args.id, args.name, now_ms=now)
            write(f"added host {host.id} ({host.name}); database {host.db_path}")
            write("")
            write(f"  token: {token}")
            write("")
            write("Store this token on the agent now. It is not shown again; to replace it, "
                  "remove and add the host.")
            return 0
        if args.host_command == "remove":
            retired = registry.remove(args.id, now_ms=now)
            write(f"removed host {args.id}; its token no longer works")
            if retired is not None:
                write(f"database kept as {retired}")
            return 0
        write(f"{'ID':<20} {'NAME':<24} {'SAMPLES':>9}  {'NEWEST SAMPLE (UTC)':<20} DATABASE")
        for host in registry.all_hosts():
            samples: int | str = "-"
            newest = "-"
            try:
                con = connect_readonly(host.db_path)
                try:
                    samples = repository.count_samples(con)
                    last = repository.last_sample_ts(con)
                finally:
                    con.close()
                if last is not None:
                    newest = datetime.fromtimestamp(last / 1000, UTC).strftime("%Y-%m-%d %H:%M:%S")
            except (StorageUnavailable, sqlite3.Error):
                samples = "n/a"
            write(f"{host.id:<20} {host.name[:24]:<24} {samples!s:>9}  {newest:<20} {host.db_path}")
        return 0
    except HostError as exc:
        write_err(f"error: {exc}")
        return 2
    except UnknownHost:
        write_err(f"error: unknown host {args.id!r} (see 'resmon host list')")
        return 2
    except (OSError, sqlite3.Error) as exc:
        write_err(f"error: host registry in {config.server.hosts_dir}: {exc}")
        return 1


def cmd_calibrate(args: argparse.Namespace, config: Config, *, write: Callable[[str], None],
                  write_err: Callable[[str], None]) -> int:
    """Suggest thresholds from recorded normal use, with replayed evidence (ANOMALY §9 step 7)."""
    import time

    from resmon import export
    from resmon.calibrate import calibrate, toml_snippet
    from resmon.storage.db import StorageUnavailable, connect_readonly

    now = int(time.time() * 1000)
    try:
        from_ms = export.parse_time(f"-{args.window}", now_ms=now)
    except export.ExportError as exc:
        write_err(f"error: {exc}")
        return 2
    try:
        con = connect_readonly(config.storage.path)
    except StorageUnavailable as exc:
        write_err(f"error: {exc}")
        return 1
    try:
        results, rows = calibrate(con, config, from_ms=from_ms, to_ms=now)
    finally:
        con.close()
    if rows < config.anomaly.zscore.min_samples:
        write_err(f"error: only {rows} samples in the last {args.window}; record at least "
                  f"{config.anomaly.zscore.min_samples} samples of normal use first "
                  "(run 'resmon run' idle for ~30 min)")
        return 1

    def fmt(metric: str, value: float | None) -> str:
        if value is None:
            return "-"
        return f"{value:.1f} %" if metric in ("cpu", "memory") else _fmt_rate(value)

    write(f"calibration over the last {args.window}: {rows} samples (treated as normal use)")
    write(f"{'metric':<11}{'p50':>12}{'p95':>12}{'p99':>12}{'max':>12}"
          f"{'current':>13}{'suggested':>13}  episodes now -> suggested")
    for r in results:
        write(f"{r.metric:<11}{fmt(r.metric, r.p50):>12}{fmt(r.metric, r.p95):>12}"
              f"{fmt(r.metric, r.p99):>12}{fmt(r.metric, r.maximum):>12}"
              f"{fmt(r.metric, r.current):>13}{fmt(r.metric, r.suggested):>13}"
              f"  {r.episodes_current} -> {r.episodes_suggested}")
        if r.note:
            write(f"{'':<11}note: {r.note}")
    snippet = toml_snippet(results)
    if args.write:
        target = Path(args.write)
        if target.exists():
            write_err(f"error: {target} exists; not overwriting. Paste this into it instead:")
            write(snippet)
            return 1
        target.write_text(snippet, encoding="utf-8")
        write(f"wrote {target}; restart resmon to apply")
    else:
        write("\nconfig.toml snippet (use --write config.toml to create the file):\n")
        write(snippet)
    return 0


# --------------------------------------------------------------------------------------
# Parser and entry point
# --------------------------------------------------------------------------------------


def _positive_int(text: str) -> int:
    try:
        number = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a whole number: {text!r}") from None
    if number < 1:
        raise argparse.ArgumentTypeError("must be 1 or more")
    return number


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="resmon",
        description="Real-Time System Resource Monitoring and Performance Visualization",
    )
    parser.add_argument("--version", action="version", version=f"resmon {__version__}")
    parser.add_argument("--config", metavar="PATH", default=None,
                        help="path to a TOML config file (default: ./config.toml if present)")
    parser.add_argument("--log-level", default=None,
                        choices=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
                        help="override logging.level")
    parser.add_argument("--db", metavar="PATH", default=None, help="override storage.path")

    sub = parser.add_subparsers(dest="command", required=True)

    probe = sub.add_parser("probe", help="print N readings with units; no database, no server")
    probe.add_argument("--interval-ms", type=int, default=None,
                       help="override collector.interval_ms")
    probe.add_argument("--count", type=int, default=5, help="number of samples (default 5)")
    probe.add_argument("--json", action="store_true", help="emit API-shaped JSON")

    run = sub.add_parser("run", help="collect samples and serve the dashboard (default mode)")
    collect = sub.add_parser("collect", help="collect and store samples only (no HTTP)")
    collect.add_argument("--count", type=int, default=None, help="stop after N samples")
    serve = sub.add_parser("serve", help="serve the dashboard from an existing database")
    for command in (run, collect, serve):
        command.add_argument("--interval-ms", type=int, default=None,
                             help="override collector.interval_ms")
        command.add_argument("--processes", action="store_true", default=None,
                             help="enable the top-processes panel and event attribution (OE-01)")
    for command in (run, serve):
        command.add_argument("--host", default=None, help="override api.host")
        command.add_argument("--port", type=int, default=None, help="override api.port")

    cal = sub.add_parser("calibrate", help="suggest thresholds from recorded normal use")
    cal.add_argument("--window", default="30m", metavar="SPAN",
                     help="history to treat as normal use, e.g. 30m, 2h, 1d (default 30m)")
    cal.add_argument("--write", metavar="PATH",
                     help="create this config file with the suggestion (never overwrites)")

    rep = sub.add_parser("report", help="write a standalone HTML report (read-only)")
    rep.add_argument("--last", metavar="SPAN", help="report the last SPAN, e.g. 24h, 7d "
                     "(default 24h)")
    rep.add_argument("--from", dest="from_", metavar="TIME",
                     help="start: epoch ms, ISO local time, or -30m / -2h / -1d")
    rep.add_argument("--to", metavar="TIME", help="end (default: now)")
    rep.add_argument("--format", choices=["html"], default="html")
    rep.add_argument("--out", metavar="PATH", help="write to this file (default: stdout)")
    rep.add_argument("--deliver", choices=["webhook", "email"],
                     help="also send through a configured alert channel")

    init = sub.add_parser("init", help="create config.toml with guided prompts")
    init.add_argument("--config", dest="init_config", metavar="PATH", default=None,
                      help="file to write (default: the global --config, else ./config.toml)")
    init.add_argument("--force", action="store_true",
                      help="replace an existing file (a timestamped backup is kept)")
    init.add_argument("--non-interactive", action="store_true",
                      help="use every default without prompting")

    watch_p = sub.add_parser("watch", help="live readings in the terminal (read-only, no server)")
    watch_p.add_argument("--refresh-ms", type=int, default=2000, metavar="MS",
                         help="time between frames (default 2000, minimum 500)")
    frames = watch_p.add_mutually_exclusive_group()
    frames.add_argument("--count", type=_positive_int, metavar="N",
                        help="print N frames, then exit")
    frames.add_argument("--once", action="store_true", help="print one frame and exit")
    watch_p.add_argument("--no-color", action="store_true",
                         help="no colour (NO_COLOR also works); the screen is still cleared")

    host_p = sub.add_parser("host", help="manage agent hosts that send data to this server")
    host_sub = host_p.add_subparsers(dest="host_command", required=True)
    host_add = host_sub.add_parser("add", help="register a host and print its token once")
    host_add.add_argument("id", help="lowercase letters, digits and '-', up to 32 characters")
    host_add.add_argument("--name", help="display name (default: the id)")
    host_sub.add_parser("list", help="every host with sample count and newest sample")
    host_rm = host_sub.add_parser("remove", help="revoke a host's token; its database is kept")
    host_rm.add_argument("id")

    db = sub.add_parser("db", help="database maintenance")
    db_sub = db.add_subparsers(dest="db_command", required=True)
    db_sub.add_parser("init", help="create or migrate the schema")
    db_sub.add_parser("stats", help="row counts, range, size, per-metric baseline")
    db_sub.add_parser("check", help="integrity check, schema version, write test")
    exp = db_sub.add_parser("export", help="export a bounded time range as CSV or JSON")
    exp.add_argument("--from", dest="from_", metavar="TIME",
                     help="start: epoch ms, ISO local time (2026-11-04T10:00), or -30m / -2h / -1d")
    exp.add_argument("--to", metavar="TIME", help="end (default: now)")
    exp.add_argument("--last", metavar="SPAN", help="shortcut for --from -SPAN --to now, e.g. 1h")
    exp.add_argument("--format", choices=["csv", "json"], default="csv")
    exp.add_argument("--layout", choices=["long", "wide"], default="long",
                     help="long: one row per metric (default); wide: one column per metric")
    exp.add_argument("--dataset", choices=["samples", "events"], default="samples")
    exp.add_argument("-o", "--output", metavar="PATH",
                     help="output file (default: named after the range; '-' for stdout)")
    prune = db_sub.add_parser("prune", help="apply retention now")
    prune.add_argument("--dry-run", action="store_true", help="report counts only")
    prune.add_argument("--vacuum", action="store_true", help="reclaim file space afterwards")
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    clock: object | None = None,
    source: object | None = None,
    stdout: Callable[[str], None] | None = None,
    stderr: Callable[[str], None] | None = None,
    sleep: Callable[[float], None] | None = None,
    ask: Callable[[str], str] | None = None,
) -> int:
    """Entry point. The keyword-only injections exist so tests run the real code path offline."""
    write: Callable[[str], None] = stdout or (lambda text="": print(text, file=sys.stdout))
    write_err: Callable[[str], None] = stderr or (
        lambda text="": print(text, file=sys.stderr, flush=True))

    args = build_parser().parse_args(list(argv) if argv is not None else None)

    if args.command == "init":
        # Before loading any config: the target may not exist yet, or may be the file being replaced.
        return cmd_init(args, write=write, write_err=write_err, clock=clock, source=source,
                        ask=ask)

    overrides: dict[str, object] = {
        "collector.interval_ms": getattr(args, "interval_ms", None),
        "api.port": getattr(args, "port", None),
        "api.host": getattr(args, "host", None),
        "storage.path": args.db,
        "logging.level": args.log_level,
        "api.expose_processes": getattr(args, "processes", None),
    }
    try:
        config, warnings, sources = load_config_with_sources(args.config, overrides)
    except ConfigError as exc:
        write_err(f"error: {exc}")
        return exc.exit_code

    setup_logging(config.logging.level, config.logging.path)
    for warning in warnings:
        log.warning("unknown configuration key ignored: %s", warning)

    if args.command == "probe":
        return cmd_probe(args, config, write=write, write_err=write_err, clock=clock,
                         source=source)
    if args.command == "db":
        return cmd_db(args, config, write=write, write_err=write_err)
    if args.command == "host":
        return cmd_host(args, config, write=write, write_err=write_err, clock=clock)
    if args.command == "calibrate":
        return cmd_calibrate(args, config, write=write, write_err=write_err)
    if args.command == "report":
        return cmd_report(args, config, write_err=write_err, clock=clock)
    if args.command == "watch":
        return cmd_watch(args, config, write_err=write_err, clock=clock, sleep=sleep)
    if args.command == "run":
        return cmd_run(args, config, write_err=write_err, clock=clock, source=source,
                       sources=sources)
    if args.command == "collect":
        return cmd_collect(args, config, write_err=write_err, clock=clock, source=source)
    return cmd_serve(args, config, write_err=write_err, sources=sources)
