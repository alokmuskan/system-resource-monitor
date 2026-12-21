"""``resmon watch``: live readings in a terminal (v2 Phase 7, ROADMAP_V2.md §9).

Reads the newest stored sample from the local SQLite database (read-only) on a fixed refresh; no HTTP server and no
network request. For a remote machine, SSH in and run it there. Escape codes (clear screen, colour) are written only
to a terminal that supports them, so captured or piped output is plain ASCII text.
"""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Callable, Mapping
from datetime import datetime
from typing import Any, TextIO

from resmon.alerts import format_bytes
from resmon.anomaly.detector import static_limits
from resmon.config import Config
from resmon.storage import repository
from resmon.storage.db import StorageUnavailable, connect_readonly
from resmon.thresholds import resolve_anomaly_config, resolve_override

DEFAULT_REFRESH_MS = 2000
MIN_REFRESH_MS = 500
STALE_FACTOR = 3  # same rule as the dashboard: older than 3 x interval is stale
RETRY_DELAY_S = 0.5
EXIT_OK = 0
EXIT_UNAVAILABLE = 2

_CLEAR = "\x1b[H\x1b[2J"
_RESET = "\x1b[0m"
_BOLD = "\x1b[1m"
_DIM = "\x1b[2m"
_RED = "\x1b[31m"
_YELLOW = "\x1b[33m"
_SEVERITY_ORDER = ("critical", "warning")


class WatchError(Exception):
    """The database cannot be watched; the message is shown as is."""


# ------------------------------------------------------------------------------ terminal


def ansi_supported(stream: TextIO) -> bool:
    """True when ``stream`` is a terminal that understands VT escape sequences."""
    isatty = getattr(stream, "isatty", None)
    if not callable(isatty) or not isatty():
        return False
    if os.environ.get("TERM") == "dumb":
        return False
    if os.name != "nt":
        return True
    return _enable_windows_vt()


def _enable_windows_vt() -> bool:
    """Turn on VT processing for the Windows console (Windows 10+); False if it is not possible."""
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        mode = ctypes.c_uint32()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        enable_vt = 0x0004  # ENABLE_VIRTUAL_TERMINAL_PROCESSING
        return bool(mode.value & enable_vt) or bool(
            kernel32.SetConsoleMode(handle, mode.value | enable_vt))
    except (AttributeError, OSError):
        return False


def color_disabled(no_color_flag: bool, environ: Mapping[str, str]) -> bool:
    """``--no-color`` or a non-empty ``NO_COLOR`` environment variable (no-color.org)."""
    return no_color_flag or bool(environ.get("NO_COLOR"))


# ------------------------------------------------------------------------------ formatting


def format_age(ms: int) -> str:
    seconds = max(0, ms) / 1000
    if seconds < 60:
        return f"{seconds:.1f} s"
    whole = int(seconds)
    minutes, sec = divmod(whole, 60)
    if minutes < 60:
        return f"{minutes} min {sec:02d} s"
    hours, minutes = divmod(minutes, 60)
    if hours < 48:
        return f"{hours} h {minutes:02d} min"
    return f"{hours // 24} d {hours % 24} h"


def _pct(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.1f} %"


def _rate(value: float | None) -> str:
    return "n/a" if value is None else f"{format_bytes(value)}/s"


def _bytes(value: float | None) -> str:
    return "n/a" if value is None else format_bytes(value)


def _local(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d %H:%M:%S")


def render_frame(
    sample: Mapping[str, Any],
    open_counts: Mapping[str, int],
    *,
    now_ms: int,
    refresh_ms: int,
    limits: Mapping[str, float],
    db_path: str,
    color: bool,
    footer: bool,
) -> str:
    """One frame as text. Pure: the same inputs always give the same string."""

    def paint(text: str, *codes: str) -> str:
        return f"{''.join(codes)}{text}{_RESET}" if color and codes else text

    def value(text: str, number: float | None, metric: str, width: int = 0) -> str:
        """Pad first, then colour, so escape codes never count towards the column width."""
        text = text.ljust(width)
        over = number is not None and number >= limits[metric]
        return paint(text, _BOLD, _RED) if over else text

    ts = int(sample["ts_ms"])
    age = now_ms - ts
    interval = int(sample.get("interval_ms") or 0)
    stale = interval > 0 and age > STALE_FACTOR * interval
    lines = [
        paint(f"resmon watch  {_local(now_ms)}  refresh {refresh_ms / 1000:g} s", _BOLD),
        paint(f"database {db_path}", _DIM),
        "",
    ]
    sample_line = f"{'Sample':<12}{_local(ts)}  age {format_age(age)}"
    if stale:
        sample_line += "  " + paint(f"STALE: no new sample for {format_age(age)}", _BOLD, _YELLOW)
    lines.append(sample_line)
    if sample.get("is_gap"):
        lines.append(f"{'':<12}" + paint("gap row: collector paused, slept or ticked late; rates n/a",
                                         _YELLOW))

    cpu = sample.get("cpu_percent")
    mem = sample.get("mem_percent")
    lines.append(f"{'CPU':<12}{value(_pct(cpu), cpu, 'cpu')}")
    mem_detail = ""
    if sample.get("mem_total_bytes"):
        mem_detail = (f"  ({_bytes(sample.get('mem_used_bytes'))} of "
                      f"{_bytes(sample.get('mem_total_bytes'))} used)")
    lines.append(f"{'Memory':<12}{value(_pct(mem), mem, 'memory')}{mem_detail}")

    read, write = sample.get("disk_read_bps"), sample.get("disk_write_bps")
    lines.append(f"{'Disk I/O':<12}read {value(_rate(read), read, 'disk_read', 14)}"
                 f"write {value(_rate(write), write, 'disk_write')}")
    space = sample.get("disk_space_percent")
    if space is not None:
        lines.append(f"{'Disk space':<12}{_pct(space)}  ({_bytes(sample.get('disk_space_used_bytes'))}"
                     f" of {_bytes(sample.get('disk_space_total_bytes'))})")
    sent, recv = sample.get("net_sent_bps"), sample.get("net_recv_bps")
    lines.append(f"{'Network':<12}sent {value(_rate(sent), sent, 'net_sent', 14)}"
                 f"recv {value(_rate(recv), recv, 'net_recv')}")

    total = sum(open_counts.values())
    if total:
        parts = [f"{open_counts[s]} {s}" for s in _SEVERITY_ORDER if open_counts.get(s)]
        parts += [f"{n} {s}" for s, n in sorted(open_counts.items())
                  if s not in _SEVERITY_ORDER and n]
        tone = (_BOLD, _RED) if open_counts.get("critical") else (_YELLOW,)
        lines.append(f"{'Anomalies':<12}" + paint(f"{total} open ({', '.join(parts)})", *tone))
    else:
        lines.append(f"{'Anomalies':<12}none open")
    if footer:
        lines += ["", paint("Ctrl+C to stop", _DIM)]
    return "\n".join(lines) + "\n"


# ------------------------------------------------------------------------------ loop


def _effective_limits(con: sqlite3.Connection, config: Config) -> dict[str, float]:
    raw = repository.get_app_setting_json(con, repository.THRESHOLDS_KEY)
    return static_limits(resolve_anomaly_config(config.anomaly,
                                                resolve_override(raw, config.anomaly)))


def run(
    config: Config,
    *,
    out: TextIO,
    err: Callable[[str], None],
    now_ms: Callable[[], int],
    sleep: Callable[[float], None],
    refresh_ms: int = DEFAULT_REFRESH_MS,
    count: int | None = None,
    ansi: bool = False,
    color: bool = False,
    open_db: Callable[[str], sqlite3.Connection] = connect_readonly,
) -> int:
    """Print frames until ``count`` is reached or Ctrl+C. Returns the process exit code."""
    db_path = str(config.storage.path)
    refresh_ms = max(MIN_REFRESH_MS, refresh_ms)
    color = color and ansi

    def attempt(action: Callable[[], Any], what: str) -> Any:
        """Run ``action``; retry once after a short pause for a transient error (locked/busy)."""
        for tries in (1, 2):
            try:
                return action()
            except StorageUnavailable as exc:
                if "not found" in str(exc):
                    raise WatchError(f"{exc}; pass --db PATH, or start the collector with "
                                     "'python -m resmon run'") from None
                if tries == 2:
                    raise WatchError(str(exc)) from None
            except sqlite3.Error as exc:
                if tries == 2:
                    raise WatchError(f"could not {what} {db_path}: {exc}") from None
            sleep(RETRY_DELAY_S)
        raise AssertionError("unreachable")  # pragma: no cover

    con: sqlite3.Connection | None = None
    frames = 0
    try:
        try:
            con = attempt(lambda: open_db(db_path), "open")
            assert con is not None
            limits = attempt(lambda: _effective_limits(con, config), "read")
            while count is None or frames < count:
                sample, counts = attempt(
                    lambda: (repository.latest_sample(con), repository.open_event_counts(con)),
                    "read")
                if sample is None:
                    raise WatchError(f"no samples in {db_path} yet; start the collector with "
                                     "'python -m resmon run' (or 'resmon collect')")
                frame = render_frame(sample, counts, now_ms=now_ms(), refresh_ms=refresh_ms,
                                     limits=limits, db_path=db_path, color=color,
                                     footer=count is None)
                if ansi:
                    out.write(_CLEAR)
                elif frames:
                    out.write("\n")
                out.write(frame)
                out.flush()
                frames += 1
                if count is None or frames < count:
                    sleep(refresh_ms / 1000)
        except WatchError as exc:
            err(f"error: {exc}")
            return EXIT_UNAVAILABLE
    except KeyboardInterrupt:
        if color:
            out.write(_RESET)
        out.write("\n")
        out.flush()
    finally:
        if con is not None:
            con.close()
    return EXIT_OK
