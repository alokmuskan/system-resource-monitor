"""Serialisation between collection and presentation (SYSTEM_ARCHITECTURE.md §2).

Phase 1 provides :func:`sample_payload`, which produces exactly the keys of the API ``Sample``
(``API_SPECIFICATION.md`` §3.1). ``resmon probe --json`` uses it today; Phase 4 adds Pydantic
models that must produce the same keys (T-API-02) — one vocabulary, two entry points.

Percentages are derived here and never stored: one formula, one place (specification §7,
D-013). Percentages are rounded to one decimal; bytes/s are passed through unrounded, because
a one-decimal rate would quantise a 4 KiB/s trickle to ``0.0``.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from resmon.collector.metrics import Reading


def iso_from_ms(ts_ms: int) -> str:
    """ISO-8601 UTC with milliseconds and a ``Z`` suffix, from epoch milliseconds (API §1)."""
    seconds, millis = divmod(ts_ms, 1000)
    stamp = datetime.fromtimestamp(seconds, tz=UTC)
    return stamp.strftime("%Y-%m-%dT%H:%M:%S") + f".{millis:03d}Z"


def mem_percent(total_bytes: int | None, available_bytes: int | None) -> float | None:
    """``(total - available) / total * 100`` — the normative formula (RESOURCE_COLLECTION §2.2)."""
    if not total_bytes or available_bytes is None:
        return None
    return round((total_bytes - available_bytes) / total_bytes * 100, 1)


def disk_space_percent(used_bytes: int | None, total_bytes: int | None) -> float | None:
    """``used / total * 100``; ``null`` unless both numbers were measured."""
    if used_bytes is None or not total_bytes:
        return None
    return round(used_bytes / total_bytes * 100, 1)


def sample_payload(reading: Reading) -> dict[str, Any]:
    """The API ``Sample`` object, keys in documented order (API_SPECIFICATION.md §3.1)."""
    cpu = reading.cpu_percent
    return {
        "ts_ms": reading.ts_ms,
        "ts_iso": iso_from_ms(reading.ts_ms),
        "interval_ms": reading.interval_ms,
        "is_gap": bool(reading.is_gap),
        "cpu_percent": None if cpu is None else round(cpu, 1),
        "mem_total_bytes": reading.mem_total_bytes,
        "mem_used_bytes": reading.mem_used_bytes,
        "mem_available_bytes": reading.mem_available_bytes,
        "mem_percent": mem_percent(reading.mem_total_bytes, reading.mem_available_bytes),
        "swap_used_bytes": reading.swap_used_bytes,
        "disk_read_bps": reading.disk_read_bps,
        "disk_write_bps": reading.disk_write_bps,
        "disk_space_used_bytes": reading.disk_space_used_bytes,
        "disk_space_total_bytes": reading.disk_space_total_bytes,
        "disk_space_percent": disk_space_percent(
            reading.disk_space_used_bytes, reading.disk_space_total_bytes
        ),
        "net_sent_bps": reading.net_sent_bps,
        "net_recv_bps": reading.net_recv_bps,
        "availability": dict(reading.availability),
        "cpu_per_core": None if reading.cpu_per_core is None
        else [round(v, 1) for v in reading.cpu_per_core],
        "ctx_switches_ps": reading.ctx_switches_ps,
        "interrupts_ps": reading.interrupts_ps,
        "soft_interrupts_ps": reading.soft_interrupts_ps,
        "syscalls_ps": reading.syscalls_ps,
        "process_count": reading.process_count,
    }
