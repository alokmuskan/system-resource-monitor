"""Shared history replay for calibration and the dashboard threshold preview (v2 Phase 3).

The detector call lives in one place so ``resmon calibrate`` and
``POST /api/v1/thresholds/preview`` always count episodes the same way. Replay reads stored
rows only, uses an in-memory sink, and silences the detector log so a simulation never looks
like live anomaly activity.
"""

from __future__ import annotations

import logging
from typing import Any

from resmon.anomaly.detector import METRICS, Detector, MemorySink
from resmon.collector.metrics import Reading
from resmon.config import AnomalyConfig


def to_reading(row: dict[str, Any]) -> Reading:
    """Convert one stored sample row to the detector input shape."""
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
            detector.process(to_reading(row))
    finally:
        detector_log.disabled = was_disabled
    counts = dict.fromkeys(METRICS, 0)
    for episode in sink.opened_episodes:
        if episode.rule == "static_threshold":
            counts[episode.metric] += 1
    return counts
