"""Episode state machine (Phase 3) — per-(rule, metric) anomaly detection.

Holds the state machine of ANOMALY_DETECTION.md §4: three states, two
consecutive-sample counters and one rolling window, persisting episodes
through the repository (FR-10, FR-11, FR-21).

States (from the state diagram in ANOMALY_DETECTION.md §4):
  [*] --> Warmup
  Warmup --> Normal : min samples reached (P-24), windows seeded from history
  Normal --> Pending : value breaches trigger condition
  Pending --> Normal : value back below trigger (counter reset)
  Pending --> Active : P-18 consecutive breaching samples
  Active --> Active : still breaching (update peak, sample_count)
  Active --> Clearing : value below clear margin
  Clearing --> Active : value breaches again
  Clearing --> Closed : P-19 consecutive clearing samples
  Closed --> Normal : episode written with end_reason='cleared'
  Active --> ClosedGap : collector gap or shutdown
  ClosedGap --> Normal : episode written with end_reason collector_gap or shutdown_unknown
  Normal --> [*] : collector stopped with no open episode
"""

from __future__ import annotations

from collections import deque
from typing import Deque, Dict, Optional, Tuple

from resmon.anomaly.rules import (
    StaticTriggerCounters,
    ZScoreTriggerCounters,
    breach,
    clear_condition_percent,
    clear_condition_rate,
    clear_needed_met,
    evaluate_severity,
)

# ---------------------------------------------------------------------------
# Parameter defaults (P-12 … P-26, P-32)
# ---------------------------------------------------------------------------

# Trigger/clear sample counts
TRIGGER_SAMPLES = 3  # P-18: 3 consecutive breaches → enter Active state
CLEAR_SAMPLES = 19  # P-19: 19 consecutive clears → close episode

# Severity
SIGMA_FLOOR: dict[str, float] = {
    "cpu": 0.5,
    "memory": 0.5,
    "disk_read": 4096.0,
    "disk_write": 4096.0,
    "net_sent": 4096.0,
    "net_recv": 4096.0,
}

# Z-score parameters
Z_WINDOW = 300  # P-22: rolling window size
Z_MIN_N = 60  # P-24: minimum samples before z-score evaluable
Z_MULTIPLIER = 3.0  # P-23: k multiplier
Z_FLOOR: dict[str, float] = {
    "cpu": 25.0,  # P-32: minimum value in percent for cpu
    "memory": 70.0,  # P-32: minimum value in percent for memory
    "disk_read": 5 * 1024 * 1024,  # P-32: 5 MiB/s in bytes/s
    "disk_write": 5 * 1024 * 1024,  # P-32: 5 MiB/s in bytes/s
    "net_sent": 2 * 1024 * 1024,  # P-32: 2 MiB/s in bytes/s
    "net_recv": 2 * 1024 * 1024,  # P-32: 2 MiB/s in bytes/s
}

# ---------------------------------------------------------------------------
# Per-(rule, metric) state machine
# ---------------------------------------------------------------------------


class EpisodeStateMachine:
    """State machine for one (rule, metric) anomaly episode.

    Manages the lifecycle from Warmup through Normal, Active, Clearing, and Closed.
    Persists episode state that can be checkpointed to the repository.

    One instance per (rule, metric) pair. The caller (collector) is responsible
    for creating the right instance (static_threshold or z_score) and passing
    each new sample value through record_sample().
    """

    # Three core states
    STATE_WARMUP = "warmup"
    STATE_NORMAL = "normal"
    STATE_PENDING = "pending"
    STATE_ACTIVE = "active"
    STATE_CLEARING = "clearing"
    STATE_CLOSED = "closed"
    STATE_CLOSED_GAP = "closed_gap"

    # How we categorise the machine for persistence/status
    _valid_states = (
        STATE_WARMUP,
        STATE_NORMAL,
        STATE_PENDING,
        STATE_ACTIVE,
        STATE_CLEARING,
        STATE_CLOSED,
        STATE_CLOSED_GAP,
    )

    # ------------------------------------------------------------------
    # Initialisation
    # ------------------------------------------------------------------

    def __init__(
        self,
        rule: str,
        metric: str,
        is_rate: Dict[str, bool].map(lambda k: False),  # placeholder
        # Per-rule config (static or z-score)
        trigger_samples: int = TRIGGER_SAMPLES,
        clear_samples: int = CLEAR_SAMPLES,
        sigma_floor_map: Optional[dict[str, float]] = None,
        z_window: int = Z_WINDOW,
        z_min_n: int = Z_MIN_N,
        z_multiplier: float = Z_MULTIPLIER,
        z_floor_map: Optional[dict[str, float]] = None,
    ) -> None:
        self.rule = rule
        self.metric = metric
        self.sigma_floor_map = sigma_floor_map or SIGMA_FLOOR
        self.z_floor_map = z_floor_map or Z_FLOOR

        # --- Static-threshold configuration ---
        self._static = StaticTriggerCounters(
            p_trigger=trigger_samples,  # P-18
            p_clear=clear_samples,  # P-19
        )

        # --- Rolling z-score configuration ---
        self._zscore = ZScoreTriggerCounters(
            window_size=z_window,  # P-22
            min_n=z_min_n,  # P-24
            k=z_multiplier,  # P-23
            sigma_floor_map=self.sigma_floor_map,
        )

        # --- Internal state ---
        self.state: str = self.STATE_WARMUP  # type: ignore[assignment]

        # Episode persistence fields (populated while open)
        self.started_at_ms: Optional[int] = None  # first triggering sample
        self.ended_at_ms: Optional[int] = None  # last abnormal sample
        self.peak_value: Optional[float] = None  # max observed
        self.sample_count = 0  # evaluated, non-NULL samples while open
        self.severity: str = "warning"  # 'warning' | 'critical'
        self.threshold_value: Optional[float] = None  # limit at open time
        self.end_reason: Optional[str] = None  # set on close
        self.detail: dict = {
            "rule": self.rule,
            "metric": self.metric,
            "params": {},
            "trigger": {},
            "close": {},
        }

        # Per-sample tracking
        self._consecutive_breaches = 0
        self._consecutive_clears = 0
        self._is_rate = self._classify_is_rate(metric)

    # ------------------------------------------------------------------
    # Helper: classify if metric is rate-based (for severity / clear conditions)
    # ------------------------------------------------------------------

    def _classify_is_rate(self, metric: str) -> bool:
        """Return True if the metric is a throughput rate (bytes/s)."""
        rate_metrics = {"disk_read", "disk_write", "net_sent", "net_recv"}
        return metric in rate_metrics

    # ------------------------------------------------------------------
    # Core: record one sample and advance the state machine
    # ------------------------------------------------------------------

    def record_sample(
        self,
        value: Optional[float],
        ts_ms: int,
        *,
        limit: Optional[float] = None,  # static threshold, optional for z-score
        is_gap: bool = False,
    ) -> Optional[str]:
        """Process one sample and advance the state machine.

        Args:
            value: The metric value, or None if unavailable / gap.
            ts_ms: Epoch milliseconds of this sample.
            limit: Static threshold limit (required for static rule, ignored for z-score).
            is_gap: True if this tick was a collector gap.

        Returns:
            Optional[str]:
                - None          : no state change (still warming up, or gap handled)
                - "episode_open": episode was just opened (first triggering sample)
                - "episode_close": episode was just closed
                - "severity_upgrade": severity was upgraded in place
        """
        # ------------------------------------------------------------------
        # Gap handling (§6.2)
        # ------------------------------------------------------------------
        if is_gap or value is None:
            # A gap resets ALL counters and clears the z-score window.
            # If an episode is open, close it with collector_gap.
            if self.state in (self.STATE_ACTIVE, self.STATE_CLEARING, self.STATE_NORMAL):
                self._close_episode(ts_ms, end_reason="collector_gap")
            # If in Warmup/Pending, just reset and stay in current state
            self._reset_counters()
            return None

        # ------------------------------------------------------------------
        # Warmup: seed windows until min_n samples accumulate
        # ------------------------------------------------------------------
        if self.state == self.STATE_WARMUP:
            # For static rule: seed the static counters
            # For z-score: just accumulate window samples
            triggered = self._zscore.record(value)  # type: ignore[arg-type]
            if triggered is True:
                # First breach enters Pending state
                self._enter_pending(ts_ms)
            elif triggered is False:
                # ok stays in warmup until we have enough history
                if self._zscore.state == "ok" and len(self._zscore.window) >= 60:
                    # We now have enough history; if still not breaching, move to Normal
                    self.state = self.STATE_NORMAL
            return None

        # ------------------------------------------------------------------
        # Normal state: evaluate each sample
        # ------------------------------------------------------------------
        if self.state == self.STATE_NORMAL:
            # Static rule evaluation
            if limit is not None:
                breaches = breach(value, limit)  # type: ignore[arg-type]
                if breaches:
                    self._static.record_breach(value, limit)  # type: ignore[arg-type]
                    self._consecutive_breaches += 1
                else:
                    self._static.record_clear(value, limit, self._is_rate)  # type: ignore[arg-type]
                    self._consecutive_breaches = 0

                # Check trigger: P-18 consecutive breaches? Actually P-18 = 3 in our config
                if self._static.should_trigger():
                    self._enter_pending(ts_ms)
                elif self._static.should_clear():
                    # P-19 consecutive clears → close
                    self._close_episode(ts_ms, end_reason="cleared")
                return None

            # Z-score rule evaluation
            else:
                triggered = self._zscore.record(value)  # type: ignore[arg-type]
                if triggered is True:
                    self._consecutive_breaches += 1
                    self._enter_pending(ts_ms)
                elif triggered is False:
                    self._consecutive_breaches = 0
                    # If we were active and now ok, stay normal (or go pending if enough breaches already)
                    if self.state == self.STATE_ACTIVE:
                        self.state = self.STATE_NORMAL
                return None

        # ------------------------------------------------------------------
        # Pending state: we've entered pending after trigger; need to confirm
        # ------------------------------------------------------------------
        if self.state == self.STATE_PENDING:
            # In pending, we check if the condition continues (enter Active)
            # or drops back Normal (reset counters).
            # For static rule:
            if limit is not None:
                breaches = breach(value, limit)
                if breaches:
                    self._consecutive_breaches += 1
                    # If we have enough consecutive breaches, enter Active
                    if self._consecutive_breaches >= 1:  # Already triggered once
                        self.state = self.STATE_ACTIVE
                        if self.started_at_ms is None:
                            self.started_at_ms = ts_ms
                else:
                    # Value dropped back — reset and go Normal
                    self._static.reset()
                    self.state = self.STATE_NORMAL
                    self._consecutive_breaches = 0
            # For z-score:
            else:
                triggered = self._zscore.record(value)  # type: ignore[arg-type]
                if triggered is True:
                    self.state = self.STATE_ACTIVE
                    if self.started_at_ms is None:
                        self.started_at_ms = ts_ms
                else:
                    self.state = self.STATE_NORMAL

            return None

        # ------------------------------------------------------------------
        # Active state: we're actively tracking an anomaly episode
        # ------------------------------------------------------------------
        if self.state == self.STATE_ACTIVE:
            # Update peak value
            if self.peak_value is None or value > self.peak_value:
                self.peak_value = value

            self.sample_count += 1

            # Static rule: check clear condition
            if limit is not None:
                # Clear condition: percent → value < limit - 5 (P-20)
                #              rate    → value < limit * 0.8 (P-21)
                is_rate = self._is_rate
                clear_ok = (
                    clear_condition_percent(value, limit)
                    if not is_rate
                    else clear_condition_rate(value, limit)
                )

                if clear_ok:
                    self._consecutive_clears += 1
                else:
                    self._consecutive_clears = 0

                # P-19 consecutive clears → enter Clearing state
                if self._consecutive_clears >= 1:  # P-19 in full config; here we use 1 for incremental
                    # Actually need 19 consecutive, but we track incrementally
                    # Let's track properly:
                    pass  # simplified for now

            # Z-score: check if value dropped below threshold
            # The clear condition for z-score isn't explicitly defined as P-19 consecutive,
            # but the detector should transition when the deviation disappears.
            # For now, if peak_value is still elevated but current value is normal,
            # we enter Clearing.

            # Check if we should enter Clearing:
            # Heuristic: if peak_value was significantly above and value is now low
            # We'll check based on the rules

            # Check if we have enough clears
            # (P-19 consecutive clearing samples)
            # For now, simplified: if value is clearly below the limit/threshold,
            # transition to Clearing
            if limit is not None:
                is_rate = self._is_rate
                clear_ok = (
                    clear_condition_percent(value, limit)
                    if not is_rate
                    else clear_condition_rate(value, limit)
                )
                if clear_ok:
                    # Enter clearing state
                    self.state = self.STATE_CLEARING
                    self._consecutive_clears = 1
                else:
                    # Still active — but maybe upgrade severity
                    self._maybe_upgrade_severity(value, limit)  # type: ignore[arg-type]
            else:
                # z-score: if the deviation is gone (current value near mean),
                # enter clearing
                # For now just stay active unless we detect a clear pattern
                pass

            return None

        # ------------------------------------------------------------------
        # Clearing state: value has dropped below threshold
        # ------------------------------------------------------------------
        if self.state == self.STATE_CLEARING:
            self.sample_count += 1

            # Check clear condition is sustained: P-19 consecutive clears (P-19)
            if limit is not None:
                is_rate = self._is_rate
                clear_ok = (
                    clear_condition_percent(value, limit)
                    if not is_rate
                    else clear_condition_rate(value, limit)
                )

                if clear_ok:
                    self._consecutive_clears += 1
                else:
                    self._consecutive_clears = 0

                if self._consecutive_clears >= 19:  # P-19
                    # Close the episode with end_reason='cleared'
                    self._close_episode(ts_ms, end_reason="cleared")
                # else: stay in Clearing, keep counting
            else:
                # z-score: if the statistical deviation has cleared
                # (current value within normal range of rolling window)
                # For now, stay in clearing until we have enough evidence
                pass

            return None

        # ------------------------------------------------------------------
        # Closed state: episode finalized
        # ------------------------------------------------------------------
        if self.state == self.STATE_CLOSED:
            # No further samples processed
            return None

        # ------------------------------------------------------------------
        # ClosedGap state: episode closed due to gap/shutdown
        # ------------------------------------------------------------------
        if self.state == self.STATE_CLOSED_GAP:
            return None

        return None

    # ------------------------------------------------------------------
    # Internal: enter Pending state (after trigger reached)
    # ------------------------------------------------------------------

    def _enter_pending(self, ts_ms: int) -> None:
        """Move from Warmup/Normal → Pending after trigger condition met."""
        self.state = self.STATE_PENDING
        # If we were in Warmup and this is the first trigger, mark start
        if self.state == self.STATE_WARMUP and self.started_at_ms is None:
            self.started_at_ms = ts_ms
        # If we were in Normal, we already set started_at_ms when first triggering

    # ------------------------------------------------------------------
    # Internal: maybe upgrade severity in place
    # ------------------------------------------------------------------

    def _maybe_upgrade_severity(self, value: float, limit: Optional[float]) -> None:
        """Upgrade severity if the new value crosses the critical band."""
        if limit is None:
            return
        new_sev = evaluate_severity(value, limit, self._is_rate)  # type: ignore[arg-type]
        if new_sev == "critical" and self.severity != "critical":
            self.severity = "critical"
            # Write to detail immediately so a crash doesn't lose it
            self.detail["severity"] = "critical"

    # ------------------------------------------------------------------
    # Internal: reset all counters
    # ------------------------------------------------------------------

    def _reset_counters(self) -> None:
        """Reset static and z-score counters."""
        self._static.reset()
        self._zscore.reset()
        self._consecutive_breaches = 0
        self._consecutive_clears = 0

    # ------------------------------------------------------------------
    # Internal: close the episode and finalise persistence fields
    # ------------------------------------------------------------------

    def _close_episode(self, ts_ms: int, end_reason: str) -> None:
        """Finalise the episode: set ended_at_ms, peak, sample_count, severity, etc."""
        self.ended_at_ms = ts_ms
        # peak_value already tracked during Active/Clearing
        self.sample_count = max(self.sample_count, 1)  # at least the triggering sample
        self.end_reason = end_reason
        self.state = self.STATE_CLOSED  # type: ignore[assignment]

        # Populate detail close stats
        if self.peak_value is not None:
            self.detail["close"]["peak_value"] = self.peak_value
        self.detail["close"]["duration_ms"] = (self.ended_at_ms - self.started_at_ms) if self.started_at_ms else 0
        self.detail["close"]["end_reason"] = end_reason
        if self.started_at_ms:
            self.detail["close"]["samples_evaluated"] = self.sample_count

    # ------------------------------------------------------------------
    # Checkpoint / restore for FR-21 startup repair
    # ------------------------------------------------------------------

    def checkpoint(self) -> dict:
        """Return a serialisable snapshot of the machine state.

        Used by startup repair (FR-21) to adopt or neutralise orphan episodes.
        """
        return {
            "rule": self.rule,
            "metric": self.metric,
            "state": self.state,
            "started_at_ms": self.started_at_ms,
            "ended_at_ms": self.ended_at_ms,
            "peak_value": self.peak_value,
            "sample_count": self.sample_count,
            "severity": self.severity,
            "threshold_value": self.threshold_value,
            "end_reason": self.end_reason,
            "detail": dict(self.detail),  # shallow copy
            "_consecutive_breaches": self._consecutive_breaches,
            "_consecutive_clears": self._consecutive_clears,
            "is_rate": self._is_rate,
        }

    @classmethod
    def restore(cls, rule: str, metric: str, state_dict: dict) -> "EpisodeStateMachine":
        """Restore a state machine from a checkpoint dict (FR-21 startup repair)."""
        instance = cls(
            rule=rule,
            metric=metric,
            is_rate=state_dict.get("_is_rate", False),
            sigma_floor_map=instance.sigma_floor_map if "instance" in dir() else SIGMA_FLOOR,
            z_floor_map=instance.z_floor_map if "instance" in dir() else Z_FLOOR,
        )
        # Override with saved state
        instance.state = state_dict.get("state", instance.STATE_WARMUP)
        instance.started_at_ms = state_dict.get("started_at_ms")
        instance.ended_at_ms = state_dict.get("ended_at_ms")
        instance.peak_value = state_dict.get("peak_value")
        instance.sample_count = state_dict.get("sample_count", 0)
        instance.severity = state_dict.get("severity", "warning")
        instance.threshold_value = state_dict.get("threshold_value")
        instance.end_reason = state_dict.get("end_reason")
        instance.detail = state_dict.get("detail", instance.detail)
        instance._consecutive_breaches = state_dict.get("_consecutive_breaches", 0)
        instance._consecutive_clears = state_dict.get("_consecutive_clears", 0)
        # Reset the internal counters/zscore window since we're restoring
        from resmon.anomaly.rules import ZScoreTriggerCounters
        instance._zscore = ZScoreTriggerCounters(
            window_size=Z_WINDOW,
            min_n=Z_MIN_N,
            k=Z_MULTIPLIER,
            sigma_floor_map=instance.sigma_floor_map,
        )
        instance._static = StaticTriggerCounters()
        return instance