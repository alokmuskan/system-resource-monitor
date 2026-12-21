"""Episode state machine per (rule, metric) (ANOMALY_DETECTION.md §3, §4, §6.2, §7).

States: ``normal`` (counting consecutive breaches = the documented *Pending*), ``active`` (an
episode is open; consecutive clearing samples are counted = the documented *Clearing*).

* Trigger: P-18 consecutive breaching samples. ``started_at_ms`` is the sample that completed the
  trigger condition.
* Clear: P-19 consecutive samples satisfying the clear condition. A sample in the hysteresis band
  (below the limit but above the clear margin) resets the clear counter; a breach also resets it.
* ``ended_at_ms`` is the last *abnormal* sample, so time-to-clear is not counted as incident time.
* ``NULL`` values are skipped (counters unchanged). A gap resets counters, clears the z-score
  window and closes an open episode with ``collector_gap``.

The detector never touches SQLite: it reports through an :class:`EpisodeSink`, which the collector
implements with the repository and the tests implement in memory.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Protocol

from resmon.anomaly.rules import (
    ZScoreResult,
    ZScoreWindow,
    breach,
    clear_condition,
    escalate,
    is_rate,
    static_severity,
)
from resmon.api.schemas import mem_percent
from resmon.collector.metrics import Reading
from resmon.config import AnomalyConfig

log = logging.getLogger("resmon.anomaly")

METRICS: tuple[str, ...] = ("cpu", "memory", "disk_read", "disk_write", "net_sent", "net_recv")


def metric_values(reading: Reading | dict[str, Any]) -> dict[str, float | None]:
    """The six detector inputs; ``memory`` uses the same formula as the API (§2)."""
    get = reading.get if isinstance(reading, dict) else lambda key: getattr(reading, key)
    memory = mem_percent(get("mem_total_bytes"), get("mem_available_bytes"))
    return {
        "cpu": get("cpu_percent"),
        "memory": memory,
        "disk_read": get("disk_read_bps"),
        "disk_write": get("disk_write_bps"),
        "net_sent": get("net_sent_bps"),
        "net_recv": get("net_recv_bps"),
    }


def static_limits(config: AnomalyConfig) -> dict[str, float]:
    return {
        "cpu": config.cpu.threshold_pct,
        "memory": config.memory.threshold_pct,
        "disk_read": config.disk.read_threshold_bps,
        "disk_write": config.disk.write_threshold_bps,
        "net_sent": config.network.sent_threshold_bps,
        "net_recv": config.network.recv_threshold_bps,
    }


@dataclass
class Episode:
    """One continuous abnormal period for one (rule, metric) pair (§3)."""

    rule: str
    metric: str
    started_at_ms: int
    threshold_value: float
    peak_value: float
    severity: str
    detail: dict[str, Any]
    last_abnormal_ms: int
    sample_count: int = 1
    samples_at_last_abnormal: int = 1
    ended_at_ms: int | None = None
    end_reason: str | None = None
    event_id: int | None = None
    extra: dict[str, Any] = field(default_factory=dict)


class EpisodeSink(Protocol):
    def opened(self, episode: Episode) -> None: ...

    def progressed(self, episode: Episode) -> None: ...

    def closed(self, episode: Episode) -> None: ...


class MemorySink:
    """In-memory sink for tests and ``probe``-style dry runs."""

    def __init__(self) -> None:
        self.opened_episodes: list[Episode] = []
        self.closed_episodes: list[Episode] = []
        self.progress_calls = 0
        self._next_id = 1

    def opened(self, episode: Episode) -> None:
        episode.event_id = self._next_id
        self._next_id += 1
        self.opened_episodes.append(episode)

    def progressed(self, episode: Episode) -> None:
        self.progress_calls += 1

    def closed(self, episode: Episode) -> None:
        self.closed_episodes.append(episode)


class _Tracker:
    """Shared counting logic for one (rule, metric)."""

    rule = ""

    def __init__(self, metric: str, *, trigger_samples: int, clear_samples: int,
                 sink: EpisodeSink, params: dict[str, Any], platform: str) -> None:
        self.metric = metric
        self.trigger_samples = trigger_samples
        self.clear_samples = clear_samples
        self.sink = sink
        self.params = params
        self.platform = platform
        self.breach_count = 0
        self.clear_count = 0
        self.episode: Episode | None = None

    # -- hooks ---------------------------------------------------------------------------
    def _is_breach(self, value: float) -> bool:
        raise NotImplementedError

    def _is_clear(self, value: float) -> bool:
        raise NotImplementedError

    def _open(self, value: float, ts_ms: int) -> Episode:
        raise NotImplementedError

    def _severity(self, value: float) -> str:
        return "warning"

    # -- state machine --------------------------------------------------------------------
    @property
    def state(self) -> str:
        if self.episode is not None:
            return "clearing" if self.clear_count else "active"
        return "pending" if self.breach_count else "normal"

    def step(self, value: float, ts_ms: int) -> None:
        abnormal = self._is_breach(value)
        if self.episode is None:
            self.breach_count = self.breach_count + 1 if abnormal else 0
            if self.breach_count >= self.trigger_samples:
                self.episode = self._open(value, ts_ms)
                self.breach_count = 0
                self.clear_count = 0
                log.warning("anomaly opened rule=%s metric=%s value=%s threshold=%s",
                            self.rule, self.metric, value, self.episode.threshold_value)
                self.sink.opened(self.episode)
            return

        episode = self.episode
        episode.sample_count += 1
        changed = False
        if value > episode.peak_value:
            episode.peak_value = value
            changed = True
        severity = escalate(episode.severity, self._severity(value))
        if severity != episode.severity:
            episode.severity = severity
            changed = True

        if abnormal:
            episode.last_abnormal_ms = ts_ms
            episode.samples_at_last_abnormal = episode.sample_count
            self.clear_count = 0
        elif self._is_clear(value):
            self.clear_count += 1
        else:
            self.clear_count = 0  # hysteresis band: neither breaching nor clear

        if changed:
            self.sink.progressed(episode)
        if self.clear_count >= self.clear_samples:
            self.close("cleared", close_value=value)

    def close(self, end_reason: str, *, close_value: float | None = None) -> None:
        episode = self.episode
        if episode is None:
            return
        episode.ended_at_ms = episode.last_abnormal_ms
        episode.end_reason = end_reason
        episode.sample_count = episode.samples_at_last_abnormal
        episode.detail["close"] = {
            "value": close_value,
            "duration_ms": episode.ended_at_ms - episode.started_at_ms,
            "samples_evaluated": episode.sample_count,
            "end_reason": end_reason,
        }
        log.warning("anomaly closed rule=%s metric=%s reason=%s peak=%s",
                    self.rule, self.metric, end_reason, episode.peak_value)
        self.sink.closed(episode)
        self.episode = None
        self.breach_count = 0
        self.clear_count = 0

    def gap(self) -> None:
        self.close("collector_gap")
        self.breach_count = 0
        self.clear_count = 0


class StaticTracker(_Tracker):
    rule = "static_threshold"

    def __init__(self, metric: str, *, limit: float, margin_pct: float, margin_ratio: float,
                 **kwargs: Any) -> None:
        super().__init__(metric, **kwargs)
        self.limit = limit
        self.rate = is_rate(metric)
        self.margin_pct = margin_pct
        self.margin_ratio = margin_ratio

    def _is_breach(self, value: float) -> bool:
        return breach(value, self.limit)

    def _is_clear(self, value: float) -> bool:
        return clear_condition(value, self.limit, rate=self.rate, margin_pct=self.margin_pct,
                               margin_ratio=self.margin_ratio)

    def _severity(self, value: float) -> str:
        return static_severity(value, self.limit, rate=self.rate)

    def _open(self, value: float, ts_ms: int) -> Episode:
        return Episode(
            rule=self.rule,
            metric=self.metric,
            started_at_ms=ts_ms,
            threshold_value=self.limit,
            peak_value=value,
            severity=self._severity(value),
            last_abnormal_ms=ts_ms,
            detail={
                "rule": self.rule,
                "metric": self.metric,
                "params": {**self.params, "limit": self.limit},
                "trigger": {"value": value, "limit": self.limit,
                            "consecutive_samples": self.trigger_samples},
                "platform": self.platform,
            },
        )


class ZScoreTracker(_Tracker):
    rule = "zscore"

    def __init__(self, metric: str, *, window: ZScoreWindow, **kwargs: Any) -> None:
        super().__init__(metric, **kwargs)
        self.window = window
        self.last: ZScoreResult | None = None

    def step(self, value: float, ts_ms: int) -> None:
        self.last = self.window.evaluate(value)
        super().step(value, ts_ms)

    def _is_breach(self, value: float) -> bool:
        return self.last is not None and self.last.is_breach

    def _is_clear(self, value: float) -> bool:
        return not self._is_breach(value)

    def _open(self, value: float, ts_ms: int) -> Episode:
        result = self.last
        assert result is not None and result.mean is not None and result.stddev is not None
        threshold = result.mean + self.window.k * result.stddev
        return Episode(
            rule=self.rule,
            metric=self.metric,
            started_at_ms=ts_ms,
            threshold_value=max(threshold, self.window.min_value),
            peak_value=value,
            severity="warning",  # a statistical outlier is not automatically dangerous (§5.1)
            last_abnormal_ms=ts_ms,
            detail={
                "rule": self.rule,
                "metric": self.metric,
                "params": dict(self.params),
                "trigger": {
                    "value": value,
                    "mean": round(result.mean, 3),
                    "stddev": round(result.stddev, 3),
                    "z": None if result.z is None else round(result.z, 2),
                    "samples_in_window": result.samples_in_window,
                },
                "platform": self.platform,
            },
        )

    def gap(self) -> None:
        super().gap()
        self.window.clear()  # the pre-gap baseline describes a different workload (§6.2)


class Detector:
    """All twelve trackers (2 rules x 6 metrics) behind one ``process(reading)`` call."""

    def __init__(self, config: AnomalyConfig, sink: EpisodeSink, *, platform: str = "") -> None:
        self.sink = sink
        limits = static_limits(config)
        z = config.zscore
        floors = {
            "cpu": z.min_value.cpu, "memory": z.min_value.memory,
            "disk_read": z.min_value.disk_read, "disk_write": z.min_value.disk_write,
            "net_sent": z.min_value.net_sent, "net_recv": z.min_value.net_recv,
        }
        common = {
            "trigger_samples": config.trigger_samples,
            "clear_samples": config.clear_samples,
            "sink": sink,
            "platform": platform,
        }
        self.static: dict[str, StaticTracker] = {}
        self.zscore: dict[str, ZScoreTracker] = {}
        for metric in METRICS:
            self.static[metric] = StaticTracker(
                metric,
                limit=limits[metric],
                margin_pct=config.clear_margin_pct,
                margin_ratio=config.clear_margin_ratio,
                params={"trigger_samples": config.trigger_samples,
                        "clear_samples": config.clear_samples,
                        "clear_margin_pct": config.clear_margin_pct,
                        "clear_margin_ratio": config.clear_margin_ratio},
                **common,
            )
            self.zscore[metric] = ZScoreTracker(
                metric,
                window=ZScoreWindow(metric, window=z.window, min_samples=z.min_samples, k=z.k,
                                    min_value=floors[metric]),
                params={"k": z.k, "window": z.window, "min_samples": z.min_samples,
                        "min_value": floors[metric],
                        "trigger_samples": config.trigger_samples,
                        "clear_samples": config.clear_samples},
                **common,
            )

    def trackers(self) -> list[_Tracker]:
        return [*self.static.values(), *self.zscore.values()]

    def seed(self, rows: list[dict[str, Any]]) -> int:
        """Fill z-score windows from stored history (§6.2 restart rule); stops at the last gap."""
        start = 0
        for index, row in enumerate(rows):
            if row.get("is_gap"):
                start = index + 1
        seeded = 0
        for row in rows[start:]:
            for metric, value in metric_values(row).items():
                if value is not None:
                    self.zscore[metric].window.seed(value)
            seeded += 1
        return seeded

    def apply_static_config(self, config: AnomalyConfig) -> None:
        """Swap the editable static/hysteresis rules without a restart (v2 Phase 3).

        Open static-threshold episodes close with ``end_reason = "manual"`` and all static
        trigger/clear counters reset. Z-score windows, open z-score episodes, and z-score
        counters stay untouched; only the shared trigger/clear sample counts are updated.
        """
        limits = static_limits(config)
        for metric in METRICS:
            tracker = self.static[metric]
            if tracker.episode is not None:
                tracker.close("manual")
            tracker.breach_count = 0
            tracker.clear_count = 0
            tracker.limit = limits[metric]
            tracker.margin_pct = config.clear_margin_pct
            tracker.margin_ratio = config.clear_margin_ratio
            tracker.trigger_samples = config.trigger_samples
            tracker.clear_samples = config.clear_samples
            tracker.params = {
                "trigger_samples": config.trigger_samples,
                "clear_samples": config.clear_samples,
                "clear_margin_pct": config.clear_margin_pct,
                "clear_margin_ratio": config.clear_margin_ratio,
            }
            ztracker = self.zscore[metric]
            ztracker.trigger_samples = config.trigger_samples
            ztracker.clear_samples = config.clear_samples
            ztracker.params = {
                **ztracker.params,
                "trigger_samples": config.trigger_samples,
                "clear_samples": config.clear_samples,
            }

    def process(self, reading: Reading) -> None:
        if reading.is_gap:
            for tracker in self.trackers():
                tracker.gap()
            # CPU and memory are state, not deltas: still meaningful on a gap row, but the
            # baseline was just reset, so only accumulate them into the fresh window.
        values = metric_values(reading)
        for metric, value in values.items():
            if value is None:
                continue  # NULL neither advances nor resets the counters (§5)
            if reading.is_gap:
                self.zscore[metric].window.seed(value)
                continue
            self.static[metric].step(float(value), reading.ts_ms)
            self.zscore[metric].step(float(value), reading.ts_ms)

    def open_episodes(self) -> list[Episode]:
        return [t.episode for t in self.trackers() if t.episode is not None]

    def shutdown(self) -> None:
        """Process stop: finalize every open episode with ``shutdown_unknown`` (§7)."""
        for tracker in self.trackers():
            tracker.close("shutdown_unknown")
