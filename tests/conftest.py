"""Shared fixtures and helpers for resmon tests."""

from __future__ import annotations

import time
from typing import Any

import pytest

from resmon.collector.metrics import PsutilSource, Reading, Snapshot, SystemClock
from resmon.collector.rates import derive
from resmon.config import load_config

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _snapshot(
    *,
    cpu_percent: float | None = 15.0,
    mem_total: int | None = 16_857_817_088,
    mem_used: int | None = 13_244_854_272,
    mem_avail: int | None = 3_607_277_568,
    swap_used: int | None = 1_233_907_712,
    disk_read: int | None = None,
    disk_write: int | None = None,
    disk_space_used: int | None = 145_770_913_792,
    disk_space_total: int | None = 251_321_643_008,
    net_sent: int | None = None,
    net_recv: int | None = None,
    ts_ms: int | None = None,
) -> Snapshot:
    """Build a minimal Snapshot for testing."""
    return Snapshot(
        ts_ms=ts_ms or int(time.time() * 1000),
        monotonic_ns=int(time.monotonic_ns()),
        cpu_percent=cpu_percent,
        mem_total_bytes=mem_total,
        mem_used_bytes=mem_used,
        mem_available_bytes=mem_avail,
        swap_used_bytes=swap_used,
        disk_read_bytes=disk_read,
        disk_write_bytes=disk_write,
        disk_space_used_bytes=disk_space_used,
        disk_space_total_bytes=disk_space_total,
        net_sent_bytes=net_sent,
        net_recv_bytes=net_recv,
        availability={"cpu": "ok", "memory": "ok", "disk_io": "ok", "disk_space": "ok", "network": "ok"},
        errors=[],
    )


def _reading(
    *,
    reading_ts_ms: int,
    interval_ms: int,
    cpu_percent: float | None = None,
    mem_total_bytes: int | None = None,
    mem_used_bytes: int | None = None,
    mem_available_bytes: int | None = None,
    swap_used_bytes: int | None = None,
    disk_read_bps: float | None = None,
    disk_write_bps: float | None = None,
    disk_space_used_bytes: int | None = None,
    disk_space_total_bytes: int | None = None,
    net_sent_bps: float | None = None,
    net_recv_bps: float | None = None,
    is_gap: bool = False,
    availability: dict[str, str] | None = None,
    errors: list[str] | None = None,
) -> Reading:
    """Build a minimal Reading for testing."""
    return Reading(
        ts_ms=reading_ts_ms,
        interval_ms=interval_ms,
        cpu_percent=cpu_percent,
        mem_total_bytes=mem_total_bytes,
        mem_used_bytes=mem_used_bytes,
        mem_available_bytes=mem_available_bytes,
        swap_used_bytes=swap_used_bytes,
        disk_read_bps=disk_read_bps,
        disk_write_bps=disk_write_bps,
        disk_space_used_bytes=disk_space_used_bytes,
        disk_space_total_bytes=disk_space_total_bytes,
        net_sent_bps=net_sent_bps,
        net_recv_bps=net_recv_bps,
        is_gap=is_gap,
        availability=availability or {"cpu": "ok", "memory": "ok", "disk_io": "ok", "disk_space": "ok", "network": "ok"},
        errors=errors or [],
    )


# ---------------------------------------------------------------------------
# Mocked PsutilSource for tests that don't need real psutil
# ---------------------------------------------------------------------------

class FakeSource:
    """A PsutilSource subclass that returns deterministic values for tests."""

    def __init__(self, **overrides):
        self._overrides = overrides

    def prime_cpu(self) -> float:
        return self._overrides.get("prime_cpu", 0.0)

    def cpu_percent(self) -> float:
        return self._overrides.get("cpu_percent", 15.0)

    def memory(self) -> tuple[int, int, int]:
        return (
            self._overrides.get("mem_total", 16_857_817_088),
            self._overrides.get("mem_used", 13_244_854_272),
            self._overrides.get("mem_avail", 3_607_277_568),
        )

    def swap_used(self) -> int:
        return self._overrides.get("swap_used", 1_233_907_712)

    def disk_io(self) -> tuple[int, int] | None:
        return (
            self._overrides.get("disk_read", 0),
            self._overrides.get("disk_write", 0),
        )

    def disk_usage(self, path: str) -> tuple[int, int]:
        return (
            self._overrides.get("disk_space_used", 145_770_913_792),
            self._overrides.get("disk_space_total", 251_321_643_008),
        )

    def net_io(self) -> tuple[int, int] | None:
        return (
            self._overrides.get("net_sent", 0),
            self._overrides.get("net_recv", 0),
        )


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def clock() -> SystemClock:
    """Provide a real SystemClock instance."""
    return SystemClock()


@pytest.fixture
def source() -> PsutilSource:
    """Provide a real PsutilSource instance (reads from live OS)."""
    return PsutilSource()


@pytest.fixture
def test_source() -> FakeSource:
    """Provide a deterministic TestPsutilSource for unit tests."""
    return FakeSource()


@pytest.fixture
def sample_snapshot(source: PsutilSource, clock: SystemClock) -> Snapshot:
    """Provide a real Snapshot from live system."""
    return __import__("resmon").collector.metrics.collect(
        source,
        clock=clock,
        disk_space_path="",
    )


@pytest.fixture
def config() -> Any:
    """Provide a loaded config, defaulting to 5 s interval."""
    cfg, _ = load_config()
    return cfg


@pytest.fixture
def config_1s() -> Any:
    """Provide a loaded config with 1 s interval."""
    cfg, _ = load_config(cli_overrides={"collector.interval_ms": 1000})
    return cfg


@pytest.fixture
def config_5s() -> Any:
    """Provide a loaded config with 5 s interval."""
    cfg, _ = load_config()
    return cfg


@pytest.fixture
def reading(sample_snapshot: Snapshot, source: PsutilSource) -> Reading:
    """Derive a Reading from a single snapshot (no previous)."""
    return derive(sample_snapshot, previous=None, configured_interval_ms=5000, gap_factor=3)


# ---------------------------------------------------------------------------
# Parameter providers
# ---------------------------------------------------------------------------


def _readings(count: int, interval_ms: int = 5000) -> list[Reading]:
    """Generate ``count`` readings using a mocked collector loop."""
    from resmon.collector.runner import OverheadMeter, SamplingSession

    session = SamplingSession(
        source=FakeSource(
            cpu_percent=15.0,
            mem_total=16_857_817_088,
            mem_used=13_244_854_272,
            mem_avail=3_607_277_568,
            swap_used=1_233_907_712,
            disk_read=0,
            disk_write=0,
            disk_space_used=145_770_913_792,
            disk_space_total=251_321_643_008,
            net_sent=0,
            net_recv=0,
        ),
        clock=SystemClock(),
        configured_interval_ms=interval_ms,
        gap_factor=3,
        disk_space_path="",
    )
    session.start()
    meter = OverheadMeter(interval_ms)
    readings: list[Reading] = []
    for _ in range(count):
        meter.begin()
        reading = session.tick()
        meter.end()
        readings.append(reading)
    return readings


# ---------------------------------------------------------------------------
# Temporarily patch psutil for isolated unit tests
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _patch_psutil(monkeypatch: pytest.MonkeyPatch, source: PsutilSource, request) -> None:
    """Patch PsutilSource methods where tests need deterministic values.

    Individual tests can override specific methods via ``monkeypatch.setattr``
    on the ``source`` fixture, or use the ``test_source`` fixture instead.
    """
    # By default, don't patch — let tests use real PsutilSource or test_source
    # Only patch if the test explicitly requests it via ``pytest.param(..., marks=pytest.mark.psutil_patch)``


# ---------------------------------------------------------------------------
# Deterministic collector doubles (no real time, no real psutil)
# ---------------------------------------------------------------------------

BASE_WALL_MS = 1_800_000_000_000


class FakeClock:
    """Monotonic time jumps straight to each deadline, so a 100-tick run takes milliseconds."""

    def __init__(self, wall_ms: int = BASE_WALL_MS) -> None:
        self.mono_ns = 0
        self.wall_base = wall_ms

    def monotonic_ns(self) -> int:
        return self.mono_ns

    def wall_ms(self) -> int:
        return self.wall_base + self.mono_ns // 1_000_000

    def wait_until(self, deadline_ns: int) -> None:
        self.mono_ns = max(self.mono_ns, deadline_ns)


class ScriptedSource:
    """CPU follows a script (last value repeats); counters grow at fixed rates per call."""

    def __init__(self, cpu: list[float] | None = None, *, mem_total: int = 16 * 1024**3,
                 mem_avail: int = 8 * 1024**3, disk_step: int = 1024 * 1024,
                 net_step: int = 64 * 1024) -> None:
        self.cpu = list(cpu or [10.0])
        self.calls = 0
        self.mem_total = mem_total
        self.mem_avail = mem_avail
        self.disk_step = disk_step
        self.net_step = net_step
        self._counter = 0

    def prime_cpu(self) -> float:
        return 0.0

    def cpu_percent(self) -> float:
        value = self.cpu[min(self.calls, len(self.cpu) - 1)]
        self.calls += 1
        self._counter += 1
        return value

    def memory(self) -> tuple[int, int, int]:
        return self.mem_total, self.mem_total - self.mem_avail, self.mem_avail

    def swap_used(self) -> int:
        return 0

    def disk_io(self) -> tuple[int, int]:
        return self._counter * self.disk_step, self._counter * self.disk_step

    def disk_usage(self, path: str) -> tuple[int, int]:
        return 100 * 1024**3, 400 * 1024**3

    def net_io(self) -> tuple[int, int]:
        return self._counter * self.net_step, self._counter * self.net_step


def make_config(tmp_path, **overrides: Any):
    """A Config whose database and log live under ``tmp_path``."""
    cli = {
        "storage.path": str(tmp_path / "resmon.db"),
        "logging.path": str(tmp_path / "resmon.log"),
        "server.hosts_dir": str(tmp_path / "hosts"),
        **overrides,
    }
    cfg, _ = load_config(tmp_path / "absent.toml", cli, environ={})
    return cfg


@pytest.fixture(autouse=True)
def _close_test_connections(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch):
    """Close every SQLite connection a test opened via ``connect`` (avoids ResourceWarnings).

    Only the test module's own ``connect`` name is wrapped; product code keeps the real function
    and must close its connections itself, so a leak there would still surface.
    """
    from resmon.storage import db as db_module

    opened: list[Any] = []
    if getattr(request.module, "connect", None) is db_module.connect:
        def tracked(*args: Any, **kwargs: Any):
            con = db_module.connect(*args, **kwargs)
            opened.append(con)
            return con

        monkeypatch.setattr(request.module, "connect", tracked)
    yield
    for con in opened:
        con.close()
