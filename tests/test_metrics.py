"""Tests for resmon collector metrics (PsutilSource, Snapshot, Reading, collect)."""

from __future__ import annotations

from resmon.collector.metrics import (
    PsutilSource,
    Reading,
    Snapshot,
    SystemClock,
    collect,
    prime_cpu,
    resolve_sample_ts_ms,
)

# ---------------------------------------------------------------------------
# Prime CPU
# ---------------------------------------------------------------------------


def test_prime_cpu_returns_float() -> None:
    """prime_cpu returns a float from psutil."""
    source = PsutilSource()
    result = prime_cpu(source)
    assert isinstance(result, float)


# ---------------------------------------------------------------------------
# Snapshot construction
# ---------------------------------------------------------------------------


def test_snapshot_creates_all_fields() -> None:
    """Snapshot creates all expected fields."""
    snapshot = Snapshot(
        ts_ms=1000,
        monotonic_ns=2_000_000_000,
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
    assert snapshot.ts_ms == 1000
    assert snapshot.monotonic_ns == 2_000_000_000
    assert snapshot.cpu_percent == 15.0
    assert snapshot.mem_used_bytes == 13_244_854_272
    assert snapshot.swap_used_bytes == 1_233_907_712
    assert snapshot.disk_read_bytes == 1_000
    assert snapshot.disk_space_used_bytes == 145_770_913_792
    assert snapshot.net_sent_bytes == 1000


# ---------------------------------------------------------------------------
# Reading construction
# ---------------------------------------------------------------------------


def test_reading_creates_all_fields() -> None:
    """Reading creates all expected fields."""
    reading = Reading(
        ts_ms=1000,
        interval_ms=5000,
        cpu_percent=15.0,
        mem_total_bytes=16_857_817_088,
        mem_used_bytes=13_244_854_272,
        mem_available_bytes=3_607_277_568,
        swap_used_bytes=1_233_907_712,
        disk_read_bps=100.5,
        disk_write_bps=50.2,
        disk_space_used_bytes=145_770_913_792,
        disk_space_total_bytes=251_321_643_008,
        net_sent_bps=200.3,
        net_recv_bps=300.7,
        is_gap=False,
        availability={"cpu": "ok", "memory": "ok", "disk_io": "ok", "disk_space": "ok", "network": "ok"},
        errors=[],
    )
    assert reading.ts_ms == 1000
    assert reading.interval_ms == 5000
    assert reading.cpu_percent == 15.0
    assert reading.disk_read_bps == 100.5
    assert reading.is_gap == False


# ---------------------------------------------------------------------------
# resolve_sample_ts_ms (E-19 / D-024)
# ---------------------------------------------------------------------------


def test_resolve_sample_ts_ms_no_last() -> None:
    """No last ts_ms → returns wall_ms, no regression."""
    wall_ms, reg = resolve_sample_ts_ms(None, 1792879606084)
    assert wall_ms == 1792879606084
    assert reg == False


def test_resolve_sample_ts_ms_forward() -> None:
    """Wall clock after last → returns wall_ms, no regression."""
    last_ts = 1792879606080
    wall_ms = 1792879606084
    result_ts, reg = resolve_sample_ts_ms(last_ts, wall_ms)
    assert result_ts == wall_ms
    assert reg == False


def test_resolve_sample_ts_ms_regression() -> None:
    """Wall clock before last → clamp to last + 1, return regression flag."""
    last_ts = 1792879606084
    wall_ms = 1792879606080  # earlier than last
    result_ts, reg = resolve_sample_ts_ms(last_ts, wall_ms)
    assert result_ts == last_ts + 1
    assert reg == True


# ---------------------------------------------------------------------------
# collect() function
# ---------------------------------------------------------------------------


def test_collect_basic() -> None:
    """collect() produces a Snapshot with all metric groups."""
    source = PsutilSource()
    clock = SystemClock()
    snap = collect(
        source,
        clock=clock,
        disk_space_path="",
    )
    assert isinstance(snap, Snapshot)
    # All metric groups should be present (some may be ok, some may have status)
    for group in ("cpu", "memory", "disk_io", "disk_space", "network"):
        assert group in snap.availability


def test_collect_with_source_fixture() -> None:
    """collect() with a PsutilSource produces valid Snapshot."""
    source = PsutilSource()
    clock = SystemClock()
    snap = collect(source, clock=clock, disk_space_path="")
    assert snap is not None
    assert hasattr(snap, "ts_ms")
    assert hasattr(snap, "availability")


# ---------------------------------------------------------------------------
# Availability state transition logging
# ---------------------------------------------------------------------------


def test__record_transition() -> None:
    """_record logs transition only on status change."""
    from resmon.collector.metrics import _record

    availability: dict[str, str] = {}
    errors: list[str] = []
    availability_state: dict[str, str] = {}

    # First call: OK
    _record("cpu", "ok", None, availability, errors, availability_state)
    assert availability["cpu"] == "ok"
    assert "cpu" not in errors

    # Second call: still OK → no re-logging
    _record("cpu", "ok", None, availability, errors, availability_state)
    assert len(errors) == 0

    # Third call: error → logs transition
    _record("cpu", "error", "AccessDenied", availability, errors, availability_state)
    assert "cpu:AccessDenied" in errors
    assert availability["cpu"] == "error"


def test__capture_unsupported() -> None:
    """_capture handles NotImplementedError → unsupported."""
    from resmon.collector.metrics import _capture

    availability: dict[str, str] = {}
    errors: list[str] = []
    availability_state: dict[str, str] = {}

    # Mock reader that raises NotImplementedError
    class Reader:
        def __call__(self):
            raise NotImplementedError("platform unsupported")

    result = _capture("disk_io", Reader(), availability, errors, availability_state)
    assert result is None
    assert availability["disk_io"] == "unsupported"
    assert "disk_io:NotImplementedError" in errors


def test__capture_access_denied() -> None:
    """_capture handles AccessDenied → access_denied."""
    import psutil

    from resmon.collector.metrics import _capture

    availability: dict[str, str] = {}
    errors: list[str] = []
    availability_state: dict[str, str] = {}

    # Mock reader that raises AccessDenied
    class Reader:
        def __call__(self):
            raise psutil.AccessDenied("access denied")

    result = _capture("disk_io", Reader(), availability, errors, availability_state)
    assert result is None
    assert availability["disk_io"] == "access_denied"
    assert "disk_io:AccessDenied" in errors


def test__capture_generic_error() -> None:
    """_capture handles other exceptions → error."""
    from resmon.collector.metrics import _capture

    availability: dict[str, str] = {}
    errors: list[str] = []
    availability_state: dict[str, str] = {}

    # Mock reader that raises generic Exception
    class Reader:
        def __call__(self):
            raise RuntimeError("something broke")

    result = _capture("disk_io", Reader(), availability, errors, availability_state)
    assert result is None
    assert availability["disk_io"] == "error"
    assert "disk_io:RuntimeError" in errors


def test__capture_ok() -> None:
    """_capture successful read → ok status."""
    from resmon.collector.metrics import _capture

    availability: dict[str, str] = {}
    errors: list[str] = []
    availability_state: dict[str, str] = {}

    # Mock reader that returns a value
    call_count = [0]

    class Reader:
        def __call__(self):
            call_count[0] += 1
            return 42 if call_count[0] == 1 else None

    result = _capture("disk_io", Reader(), availability, errors, availability_state)
    assert result == 42
    assert availability["disk_io"] == "ok"
    assert len(errors) == 0