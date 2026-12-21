"""Disk capacity forecast from the stored disk-space series (v2 Phase 6, ROADMAP_V2.md §8.1).

A least-squares line of used bytes over time for the monitored path (P-31), over a bounded
window. Gap rows and ``NULL`` readings are ignored. The estimate starts from the newest reading,
so it depends only on stored data, never on the wall clock. It is a simple linear trend, not a
prediction of future workload, and it is never shown from too few samples or a falling trend.
"""

from __future__ import annotations

import sqlite3
from typing import Any

from resmon.alerts import format_bytes
from resmon.config import ForecastConfig
from resmon.storage import repository

DAY_MS = repository.DAY_MS
WINDOWS_MS: dict[str, int] = {
    "1h": 3_600_000,
    "6h": 6 * 3_600_000,
    "24h": DAY_MS,
    "7d": 7 * DAY_MS,
}
DEFAULT_WINDOW = "7d"
TARGET_PERCENTS: tuple[int, ...] = (90, 100)
HORIZON_DAYS = 3652.5  # 10 years: anything later is reported as "beyond_horizon", not a date

INSUFFICIENT = "insufficient_data"
NOT_RISING = "not_rising"
RISING = "rising"

METHOD = ("Simple linear trend (least squares) of recorded used space; "
          "it is not a prediction of future workload.")


def fmt_hours(hours: float) -> str:
    if hours < 1:
        return f"{hours * 60:.0f} min"
    return f"{hours:.1f} h" if hours < 48 else f"{hours / 24:.1f} days"


def _targets(used: int, total: int, ts_ms: int, slope_per_day: float) -> list[dict[str, Any]]:
    targets: list[dict[str, Any]] = []
    for percent in TARGET_PERCENTS:
        target_bytes = total * percent / 100.0
        if used >= target_bytes:
            targets.append({"percent": percent, "state": "reached", "eta_ms": None, "days": None,
                            "message": f"Already at or above {percent} %."})
            continue
        days = (target_bytes - used) / slope_per_day
        if days > HORIZON_DAYS:
            targets.append({"percent": percent, "state": "beyond_horizon", "eta_ms": None,
                            "days": None,
                            "message": f"More than 10 years to {percent} % at this trend."})
            continue
        targets.append({"percent": percent, "state": "estimated",
                        "eta_ms": ts_ms + round(days * DAY_MS), "days": round(days, 2),
                        "message": None})
    return targets


def forecast_range(
    con: sqlite3.Connection, *, from_ms: int, to_ms: int, settings: ForecastConfig,
) -> dict[str, Any]:
    """Forecast over an explicit ``[from_ms, to_ms]`` range (also used by the HTML report)."""
    base: dict[str, Any] = {
        "from_ms": from_ms,
        "to_ms": to_ms,
        "method": METHOD,
        "min_samples": settings.min_samples,
        "min_span_hours": settings.min_span_hours,
        "current": None,
        "samples": 0,
        "span_hours": None,
        "trend_bytes_per_day": None,
        "targets": [],
    }
    latest = repository.latest_disk_space(con, from_ms=from_ms, to_ms=to_ms)
    if latest is None:
        return {**base, "state": INSUFFICIENT,
                "message": "No disk-space readings in this window."}
    ts_ms, used, total = latest
    base["current"] = {"ts_ms": ts_ms, "used_bytes": used, "total_bytes": total,
                       "used_percent": round(used * 100.0 / total, 1)}
    sums = repository.disk_space_fit_sums(con, from_ms=from_ms, to_ms=to_ms, total_bytes=total,
                                          origin_ms=ts_ms, origin_bytes=used)
    n = int(sums["n"])
    span_hours = 0.0 if n == 0 else (int(sums["last_ms"]) - int(sums["first_ms"])) / 3_600_000
    base.update(samples=n, span_hours=round(span_hours, 2))
    if n < settings.min_samples or span_hours < settings.min_span_hours:
        return {**base, "state": INSUFFICIENT, "message": (
            f"{n} samples over {fmt_hours(span_hours)} so far. "
            f"At least {settings.min_samples} samples over "
            f"{fmt_hours(settings.min_span_hours)} are needed.")}

    sx, sy, sxx, sxy = (float(sums[k] or 0.0) for k in ("sx", "sy", "sxx", "sxy"))
    denominator = n * sxx - sx * sx
    if denominator <= 0:
        return {**base, "state": INSUFFICIENT,
                "message": "All readings share one timestamp; no trend can be fitted."}
    slope = (n * sxy - sx * sy) / denominator  # bytes per day
    base["trend_bytes_per_day"] = round(slope, 1)
    if slope <= 0:
        return {**base, "state": NOT_RISING, "message": (
            "Used space is flat or falling over this window, so there is no fill-up estimate.")}
    return {**base, "state": RISING,
            "targets": _targets(used, total, ts_ms, slope),
            "message": f"Used space is rising by about {format_bytes(slope)} per day."}


def forecast_window(
    con: sqlite3.Connection, *, window: str, now_ms: int, settings: ForecastConfig,
) -> dict[str, Any]:
    """Forecast over the last ``window`` ending now; the API's ``?window=`` form."""
    span = WINDOWS_MS[window]
    return {"window": window,
            **forecast_range(con, from_ms=now_ms - span, to_ms=now_ms, settings=settings)}
