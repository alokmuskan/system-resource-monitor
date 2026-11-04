"""Pure rule arithmetic for anomaly detection (ANOMALY_DETECTION.md §5, §6).

Nothing here keeps state across samples except :class:`ZScoreWindow`, whose only job is the
rolling baseline. The episode state machine lives in ``detector.py``.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from statistics import fmean, pstdev

PERCENT_METRICS = frozenset({"cpu", "memory"})
RATE_METRICS = frozenset({"disk_read", "disk_write", "net_sent", "net_recv"})

# C-02 (PROJECT_SPECIFICATION.md §6.1): fixed sigma floor, deliberately not configurable —
# choosing it badly fabricates anomalies rather than merely shifting sensitivity.
SIGMA_FLOOR: dict[str, float] = {
    "cpu": 0.5,
    "memory": 0.5,
    "disk_read": 4096.0,
    "disk_write": 4096.0,
    "net_sent": 4096.0,
    "net_recv": 4096.0,
}

# P-26: percent metrics go critical at limit + 10 points, rate metrics at 2 x limit.
CRITICAL_PERCENT_POINTS = 10.0
CRITICAL_RATE_FACTOR = 2.0


def is_rate(metric: str) -> bool:
    return metric in RATE_METRICS


def breach(value: float, limit: float) -> bool:
    """Inclusive comparison: a value held exactly at the limit triggers (E-11)."""
    return value >= limit


def clear_condition(
    value: float, limit: float, *, rate: bool, margin_pct: float = 5.0, margin_ratio: float = 0.2
) -> bool:
    """P-20 / P-21: percent metrics clear below ``limit - 5``; rates below ``limit x 0.8``."""
    if rate:
        return value < limit * (1.0 - margin_ratio)
    return value < limit - margin_pct


def static_severity(value: float, limit: float, *, rate: bool) -> str:
    """P-26 severity for one sample of a static-threshold episode."""
    if rate:
        return "critical" if value >= CRITICAL_RATE_FACTOR * limit else "warning"
    return "critical" if value >= limit + CRITICAL_PERCENT_POINTS else "warning"


def escalate(current: str, new: str) -> str:
    """Severity is upgraded in place, never downgraded (§5.1)."""
    return "critical" if "critical" in (current, new) else "warning"


@dataclass(frozen=True)
class ZScoreResult:
    """Outcome of one z-score evaluation. ``status`` is ``not_evaluable``, ``ok`` or ``breach``."""

    status: str
    value: float
    mean: float | None = None
    stddev: float | None = None
    z: float | None = None
    samples_in_window: int = 0

    @property
    def is_breach(self) -> bool:
        return self.status == "breach"


class ZScoreWindow:
    """Rolling baseline of the last ``window`` evaluated, non-NULL values (§6.1)."""

    def __init__(self, metric: str, *, window: int, min_samples: int, k: float, min_value: float):
        self.metric = metric
        self.values: deque[float] = deque(maxlen=window)
        self.min_samples = min_samples
        self.k = k
        self.min_value = min_value

    def __len__(self) -> int:
        return len(self.values)

    def clear(self) -> None:
        self.values.clear()

    def seed(self, value: float) -> None:
        self.values.append(float(value))

    def evaluate(self, x: float) -> ZScoreResult:
        """Score ``x`` against the past (the window excludes ``x``), then append it."""
        n = len(self.values)
        if n < self.min_samples:
            self.values.append(x)
            return ZScoreResult("not_evaluable", x, samples_in_window=n)
        mean = fmean(self.values)
        sd = pstdev(self.values)
        sd_floor = max(SIGMA_FLOOR[self.metric], 0.01 * abs(mean))
        if sd < sd_floor:
            # A flat series has no statistical outlier; the static rule still covers it.
            self.values.append(x)
            return ZScoreResult("not_evaluable", x, mean, sd, None, n)
        z = (x - mean) / sd
        triggered = z >= self.k and x >= self.min_value
        self.values.append(x)
        return ZScoreResult("breach" if triggered else "ok", x, mean, sd, z, n)
