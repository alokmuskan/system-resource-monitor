"""Anomaly detection (ANOMALY_DETECTION.md §4-§7): state machine, hysteresis, severity, z-score."""

from __future__ import annotations

from dataclasses import replace

import pytest

from resmon.anomaly.detector import Detector, MemorySink, metric_values
from resmon.anomaly.rules import ZScoreWindow, clear_condition, static_severity
from resmon.collector.metrics import Reading
from resmon.config import AnomalyConfig, Config

GIB = 1024**3
MIB = 1024**2
T0 = 1_800_000_000_000


def reading(i: int, cpu: float | None = 10.0, *, mem_pct: float = 50.0, disk_read: float = 0.0,
            is_gap: bool = False) -> Reading:
    total = 16 * GIB
    return Reading(
        ts_ms=T0 + i * 1000, interval_ms=1000, cpu_percent=cpu,
        mem_total_bytes=total, mem_used_bytes=int(total * mem_pct / 100),
        mem_available_bytes=int(total * (100 - mem_pct) / 100), swap_used_bytes=0,
        disk_read_bps=None if is_gap else disk_read, disk_write_bps=None if is_gap else 0.0,
        disk_space_used_bytes=None, disk_space_total_bytes=None,
        net_sent_bps=None if is_gap else 0.0, net_recv_bps=None if is_gap else 0.0,
        is_gap=is_gap, availability={}, errors=[],
    )


def run(cpu_values: list[float | None], config: AnomalyConfig | None = None,
        gaps: set[int] = frozenset()) -> tuple[Detector, MemorySink]:
    sink = MemorySink()
    detector = Detector(config or AnomalyConfig(), sink)
    for i, cpu in enumerate(cpu_values):
        detector.process(reading(i, cpu, is_gap=i in gaps))
    return detector, sink


def static_cpu(sink: MemorySink, *, closed: bool = True):
    episodes = sink.closed_episodes if closed else sink.opened_episodes
    return [e for e in episodes if e.rule == "static_threshold" and e.metric == "cpu"]


# --------------------------------------------------------------------------- rules


def test_clear_condition_percent_and_rate_margins() -> None:
    assert clear_condition(79.9, 85, rate=False)
    assert not clear_condition(80.0, 85, rate=False)  # strictly below limit - 5
    assert clear_condition(15.9 * MIB, 20 * MIB, rate=True)
    assert not clear_condition(16 * MIB, 20 * MIB, rate=True)  # strictly below 0.8 x limit


def test_static_severity_bands() -> None:
    assert static_severity(94.9, 85, rate=False) == "warning"
    assert static_severity(95.0, 85, rate=False) == "critical"
    assert static_severity(39 * MIB, 20 * MIB, rate=True) == "warning"
    assert static_severity(40 * MIB, 20 * MIB, rate=True) == "critical"


# --------------------------------------------------------------------------- static rule


def test_trigger_needs_three_consecutive_breaches() -> None:
    _, sink = run([10, 90, 90, 10, 90, 90, 10, 10])
    assert static_cpu(sink, closed=False) == []


def test_value_exactly_at_limit_triggers_and_start_is_completing_sample() -> None:
    _, sink = run([10, 85, 85, 85])
    [episode] = static_cpu(sink, closed=False)
    assert episode.started_at_ms == T0 + 3 * 1000  # the sample that completed the trigger
    assert episode.threshold_value == 85.0


def test_one_injected_overload_gives_exactly_one_episode() -> None:
    """Phase 3 gate: a sustained overload with noise is one auditable episode, not several."""
    load = [10] * 5 + [99, 97, 92, 99, 88, 98, 99, 96, 97, 99] + [10] * 10
    _, sink = run(load)
    episodes = static_cpu(sink)
    assert len(episodes) == 1
    episode = episodes[0]
    assert episode.end_reason == "cleared"
    assert episode.peak_value == 99
    assert episode.started_at_ms == T0 + 7 * 1000
    assert episode.ended_at_ms == T0 + 14 * 1000  # last abnormal sample, not the clearing one
    assert episode.detail["close"]["duration_ms"] == 7000
    assert episode.sample_count == 8


def test_clear_needs_five_samples_below_margin_and_band_resets() -> None:
    # 82 is below the 85 limit but not below the 80 clear margin: it must reset the counter.
    load = [90, 90, 90] + [10, 10, 10, 10, 82] + [10, 10, 10, 10]
    _, sink = run(load)
    assert static_cpu(sink) == []  # still open: only 4 clear samples after the band value
    _, sink = run(load + [10])
    assert len(static_cpu(sink)) == 1


def test_severity_escalates_and_never_downgrades() -> None:
    _, sink = run([86, 86, 86, 97, 86, 86] + [10] * 5)
    [episode] = static_cpu(sink)
    assert episode.severity == "critical"
    assert sink.progress_calls >= 1


def test_null_values_neither_advance_nor_reset_counters() -> None:
    _, sink = run([90, None, 90, None, 90])
    assert len(static_cpu(sink, closed=False)) == 1


def test_gap_closes_open_episode_with_collector_gap() -> None:
    detector, sink = run([90, 90, 90, 90, 90], gaps={4})
    [episode] = static_cpu(sink)
    assert episode.end_reason == "collector_gap"
    assert episode.ended_at_ms == T0 + 3 * 1000
    assert detector.static["cpu"].breach_count == 0


def test_shutdown_closes_open_episodes() -> None:
    detector, sink = run([90, 90, 90])
    detector.shutdown()
    [episode] = static_cpu(sink)
    assert episode.end_reason == "shutdown_unknown"
    assert detector.open_episodes() == []


def test_memory_and_rate_metrics_use_their_own_limits() -> None:
    sink = MemorySink()
    detector = Detector(AnomalyConfig(), sink)
    for i in range(3):
        detector.process(reading(i, 10, mem_pct=95.0, disk_read=45 * MIB))
    metrics = {(e.rule, e.metric): e for e in sink.opened_episodes}
    assert metrics[("static_threshold", "memory")].severity == "warning"
    assert metrics[("static_threshold", "disk_read")].severity == "critical"  # >= 2 x 20 MiB/s


def test_metric_values_memory_uses_api_formula() -> None:
    values = metric_values(reading(0, 12.5, mem_pct=75.0))
    assert values["cpu"] == 12.5
    assert values["memory"] == 75.0


def test_configured_trigger_and_clear_counts_are_honoured() -> None:
    config = replace(AnomalyConfig(), trigger_samples=1, clear_samples=1)
    _, sink = run([90, 10], config=config)
    assert len(static_cpu(sink)) == 1


# --------------------------------------------------------------------------- z-score


def test_zscore_window_not_evaluable_until_min_samples() -> None:
    window = ZScoreWindow("cpu", window=300, min_samples=60, k=3.0, min_value=25.0)
    for i in range(60):  # the first 60 values only build the baseline
        assert window.evaluate(10.0 + (i % 5)).status == "not_evaluable"
    assert len(window) == 60
    assert window.evaluate(10.0).status == "ok"


def test_zscore_flat_series_is_not_evaluable() -> None:
    window = ZScoreWindow("cpu", window=300, min_samples=60, k=3.0, min_value=25.0)
    for _ in range(100):
        window.evaluate(5.0)
    assert window.evaluate(90.0).status == "not_evaluable"  # sigma below the C-02 floor


def test_zscore_spike_needs_material_magnitude() -> None:
    window = ZScoreWindow("cpu", window=300, min_samples=60, k=3.0, min_value=25.0)
    for i in range(100):
        window.evaluate(3.0 + (i % 3))
    small = window.evaluate(20.0)  # huge z, but below the 25 % floor
    assert small.z is not None and small.z > 3 and small.status == "ok"
    big = window.evaluate(60.0)
    assert big.status == "breach"


def test_zscore_episode_records_baseline_statistics() -> None:
    noisy = [5.0 + (i % 7) for i in range(80)]
    _, sink = run(noisy + [70, 72, 74])
    [episode] = [e for e in sink.opened_episodes if e.rule == "zscore" and e.metric == "cpu"]
    assert episode.severity == "warning"
    trigger = episode.detail["trigger"]
    assert trigger["z"] >= 3 and trigger["samples_in_window"] >= 60
    assert episode.threshold_value == pytest.approx(
        max(trigger["mean"] + 3 * trigger["stddev"], 25.0), abs=0.01)


def test_gap_clears_zscore_window() -> None:
    detector, _ = run([5.0 + (i % 7) for i in range(80)], gaps={79})
    assert len(detector.zscore["cpu"].window) == 1  # only the gap row's CPU value


def test_seed_starts_after_last_stored_gap() -> None:
    detector = Detector(AnomalyConfig(), MemorySink())
    rows = [{"cpu_percent": 10.0, "is_gap": i == 5, "mem_total_bytes": None,
             "mem_available_bytes": None, "disk_read_bps": None, "disk_write_bps": None,
             "net_sent_bps": None, "net_recv_bps": None} for i in range(20)]
    assert detector.seed(rows) == 14
    assert len(detector.zscore["cpu"].window) == 14


def test_detector_built_from_full_config() -> None:
    detector = Detector(Config().anomaly, MemorySink(), platform="test")
    assert len(detector.trackers()) == 12
    assert detector.static["net_recv"].limit == 5 * MIB
