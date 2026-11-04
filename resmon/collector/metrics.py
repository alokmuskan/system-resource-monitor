"""Metric collection: psutil -> Snapshot -> Reading (RESOURCE_COLLECTION.md §2, §4, §7).

This module owns *reading* values: what the OS reports this tick, plus the reason a value is
missing, so that ``NULL`` is never ambiguous. Deriving rates from two snapshots belongs to
``rates.py``; cadence and priming belong to ``runner.py``.

Normative rules implemented here: RC-02 (timestamp after the last read), RC-07 (priming),
RC-10 (a missing metric never fails the tick), RC-11 (unsupported ≠ access_denied ≠ error),
RC-13 (clock and psutil are injectable), plus specification §9 edge case E-19.
"""

from __future__ import annotations

import logging
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Protocol

import psutil

log = logging.getLogger("resmon.collector.metrics")

# The five availability groups named by the API (API_SPECIFICATION.md §3.1).
METRIC_GROUPS: tuple[str, ...] = ("cpu", "memory", "disk_io", "disk_space", "network")

OK = "ok"
UNAVAILABLE = "unavailable"
UNSUPPORTED = "unsupported"
ACCESS_DENIED = "access_denied"
ERROR = "error"


class Clock(Protocol):
    """Injectable time source (RC-13): monotonic for rate arithmetic, wall clock for display."""

    def monotonic_ns(self) -> int: ...

    def wall_ms(self) -> int: ...

    def wait_until(self, deadline_ns: int) -> None: ...


class SystemClock:
    """The real clock. Rates must never use the wall clock (RC-05)."""

    def monotonic_ns(self) -> int:
        return time.monotonic_ns()

    def wall_ms(self) -> int:
        # Truncated, not rounded (RC-02).
        return int(time.time() * 1000)

    def wait_until(self, deadline_ns: int) -> None:
        remaining_ns = deadline_ns - time.monotonic_ns()
        if remaining_ns > 0:
            time.sleep(remaining_ns / 1e9)


@dataclass(frozen=True)
class Snapshot:
    """One tick's raw readings: state values and cumulative counters — no rates.

    Cumulative counters (``*_bytes``) are raw values since boot; turning them into bytes/s
    requires a previous snapshot and a monotonic elapsed time, which is ``rates.py``'s job.
    """

    ts_ms: int
    monotonic_ns: int
    cpu_percent: float | None
    mem_total_bytes: int | None
    mem_used_bytes: int | None
    mem_available_bytes: int | None
    swap_used_bytes: int | None
    disk_read_bytes: int | None
    disk_write_bytes: int | None
    disk_space_used_bytes: int | None
    disk_space_total_bytes: int | None
    net_sent_bytes: int | None
    net_recv_bytes: int | None
    availability: dict[str, str] = field(default_factory=lambda: {g: OK for g in METRIC_GROUPS})
    errors: list[str] = field(default_factory=list)
    # Kernel activity (v1.0): per-core state and cumulative scheduler/interrupt counters.
    cpu_per_core: tuple[float, ...] | None = None
    ctx_switches: int | None = None
    interrupts: int | None = None
    soft_interrupts: int | None = None
    syscalls: int | None = None
    process_count: int | None = None


@dataclass(frozen=True)
class Reading:
    """The single immutable value object between psutil and the rest of the system.

    Field names are contract (RESOURCE_COLLECTION.md §4): the API ``Sample``, ``probe --json``
    and the database columns are all derived from them.
    """

    ts_ms: int
    interval_ms: int
    cpu_percent: float | None
    mem_total_bytes: int | None
    mem_used_bytes: int | None
    mem_available_bytes: int | None
    swap_used_bytes: int | None
    disk_read_bps: float | None
    disk_write_bps: float | None
    disk_space_used_bytes: int | None
    disk_space_total_bytes: int | None
    net_sent_bps: float | None
    net_recv_bps: float | None
    is_gap: bool
    availability: dict[str, str]
    errors: list[str]
    # Kernel activity (v1.0). Defaults keep every older construction site valid.
    cpu_per_core: tuple[float, ...] | None = None
    ctx_switches_ps: float | None = None
    interrupts_ps: float | None = None
    soft_interrupts_ps: float | None = None
    syscalls_ps: float | None = None
    process_count: int | None = None


READING_FIELDS: tuple[str, ...] = tuple(Reading.__dataclass_fields__)


class PsutilSource:
    """Adapter over psutil. Tests replace this object (RC-13); exceptions are left to the caller.

    Each method returns plain Python primitives rather than psutil named tuples, so a fake
    source needs no psutil types at all.
    """

    def prime_cpu(self) -> float:
        psutil.cpu_percent(interval=None, percpu=True)  # per-core keeps its own baseline
        return psutil.cpu_percent(interval=None)

    def cpu_per_core(self) -> tuple[float, ...]:
        return tuple(psutil.cpu_percent(interval=None, percpu=True))

    def kernel_stats(self) -> tuple[int, int, int | None, int | None]:
        """Cumulative context switches, interrupts, soft interrupts, system calls.

        psutil documents ``soft_interrupts`` as always 0 on Windows and ``syscalls`` as always 0
        on Linux: those are "not provided", so they become ``None`` rather than a fake zero.
        """
        stats = psutil.cpu_stats()
        soft = None if sys.platform == "win32" else stats.soft_interrupts
        syscalls = None if sys.platform.startswith("linux") else stats.syscalls
        return stats.ctx_switches, stats.interrupts, soft, syscalls

    def process_count(self) -> int:
        return len(psutil.pids())

    def cpu_percent(self) -> float:
        return psutil.cpu_percent(interval=None)

    def memory(self) -> tuple[int, int, int]:
        memory = psutil.virtual_memory()
        return memory.total, memory.used, memory.available

    def swap_used(self) -> int:
        return psutil.swap_memory().used

    def disk_io(self) -> tuple[int, int] | None:
        counters = psutil.disk_io_counters()
        if counters is None:
            return None
        return counters.read_bytes, counters.write_bytes

    def disk_usage(self, path: str) -> tuple[int, int]:
        usage = psutil.disk_usage(path)
        return usage.used, usage.total

    def net_io(self) -> tuple[int, int] | None:
        counters = psutil.net_io_counters()
        if counters is None:
            return None
        return counters.bytes_sent, counters.bytes_recv


def prime_cpu(source: Any) -> float:
    """RC-07: call ``cpu_percent`` once and discard the value.

    The caller must schedule the first real read one full interval later: an immediate second
    read measures a near-zero window and returns a fabricated ``0.0`` again (verified).
    """
    return source.prime_cpu()


def _record(
    group: str,
    status: str,
    reason: str | None,
    availability: dict[str, str],
    errors: list[str],
    availability_state: dict[str, str],
) -> None:
    """Store a metric group's status and log it only on transition (RC-10).

    ``availability_state`` is owned by the caller (probe / the sampling loop) and persists
    across ticks, which is what makes "log once per run, not once per second" possible.
    """
    availability[group] = status
    if reason is not None:
        errors.append(f"{group}:{reason}")
    previous = availability_state.get(group, OK)
    if status == previous:
        return
    availability_state[group] = status
    if status == OK:
        log.info("%s recovered: %s", group, "ok")
    else:
        log.warning("%s %s%s", group, status, f": {reason}" if reason else "")


def _capture(
    group: str,
    reader: Any,
    availability: dict[str, str],
    errors: list[str],
    availability_state: dict[str, str],
) -> Any | None:
    """Read one metric group, converting any failure into an availability status (RC-10, RC-11)."""
    try:
        value = reader()
    except NotImplementedError:
        _record(group, UNSUPPORTED, "NotImplementedError", availability, errors, availability_state)
        return None
    except FileNotFoundError as exc:
        # The configured disk-space path is gone (external drive unplugged) — RESOURCE §2.4.
        _record(group, UNAVAILABLE, "path_unavailable", availability, errors, availability_state)
        log.debug("path_unavailable: %s", exc)
        return None
    except psutil.AccessDenied:
        _record(group, ACCESS_DENIED, "AccessDenied", availability, errors, availability_state)
        return None
    except (psutil.Error, OSError) as exc:
        _record(group, ERROR, type(exc).__name__, availability, errors, availability_state)
        return None
    except Exception as exc:  # noqa: BLE001 - a monitoring tool must not fail because of one metric
        _record(group, ERROR, type(exc).__name__, availability, errors, availability_state)
        return None

    if value is None:
        # The platform reports no counters at all for this group.
        _record(group, UNAVAILABLE, "no_counters", availability, errors, availability_state)
        return None
    _record(group, OK, None, availability, errors, availability_state)
    return value


def collect(
    source: Any,
    *,
    clock: Clock,
    disk_space_path: str,
    read_disk_space: bool = True,
    disk_space_fallback: tuple[int, int] | None = None,
    availability_state: dict[str, str] | None = None,
) -> Snapshot:
    """Read one tick's values, in the documented order: CPU, memory, disk I/O, disk space, network.

    ``read_disk_space=False`` repeats the last known occupancy (C-03: occupancy is sampled every
    30th tick so that every stored row stays self-contained). ``availability_state`` carries the
    previous statuses so transitions are logged once, not once per second (RC-10).
    """
    state = availability_state if availability_state is not None else {}
    availability: dict[str, str] = {}
    errors: list[str] = []

    cpu_percent = _capture("cpu", source.cpu_percent, availability, errors, state)
    memory = _capture("memory", source.memory, availability, errors, state)
    swap_used = _capture("memory", source.swap_used, availability, errors, state)
    disk_io = _capture("disk_io", source.disk_io, availability, errors, state)

    if read_disk_space:
        disk_space = _capture(
            "disk_space",
            lambda: source.disk_usage(disk_space_path),
            availability,
            errors,
            state,
        )
    else:
        disk_space = disk_space_fallback
        # Status is unchanged by definition: we did not re-read it this tick.
        availability["disk_space"] = state.get("disk_space", UNAVAILABLE if disk_space is None else OK)

    net_io = _capture("network", source.net_io, availability, errors, state)

    # Kernel activity is optional on a source (test doubles may not provide it).
    per_core = kernel = processes = None
    if hasattr(source, "kernel_stats"):
        per_core = _capture("kernel", source.cpu_per_core, availability, errors, state)
        kernel = _capture("kernel", source.kernel_stats, availability, errors, state)
        processes = _capture("kernel", source.process_count, availability, errors, state)
    ctx, intr, soft, sysc = kernel if kernel else (None, None, None, None)

    mem_total, mem_used, mem_available = memory if memory else (None, None, None)
    disk_space_used, disk_space_total = disk_space if disk_space else (None, None)
    net_sent, net_recv = net_io if net_io else (None, None)
    disk_read, disk_write = disk_io if disk_io else (None, None)

    return Snapshot(
        ts_ms=clock.wall_ms(),  # RC-02: taken after the last read
        monotonic_ns=clock.monotonic_ns(),
        cpu_percent=float(cpu_percent) if cpu_percent is not None else None,
        mem_total_bytes=mem_total,
        mem_used_bytes=mem_used,
        mem_available_bytes=mem_available,
        swap_used_bytes=swap_used,
        disk_read_bytes=disk_read,
        disk_write_bytes=disk_write,
        disk_space_used_bytes=disk_space_used,
        disk_space_total_bytes=disk_space_total,
        net_sent_bytes=net_sent,
        net_recv_bytes=net_recv,
        availability=availability,
        errors=errors,
        cpu_per_core=tuple(float(v) for v in per_core) if per_core else None,
        ctx_switches=ctx,
        interrupts=intr,
        soft_interrupts=soft,
        syscalls=sysc,
        process_count=processes,
    )


def resolve_sample_ts_ms(last_ts_ms: int | None, wall_ms: int) -> tuple[int, bool]:
    """E-19 / D-024: keep ``ts_ms`` monotonic when the wall clock regresses.

    ``ts_ms`` is the primary key and the live query is ``ORDER BY ts_ms DESC LIMIT 1``, so a
    backwards step would both collide with an existing row and freeze the dashboard on an older
    sample. Clamping to ``last + 1`` bounds the distortion to the size of the step; the caller
    logs ``clock_regression`` with that size.
    """
    if last_ts_ms is None or wall_ms > last_ts_ms:
        return wall_ms, False
    return last_ts_ms + 1, True
