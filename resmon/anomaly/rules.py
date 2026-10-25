"""Rule evaluation for anomaly detection (Phase 3).

Implements the static threshold rule and rolling z-score rule as defined in
ANOMALY_DETECTION.md §5 and §6. Rule values are in the metric's own unit:
percentage points for cpu/memory, bytes/s for the four rate metrics.

Two rule families answer complementary questions:
- Static threshold: "Is the machine past a level we decided is unhealthy?"
- Rolling z-score: "Is this unusual for this machine right now?"
"""

from __future__ import annotations

from collections.abc import Sequence
from statistics import fmean, pstdev
from typing import Optional

# ---------------------------------------------------------------------------
# Fixed guard constant C-02 (ANOMALY_DETECTION.md §6.1)
# ---------------------------------------------------------------------------

# SIGMA_FLOOR prevents division by ~0 on near-constant series. It is a fixed
# guard constant from PROJECT_SPECIFICATION.md §6.1, not a configuration key.
# The effective floor per sample is max(SIGMA_FLOOR[metric], 0.01 * abs(mean)),
# where the 1%-of-mean term stops the guard from hiding real variance on
# wide-range metrics.

SIGMA_FLOOR: dict[str, float] = {
    "cpu": 0.5,
    "memory": 0.5,
    "disk_read": 4096.0,
    "disk_write": 4096.0,
    "net_sent": 4096.0,
    "net_recv": 4096.0,
}

# ---------------------------------------------------------------------------
# Static threshold rule (ANOMALY_DETECTION.md §5)
# ---------------------------------------------------------------------------


def breach(value: float, limit: float) -> bool:
    """Return True if *value* breaches *limit*.

    Comparison is inclusive (``>=``), so a value held exactly at the limit
    triggers (E-11).
    """
    return value >= limit


# Trigger/clear conditions for static rule

def trigger_condition_satisfied(
    consecutive_breaches: int,
    p_min: int = 3,
) -> bool:
    """Return True if the breach counter has reached the trigger minimum P-18."""
    return consecutive_breaches >= p_min  # p_min = P-18


def clear_condition_percent(value: float, limit: float) -> bool:
    """Clear condition for percent metrics: value < limit - 5 (P-20)."""
    return value < limit - 5


def clear_condition_rate(value: float, limit: float) -> bool:
    """Clear condition for rate metrics: value < limit * 0.8 (P-21)."""
    return value < limit * 0.8


def clear_needed_met(consecutive_clears: int, p_min: int = 19) -> bool:
    """Return True if P-19 consecutive samples satisfy clear_condition."""
    return consecutive_clears >= p_min


# Severity evaluation (ANOMALY_DETECTION.md §5.1)

def evaluate_severity(
    value: float,
    limit: float,
    is_rate: bool = False,
) -> str:
    """Return the severity for a value relative to the threshold limit.

    Rules (P-26):
    - Percent metric >= limit + 10 points (e.g. CPU >= 95 with limit 85) → critical
    - Rate metric >= 2 × limit → critical
    - Otherwise → warning
    - Any zscore episode → warning (a statistical outlier is not automatically dangerous)
    """
    if is_rate:
        if value >= 2 * limit:
            return "critical"
    else:
        if value >= limit + 10:
            return "critical"
    return "warning"


# ---------------------------------------------------------------------------
# Rolling z-score rule (ANOMALY_DETECTION.md §6.1)
# ---------------------------------------------------------------------------

# Per-metric rolling window state: keep the last W evaluated, non-NULL values.
# W = P-22 (300), min_n = P-24 (60), k = P-23 (3.0), floor = per-metric floor
# from SIGMA_FLOOR / P-32.


def z_score_trigger(
    x: float,  # current sample value
    window: list[float],  # rolling window (excludes current x until after eval)
    *,
    k: float = 3.0,  # P-23
    floor: Optional[float] = None,  # P-32 per-metric floor; if None uses SIGMA_FLOOR
    sigma_floor_map: Optional[dict[str, float]] = None,
) -> Optional[bool]:
    """Evaluate one sample against the rolling z-score rule.

    Returns:
        None        — not enough history yet (window < min_n)
        True        — z >= k AND x >= floor → breach
        False       — otherwise (ok)

    The current value *x* is excluded from *window* during evaluation; it is
    appended after the check (so the window always represents the *past*).
    """
    if sigma_floor_map is None:
        sigma_floor_map = SIGMA_FLOOR

    if floor is None:
        # Use 1%-of-mean as the effective floor when no explicit floor given
        if len(window) == 0:
            return None  # no history at all
        mean = fmean(window)
        effective_floor = max(sigma_floor_map.get("cpu", 0.5), 0.01 * abs(mean))
    else:
        effective_floor = floor

    if len(window) < 60:  # min_n = P-24
        return None  # not enough history

    mean = fmean(window)  # window EXCLUDES x
    sd = pstdev(window)
    sd_floor = max(effective_floor, 0.01 * abs(mean))

    if sd < sd_floor:
        # Flat series: no statistical outlier possible
        return None

    z = (x - mean) / sd
    # Trigger: deviation AND material magnitude
    triggered = z >= k and x >= effective_floor
    return triggered


# ---------------------------------------------------------------------------
# Episode trigger/clear accounting (shared by static and z-score)
# ---------------------------------------------------------------------------


class StaticTriggerCounters:
    """Counters for the static threshold rule per (rule, metric) pair.

    Tracks two consecutive-sample counters:
    - breach_counter: increments on breach, resets on non-breach
    - clear_counter: increments on clear_condition, resets on non-clear
    """

    def __init__(self, p_trigger: int = 3, p_clear: int = 19) -> None:
        self.breach_counter = 0  # increments on breach, resets on non-breach
        self.clear_counter = 0  # increments on clear_condition, resets on non-clear
        self.p_trigger = p_trigger  # P-18: trigger after 3 consecutive breaches
        self.p_clear = p_clear  # P-19: clear after 19 consecutive clears

    def record_breach(self, value: float, limit: float) -> None:
        """Record a breach (increment breach_counter, reset clear_counter)."""
        self.breach_counter += 1
        self.clear_counter = 0

    def record_clear(self, value: float, limit: float, is_rate: bool = False) -> None:
        """Record a clear condition (increment clear_counter, reset breach_counter)."""
        if clear_condition_percent(value, limit) if not is_rate else clear_condition_rate(value, limit):
            self.clear_counter += 1
        else:
            self.clear_counter = 0
        self.breach_counter = 0

    def should_trigger(self) -> bool:
        """Return True if breach_counter >= p_trigger (P-18)."""
        return self.breach_counter >= self.p_trigger

    def should_clear(self) -> bool:
        """Return True if clear_counter >= p_clear (P-19)."""
        return self.clear_counter >= self.p_clear

    def reset(self) -> None:
        """Reset both counters."""
        self.breach_counter = 0
        self.clear_counter = 0


class ZScoreTriggerCounters:
    """Counters for the rolling z-score rule per (rule, metric) pair.

    Tracks the rolling window of evaluated non-NULL values and the current
    state (not_evaluable, ok, breach).
    """

    def __init__(
        self,
        window_size: int = 300,  # P-22
        min_n: int = 60,  # P-24
        k: float = 3.0,  # P-23
        sigma_floor_map: Optional[dict[str, float]] = None,
    ) -> None:
        self.window: list[float] = []  # rolling window of past values
        self.window_size = window_size
        self.min_n = min_n
        self.k = k
        self.sigma_floor_map = sigma_floor_map or SIGMA_FLOOR
        self.state: str = "not_evaluable"  # not_evaluable | ok | breach

    def record(self, x: float) -> Optional[bool]:
        """Evaluate one sample against the z-score rule.

        Returns:
            None    — not enough history (window < min_n) or sd < sd_floor
            True    — breach (z >= k and x >= floor)
            False   — ok
        """
        if len(self.window) < self.min_n:
            self.window.append(x)
            return None  # not enough history

        mean = fmean(self.window)  # window EXCLUDES x
        sd = pstdev(self.window)
        effective_floor = max(
            self.sigma_floor_map.get("cpu", 0.5), 0.01 * abs(mean)
        )

        if sd < effective_floor:
            # Flat series: no statistical outlier possible
            self.window.append(x)
            return None

        z = (x - mean) / sd
        triggered = z >= self.k and x >= effective_floor
        self.window.append(x)  # append after evaluation
        self.state = "breach" if triggered else "ok"
        return triggered

    def reset(self) -> None:
        """Reset the window and state."""
        self.window.clear()
        self.state = "not_evaluable"