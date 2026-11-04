"""Tests for rate derivation (resmon.collector.rates)."""

from __future__ import annotations

from datetime import UTC, datetime

from resmon.api.schemas import disk_space_percent, iso_from_ms, mem_percent, sample_payload
from resmon.collector.metrics import Reading, Snapshot
from resmon.collector.rates import RATE_CEILING_BPS, _clamp_percent, _rate, derive

# ---------------------------------------------------------------------------
# _clamp_percent tests
# ---------------------------------------------------------------------------


def test_clamp_percent_ok() -> None:
    """Valid percent passes through."""
    result = _clamp_percent(50.0, [])
    assert result == 50.0


def test_clamp_percent_above_100() -> None:
    """Percent above 100 is clamped to 100."""
    result = _clamp_percent(150.0, [])
    assert result == 100.0


def test_clamp_percent_below_0() -> None:
    """Percent below 0 is clamped to 0."""
    result = _clamp_percent(-10.0, [])
    assert result == 0.0


def test_clamp_percent_none() -> None:
    """None returns None."""
    result = _clamp_percent(None, [])
    assert result is None


def test_clamp_percent_nonfinite() -> None:
    """Non-finite value is clamped to 0 (with debug log)."""
    result = _clamp_percent(float("nan"), [])
    assert result == 0.0


# ---------------------------------------------------------------------------
# _rate tests
# ---------------------------------------------------------------------------


def test_rate_no_previous() -> None:
    """Previous=None returns None (no counter history)."""
    result = _rate(current=1000, previous=None, dt_ns=1_000_000_000, metric="disk_read", errors=[])
    assert result is None


def test_rate_counter_reset() -> None:
    """Negative delta logs counter_reset and returns 0.0."""
    errors: list[str] = []
    result = _rate(current=500, previous=1000, dt_ns=1_000_000_000, metric="disk_write", errors=errors)
    assert result == 0.0
    assert "disk_write:counter_reset" in errors


def test_rate_finite_valid() -> None:
    """Valid delta produces finite positive rate."""
    errors: list[str] = []
    result = _rate(current=2_000_000_000, previous=1_000_000_000, dt_ns=1_000_000_000, metric="disk_read", errors=errors)
    assert result is not None
    assert result > 0
    assert "disk_read:rate_invalid" not in errors


def test_rate_above_ceiling() -> None:
    """Rate above ceiling is clipped with rate_clamped log."""
    errors: list[str] = []
    # 10 GiB/s = RATE_CEILING_BPS; test with slightly above
    huge = RATE_CEILING_BPS + 1_000_000_000
    result = _rate(current=huge, previous=0, dt_ns=1_000_000_000, metric="disk_read", errors=errors)
    assert result == float(RATE_CEILING_BPS)
    assert "disk_read:rate_clamped" in errors


def test_rate_nonfinite() -> None:
    """Non-finite rate returns None."""
    errors: list[str] = []
    result = _rate(current=float("inf"), previous=0, dt_ns=1_000_000_000, metric="disk_read", errors=errors)
    assert result is None
    assert "disk_read:rate_invalid" in errors


# ---------------------------------------------------------------------------
# derive tests - first tick (previous=None)
# ---------------------------------------------------------------------------


def test_derive_first_tick() -> None:
    """First tick (previous=None): rates are NULL, is_gap=0."""
    snapshot = Snapshot(
        ts_ms=int(datetime.now(tz=UTC).timestamp() * 1000),
        monotonic_ns=int(datetime.now(tz=UTC).timestamp() * 1e9),
        cpu_percent=15.0,
        mem_total_bytes=16_857_817_088,
        mem_used_bytes=13_244_854_272,
        mem_available_bytes=3_607_277_568,
        swap_used_bytes=1_233_907_712,
        disk_read_bytes=1_000,
        disk_write_bytes=500,
        disk_space_used_bytes=145_770_913_792,
        disk_space_total_bytes=251_321_643_008,
        net_sent_bytes=1000,
        net_recv_bytes=2000,
        availability={"cpu": "ok", "memory": "ok", "disk_io": "ok", "disk_space": "ok", "network": "ok"},
        errors=[],
    )
    reading = derive(snapshot, previous=None, configured_interval_ms=5000, gap_factor=3)
    assert reading.interval_ms == 5000
    assert reading.is_gap == False
    assert reading.cpu_percent == 15.0
    assert reading.disk_read_bps is None
    assert reading.disk_write_bps is None
    assert reading.net_sent_bps is None
    assert reading.net_recv_bps is None


# ---------------------------------------------------------------------------
# derive tests - subsequent ticks
# ---------------------------------------------------------------------------


def test_derive_subsequent_tick() -> None:
    """Subsequent tick: rates computed from two snapshots."""
    snapshot1 = Snapshot(
        ts_ms=1000,
        monotonic_ns=1_000_000_000,
        cpu_percent=15.0,
        mem_total_bytes=16_857_817_088,
        mem_used_bytes=13_244_854_272,
        mem_available_bytes=3_607_277_568,
        swap_used_bytes=1_233_907_712,
        disk_read_bytes=1_000,
        disk_write_bytes=500,
        disk_space_used_bytes=145_770_913_792,
        disk_space_total_bytes=251_321_643_008,
        net_sent_bytes=1000,
        net_recv_bytes=2000,
        availability={"cpu": "ok", "memory": "ok", "disk_io": "ok", "disk_space": "ok", "network": "ok"},
        errors=[],
    )
    snapshot2 = Snapshot(
        ts_ms=6000,
        monotonic_ns=6_000_000_000,
        cpu_percent=20.0,
        mem_total_bytes=16_857_817_088,
        mem_used_bytes=13_500_000_000,
        mem_available_bytes=3_357_277_568,
        swap_used_bytes=1_233_907_712,
        disk_read_bytes=5_000,
        disk_write_bytes=2_000,
        disk_space_used_bytes=145_770_913_792,
        disk_space_total_bytes=251_321_643_008,
        net_sent_bytes=5000,
        net_recv_bytes=8000,
        availability={"cpu": "ok", "memory": "ok", "disk_io": "ok", "disk_space": "ok", "network": "ok"},
        errors=[],
    )
    reading = derive(snapshot2, previous=snapshot1, configured_interval_ms=5000, gap_factor=3)
    assert reading.interval_ms == 5000  # measured delta rounded
    assert reading.is_gap == False
    assert reading.disk_read_bps is not None
    assert reading.disk_write_bps is not None
    assert reading.net_sent_bps is not None
    assert reading.net_recv_bps is not None


def test_derive_gap_too_large() -> None:
    """dt > gap_factor * interval triggers is_gap=1 and rates NULL."""
    snapshot1 = Snapshot(
        ts_ms=1000,
        monotonic_ns=1_000_000_000,
        cpu_percent=15.0,
        mem_total_bytes=16_857_817_088,
        mem_used_bytes=13_244_854_272,
        mem_available_bytes=3_607_277_568,
        swap_used_bytes=1_233_907_712,
        disk_read_bytes=1_000,
        disk_write_bytes=500,
        disk_space_used_bytes=145_770_913_792,
        disk_space_total_bytes=251_321_643_008,
        net_sent_bytes=1000,
        net_recv_bytes=2000,
        availability={"cpu": "ok", "memory": "ok", "disk_io": "ok", "disk_space": "ok", "network": "ok"},
        errors=[],
    )
    # gap_factor=3, interval=5000ms → threshold = 15_000_000_000 ns
    snapshot2 = Snapshot(
        ts_ms=1000,
        monotonic_ns=30_000_000_001,  # 30+ seconds, exceeds 15 s threshold
        cpu_percent=20.0,
        mem_total_bytes=16_857_817_088,
        mem_used_bytes=13_500_000_000,
        mem_available_bytes=3_357_277_568,
        swap_used_bytes=1_233_907_712,
        disk_read_bytes=5_000,
        disk_write_bytes=2_000,
        disk_space_used_bytes=145_770_913_792,
        disk_space_total_bytes=251_321_643_008,
        net_sent_bytes=5000,
        net_recv_bytes=8000,
        availability={"cpu": "ok", "memory": "ok", "disk_io": "ok", "disk_space": "ok", "network": "ok"},
        errors=[],
    )
    reading = derive(snapshot2, previous=snapshot1, configured_interval_ms=5000, gap_factor=3)
    assert reading.is_gap == True
    assert reading.disk_read_bps is None
    assert reading.disk_write_bps is None
    assert reading.net_sent_bps is None
    assert reading.net_recv_bps is None


def test_derive_gap_non_positive_dt() -> None:
    """dt <= 0 triggers is_gap=1 and rates NULL."""
    snapshot1 = Snapshot(
        ts_ms=1000,
        monotonic_ns=1_000_000_000,
        cpu_percent=15.0,
        mem_total_bytes=16_857_817_088,
        mem_used_bytes=13_244_854_272,
        mem_available_bytes=3_607_277_568,
        swap_used_bytes=1_233_907_712,
        disk_read_bytes=1_000,
        disk_write_bytes=500,
        disk_space_used_bytes=145_770_913_792,
        disk_space_total_bytes=251_321_643_008,
        net_sent_bytes=1000,
        net_recv_bytes=2000,
        availability={"cpu": "ok", "memory": "ok", "disk_io": "ok", "disk_space": "ok", "network": "ok"},
        errors=[],
    )
    snapshot2 = Snapshot(
        ts_ms=1000,
        monotonic_ns=1_000_000_000,  # same ns → non-positive dt
        cpu_percent=20.0,
        mem_total_bytes=16_857_817_088,
        mem_used_bytes=13_500_000_000,
        mem_available_bytes=3_357_277_568,
        swap_used_bytes=1_233_907_712,
        disk_read_bytes=5_000,
        disk_write_bytes=2_000,
        disk_space_used_bytes=145_770_913_792,
        disk_space_total_bytes=251_321_643_008,
        net_sent_bytes=5000,
        net_recv_bytes=8000,
        availability={"cpu": "ok", "memory": "ok", "disk_io": "ok", "disk_space": "ok", "network": "ok"},
        errors=[],
    )
    reading = derive(snapshot2, previous=snapshot1, configured_interval_ms=5000, gap_factor=3)
    assert reading.is_gap == True
    assert reading.disk_read_bps is None


# ---------------------------------------------------------------------------
# API schema tests
# ---------------------------------------------------------------------------


def test_sample_payload_has_all_fields() -> None:
    """sample_payload produces all API Sample keys."""
    reading = Reading(
        ts_ms=1792879606084,
        interval_ms=5000,
        cpu_percent=16.3,
        mem_total_bytes=16857817088,
        mem_used_bytes=13244854272,
        mem_available_bytes=3612962816,
        swap_used_bytes=1236881408,
        disk_read_bps=None,
        disk_write_bps=None,
        disk_space_used_bytes=145770913792,
        disk_space_total_bytes=251321643008,
        net_sent_bps=None,
        net_recv_bps=None,
        is_gap=False,
        availability={"cpu": "ok", "memory": "ok", "disk_io": "ok", "disk_space": "ok", "network": "ok"},
        errors=[],
    )
    payload = sample_payload(reading)
    expected_keys = [
        "ts_ms", "ts_iso", "interval_ms", "is_gap", "cpu_percent",
        "mem_total_bytes", "mem_used_bytes", "mem_available_bytes",
        "mem_percent", "swap_used_bytes", "disk_read_bps", "disk_write_bps",
        "disk_space_used_bytes", "disk_space_total_bytes", "disk_space_percent",
        "net_sent_bps", "net_recv_bps", "availability",
        "cpu_per_core", "ctx_switches_ps", "interrupts_ps", "soft_interrupts_ps", "syscalls_ps", "process_count",
    ]
    assert set(payload.keys()) == set(expected_keys)


def test_sample_payload_cpu_rounded() -> None:
    """cpu_percent is rounded to 1 decimal."""
    reading = Reading(
        ts_ms=1792879606084,
        interval_ms=5000,
        cpu_percent=16.33333333,
        mem_total_bytes=16857817088,
        mem_used_bytes=13244854272,
        mem_available_bytes=3612962816,
        swap_used_bytes=1236881408,
        disk_read_bps=None,
        disk_write_bps=None,
        disk_space_used_bytes=145770913792,
        disk_space_total_bytes=251321643008,
        net_sent_bps=None,
        net_recv_bps=None,
        is_gap=False,
        availability={"cpu": "ok", "memory": "ok", "disk_io": "ok", "disk_space": "ok", "network": "ok"},
        errors=[],
    )
    payload = sample_payload(reading)
    assert payload["cpu_percent"] == 16.3


def test_iso_from_ms() -> None:
    """ISO timestamp from ms is correct."""
    result = iso_from_ms(1792879606084)
    assert result == "2026-10-24T22:06:46.084Z"


def test_mem_percent() -> None:
    """mem_percent computes correctly."""
    result = mem_percent(16857817088, 3612962816)
    assert result == 78.6


def test_disk_space_percent() -> None:
    """disk_space_percent computes correctly."""
    result = disk_space_percent(145770913792, 251321643008)
    assert result == 58.0