"""Threshold calibration from this machine's own history (ANOMALY_DETECTION.md §9, step 7).

The defaults (CPU 85 %, RAM 90 %, disk 20 MiB/s, network 5 MiB/s) are generic. A laptop whose RAM
idles at 90 % would raise a memory episode all day; a quiet desktop may never reach them. This
module turns "adjust P-12…P-17 so a deliberately heavy load fires but normal use does not" into a
procedure with evidence:

1. take the recorded samples of a window that represents **normal use** (no injected load);
2. compute p50 / p95 / p99 / max per metric;
3. suggest a limit just above normal: percent metrics ``p99 + 5`` points, rates ``2 x p99``, never
   below the documented default (the defaults stay the floor so a quiet machine is not made jumpy);
4. **replay** the same samples through the real :class:`~resmon.anomaly.detector.Detector` with the
   current and with the suggested limits and report how many static episodes each would raise.

Nothing is changed automatically: the result is a TOML snippet for ``config.toml`` and the numbers
to record in DECISIONS.md (D-014).
"""

from __future__ import annotations

import logging
import math
import sqlite3
from dataclasses import dataclass, replace
from typing import Any

from resmon.anomaly.detector import METRICS, Detector, MemorySink, metric_values, static_limits
from resmon.collector.metrics import Reading
from resmon.config import AnomalyConfig, Config
from resmon.storage import repository

PERCENT_MARGIN = 5.0
PERCENT_CEILING = 99.0
RATE_FACTOR = 2.0
MIB = 1024 * 1024


@dataclass(frozen=True)
class MetricCalibration:
    metric: str
    samples: int
    p50: float | None
    p95: float | None
    p99: float | None
    maximum: float | None
    current: float
    suggested: float
    episodes_current: int
    episodes_suggested: int
    note: str = ""


def _percentile(sorted_values: list[float], q: float) -> float | None:
    if not sorted_values:
        return None
    rank = max(1, math.ceil(q * len(sorted_values)))
    return sorted_values[rank - 1]


def _nice_rate(value: float) -> float:
    """Round a bytes/s limit up to 1, 2, 2.5 or 5 x 10^n MiB/s so it reads well in a config."""
    mib = max(value / MIB, 0.1)
    magnitude = 10 ** math.floor(math.log10(mib))
    for step in (1, 2, 2.5, 5, 10):
        if mib <= step * magnitude:
            return step * magnitude * MIB
    return 10 * magnitude * MIB


def _with_limits(config: AnomalyConfig, limits: dict[str, float]) -> AnomalyConfig:
    return replace(
        config,
        cpu=replace(config.cpu, threshold_pct=limits["cpu"]),
        memory=replace(config.memory, threshold_pct=limits["memory"]),
        disk=replace(config.disk, read_threshold_bps=limits["disk_read"],
                     write_threshold_bps=limits["disk_write"]),
        network=replace(config.network, sent_threshold_bps=limits["net_sent"],
                        recv_threshold_bps=limits["net_recv"]),
    )


def _to_reading(row: dict[str, Any]) -> Reading:
    return Reading(
        ts_ms=row["ts_ms"], interval_ms=row["interval_ms"], cpu_percent=row["cpu_percent"],
        mem_total_bytes=row["mem_total_bytes"], mem_used_bytes=row["mem_used_bytes"],
        mem_available_bytes=row["mem_available_bytes"], swap_used_bytes=row["swap_used_bytes"],
        disk_read_bps=row["disk_read_bps"], disk_write_bps=row["disk_write_bps"],
        disk_space_used_bytes=None, disk_space_total_bytes=None,
        net_sent_bps=row["net_sent_bps"], net_recv_bps=row["net_recv_bps"],
        is_gap=row["is_gap"], availability={}, errors=[],
    )


def replay(rows: list[dict[str, Any]], config: AnomalyConfig) -> dict[str, int]:
    """Static-threshold episodes per metric that ``config`` would have raised over ``rows``."""
    sink = MemorySink()
    detector = Detector(config, sink)
    detector_log = logging.getLogger("resmon.anomaly")
    was_disabled = detector_log.disabled
    detector_log.disabled = True  # a simulation must not look like live alerts in the log
    try:
        for row in rows:
            detector.process(_to_reading(row))
    finally:
        detector_log.disabled = was_disabled
    counts = dict.fromkeys(METRICS, 0)
    for episode in sink.opened_episodes:
        if episode.rule == "static_threshold":
            counts[episode.metric] += 1
    return counts


def calibrate(con: sqlite3.Connection, config: Config, *, from_ms: int,
              to_ms: int) -> tuple[list[MetricCalibration], int]:
    rows = list(repository.iter_samples(con, from_ms=from_ms, to_ms=to_ms))
    current = static_limits(config.anomaly)
    values: dict[str, list[float]] = {m: [] for m in METRICS}
    for row in rows:
        for metric, value in metric_values(row).items():
            if value is not None:
                values[metric].append(float(value))

    suggested: dict[str, float] = {}
    notes: dict[str, str] = {}
    for metric in METRICS:
        ordered = sorted(values[metric])
        p99 = _percentile(ordered, 0.99)
        if p99 is None:
            suggested[metric] = current[metric]
            notes[metric] = "no data; keep current"
            continue
        if metric in ("cpu", "memory"):
            target = math.ceil(p99 + PERCENT_MARGIN)
            if target > PERCENT_CEILING:
                notes[metric] = (f"normal use reaches {p99:.0f} %: alerts above "
                                 f"{PERCENT_CEILING:.0f} % would be the only quiet setting")
            suggested[metric] = min(PERCENT_CEILING, max(current[metric], float(target)))
        else:
            suggested[metric] = max(current[metric], _nice_rate(p99 * RATE_FACTOR))

    before = replay(rows, config.anomaly)
    after = replay(rows, _with_limits(config.anomaly, suggested))
    results = []
    for metric in METRICS:
        ordered = sorted(values[metric])
        results.append(MetricCalibration(
            metric=metric,
            samples=len(ordered),
            p50=_percentile(ordered, 0.50),
            p95=_percentile(ordered, 0.95),
            p99=_percentile(ordered, 0.99),
            maximum=ordered[-1] if ordered else None,
            current=current[metric],
            suggested=suggested[metric],
            episodes_current=before[metric],
            episodes_suggested=after[metric],
            note=notes.get(metric, ""),
        ))
    return results, len(rows)


def toml_snippet(results: list[MetricCalibration]) -> str:
    by = {r.metric: r.suggested for r in results}
    return "\n".join([
        "# Suggested by 'resmon calibrate' from this machine's normal-use history.",
        "[anomaly.cpu]",
        f"threshold_pct = {by['cpu']:.1f}",
        "",
        "[anomaly.memory]",
        f"threshold_pct = {by['memory']:.1f}",
        "",
        "[anomaly.disk]",
        f"read_threshold_bps = {int(by['disk_read'])}",
        f"write_threshold_bps = {int(by['disk_write'])}",
        "",
        "[anomaly.network]",
        f"sent_threshold_bps = {int(by['net_sent'])}",
        f"recv_threshold_bps = {int(by['net_recv'])}",
        "",
    ])
