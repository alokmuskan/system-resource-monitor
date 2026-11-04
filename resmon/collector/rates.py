"""Rate derivation: two snapshots -> one Reading (RESOURCE_COLLECTION.md §1, §2.3, §7).

The guards are applied in the documented order, and each one has its own test case:

0. No previous snapshot (RC-04, E-01) -> rates ``NULL``, ``is_gap = 0``; ``interval_ms`` is the
   configured interval (RC-03, first tick).
1. ``dt <= 0``                        -> ``is_gap = 1``, rates ``NULL`` (no division by zero).
2. ``dt > gap_factor x interval``     -> ``is_gap = 1``, rates ``NULL`` (RC-08, P-11).
3. ``delta < 0``                      -> rate ``0.0`` + ``counter_reset`` log (RC-09, E-03).
4. Result not finite / negative       -> ``NULL`` (specification §7.2 guard 4).
5. Result above the ceiling           -> clipped to C-01 + ``rate_clamped`` log (RC-06, E-12).

CPU and memory are *state*, not deltas, so they are stored even on a gap row (RC-08).
"""

from __future__ import annotations

import logging
import math

from resmon.collector.metrics import Reading, Snapshot

log = logging.getLogger("resmon.collector.rates")

# Cumulative kernel counters turned into events/s with the same guards as the byte counters.
_KERNEL_COUNTERS = ("ctx_switches", "interrupts", "soft_interrupts", "syscalls")

# C-01 (PROJECT_SPECIFICATION.md §6.1): a fixed guard constant, deliberately not configurable.
RATE_CEILING_BPS = 10 * 1024 * 1024 * 1024


def _clamp_percent(value: float | None, errors: list[str]) -> float | None:
    if value is None:
        return None
    number = float(value)
    if math.isfinite(number) and 0.0 <= number <= 100.0:
        return number
    clamped = min(100.0, max(0.0, number)) if math.isfinite(number) else 0.0
    log.debug("rate_clamped metric=cpu value=%s -> %s", value, clamped)
    errors.append("cpu:rate_clamped")
    return clamped


def _rate(
    current: int | None,
    previous: int | None,
    dt_ns: int,
    metric: str,
    errors: list[str],
) -> float | None:
    """Bytes/s for one counter, applying guards 3-5 and recording what happened."""
    if current is None or previous is None:
        return None

    delta = current - previous
    if delta < 0:
        # RC-09: a counter that restarted means "we cannot know the rate this tick".
        log.warning("counter_reset metric=%s previous=%s current=%s", metric, previous, current)
        errors.append(f"{metric}:counter_reset")
        return 0.0

    rate = delta / (dt_ns / 1e9)
    if not math.isfinite(rate) or rate < 0.0:
        log.debug("rate_invalid metric=%s value=%s", metric, rate)
        errors.append(f"{metric}:rate_invalid")
        return None

    if rate > RATE_CEILING_BPS:
        log.debug("rate_clamped metric=%s value=%s ceiling=%s", metric, rate, RATE_CEILING_BPS)
        errors.append(f"{metric}:rate_clamped")
        return float(RATE_CEILING_BPS)
    return rate


def derive(
    snapshot: Snapshot,
    previous: Snapshot | None,
    *,
    configured_interval_ms: int,
    gap_factor: int,
) -> Reading:
    """Turn a raw snapshot into a complete :class:`Reading` using the snapshot before it.

    ``previous is None`` is the first sample after startup (RC-04): rates are ``NULL`` and
    ``is_gap`` stays ``0`` — an absence of history is not a gap.
    """
    availability = dict(snapshot.availability)
    errors = list(snapshot.errors)

    if previous is None:
        interval_ms = configured_interval_ms
        is_gap = False
        disk_read_bps = disk_write_bps = net_sent_bps = net_recv_bps = None
        kernel_rates: dict[str, float | None] = dict.fromkeys(_KERNEL_COUNTERS)
    else:
        dt_ns = snapshot.monotonic_ns - previous.monotonic_ns
        interval_ms = round(dt_ns / 1_000_000)  # RC-03: the measured delta, not the configured one

        kernel_rates = dict.fromkeys(_KERNEL_COUNTERS)
        if dt_ns <= 0:
            is_gap = True
            log.warning("collection_gap duration_ns=%s reason=non_positive_dt", dt_ns)
            disk_read_bps = disk_write_bps = net_sent_bps = net_recv_bps = None
        elif dt_ns > gap_factor * configured_interval_ms * 1_000_000:
            is_gap = True
            log.warning("collection_gap duration=%.3fs reason=exceeds_gap_factor", dt_ns / 1e9)
            disk_read_bps = disk_write_bps = net_sent_bps = net_recv_bps = None
        else:
            is_gap = False
            disk_read_bps = _rate(
                snapshot.disk_read_bytes, previous.disk_read_bytes, dt_ns, "disk_read", errors
            )
            disk_write_bps = _rate(
                snapshot.disk_write_bytes, previous.disk_write_bytes, dt_ns, "disk_write", errors
            )
            net_sent_bps = _rate(
                snapshot.net_sent_bytes, previous.net_sent_bytes, dt_ns, "net_sent", errors
            )
            net_recv_bps = _rate(
                snapshot.net_recv_bytes, previous.net_recv_bytes, dt_ns, "net_recv", errors
            )
            for counter in _KERNEL_COUNTERS:
                kernel_rates[counter] = _rate(
                    getattr(snapshot, counter), getattr(previous, counter), dt_ns, counter, errors
                )

    return Reading(
        ts_ms=snapshot.ts_ms,
        interval_ms=interval_ms,
        cpu_percent=_clamp_percent(snapshot.cpu_percent, errors),
        mem_total_bytes=snapshot.mem_total_bytes,
        mem_used_bytes=snapshot.mem_used_bytes,
        mem_available_bytes=snapshot.mem_available_bytes,
        swap_used_bytes=snapshot.swap_used_bytes,
        disk_read_bps=disk_read_bps,
        disk_write_bps=disk_write_bps,
        disk_space_used_bytes=snapshot.disk_space_used_bytes,
        disk_space_total_bytes=snapshot.disk_space_total_bytes,
        net_sent_bps=net_sent_bps,
        net_recv_bps=net_recv_bps,
        is_gap=is_gap,
        availability=availability,
        errors=errors,
        cpu_per_core=None if snapshot.cpu_per_core is None else tuple(
            min(100.0, max(0.0, v)) for v in snapshot.cpu_per_core),
        ctx_switches_ps=kernel_rates["ctx_switches"],
        interrupts_ps=kernel_rates["interrupts"],
        soft_interrupts_ps=kernel_rates["soft_interrupts"],
        syscalls_ps=kernel_rates["syscalls"],
        process_count=snapshot.process_count,
    )
