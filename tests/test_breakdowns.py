"""Phase 5: live per-volume and per-adapter breakdowns (collector helper, API, demo, auth)."""

from __future__ import annotations

import contextlib
import threading
import time
from collections.abc import Iterator
from typing import Any

import psutil
import pytest
from conftest import make_config
from fastapi.testclient import TestClient
from test_auth_demo import PASSWORD, make_auth

from resmon.api.app import create_app
from resmon.api.demo import DemoData
from resmon.collector.breakdowns import (
    GAP,
    NOT_COLLECTING,
    WARMING_UP,
    BreakdownMonitor,
    InterfaceRates,
    scan_volumes,
)
from resmon.collector.runner import DISK_SPACE_EVERY_N_TICKS
from resmon.storage.db import SCHEMA_VERSION

GIB = 1024**3
SEC = 1_000_000_000
REAL_MOUNT = "Z:\\REAL-MOUNT-ONLY"
REAL_ADAPTER = "REAL-ADAPTER-ONLY"


class FakeSource:
    def __init__(self) -> None:
        self.parts: list[tuple[str, str, str]] = [
            ("C:\\", "NTFS", "rw,fixed"),
            (REAL_MOUNT, "NTFS", "rw,fixed"),
            ("E:\\", "", "cdrom"),
            ("F:\\", "FAT32", "rw,removable"),
            ("G:\\", "NTFS", "rw,fixed"),
            ("C:\\", "NTFS", "rw,fixed"),  # duplicate entry
        ]
        self.usage: dict[str, Any] = {
            "C:\\": (100 * GIB, 25 * GIB, 75 * GIB),
            REAL_MOUNT: (200 * GIB, 150 * GIB, 50 * GIB),
            "F:\\": (0, 0, 0),  # empty card reader
            "G:\\": OSError("device not ready"),
        }
        self.usage_calls: list[str] = []
        self.counters: dict[str, tuple[int, int]] = {REAL_ADAPTER: (1000, 5000), "lo": (0, 0)}
        self.parts_error: BaseException | None = None
        self.nic_error: BaseException | None = None
        self.block: threading.Event | None = None

    def partitions(self) -> list[tuple[str, str, str]]:
        if self.parts_error is not None:
            raise self.parts_error
        return list(self.parts)

    def disk_usage(self, path: str) -> tuple[int, int, int]:
        self.usage_calls.append(path)
        if self.block is not None:
            self.block.wait(10)
        value = self.usage[path]
        if isinstance(value, BaseException):
            raise value
        return value

    def net_io_pernic(self) -> dict[str, tuple[int, int]]:
        if self.nic_error is not None:
            raise self.nic_error
        return dict(self.counters)


class FakeTime:
    def __init__(self) -> None:
        self.ns = 10 * SEC
        self.ms = 1_800_000_000_000

    def monotonic_ns(self) -> int:
        return self.ns

    def wall_ms(self) -> int:
        return self.ms

    def advance(self, seconds: float) -> None:
        self.ns += int(seconds * SEC)
        self.ms += int(seconds * 1000)


def make_monitor(source: FakeSource, clock: FakeTime, interval_ms: int = 1000) -> BreakdownMonitor:
    return BreakdownMonitor(interval_ms=interval_ms, gap_factor=3, source=source,
                            monotonic_ns=clock.monotonic_ns, wall_ms=clock.wall_ms)


# --------------------------------------------------------------------------- volumes


def test_scan_volumes_skips_optical_failing_and_empty_mounts() -> None:
    source = FakeSource()
    volumes, skipped = scan_volumes(source)
    assert [v["device"] for v in volumes] == ["C:\\", REAL_MOUNT]
    assert "E:\\" not in source.usage_calls  # optical drive is never touched
    assert source.usage_calls.count("C:\\") == 1  # duplicates read once
    assert skipped == 2  # G: raised, F: reported zero size
    c = volumes[0]
    assert c == {
        "device": "C:\\",
        "fstype": "NTFS",
        "total_bytes": 100 * GIB,
        "used_bytes": 25 * GIB,
        "available_bytes": 75 * GIB,
        "used_percent": 25.0,
    }


def test_volume_list_failure_is_a_state_and_does_not_touch_interfaces() -> None:
    source, clock = FakeSource(), FakeTime()
    monitor = make_monitor(source, clock)
    source.parts_error = psutil.AccessDenied()
    volumes = monitor.refresh_volumes()
    assert volumes["state"] == "access_denied" and volumes["volumes"] == []
    source.parts_error = RuntimeError("boom")
    assert monitor.refresh_volumes()["state"] == "error"
    assert monitor.refresh_interfaces()["state"] == WARMING_UP


def test_volume_stride_matches_c03() -> None:
    monitor = make_monitor(FakeSource(), FakeTime(), interval_ms=5000)
    assert DISK_SPACE_EVERY_N_TICKS == 30
    assert monitor.stride_s == 150.0
    assert monitor.volumes_payload()["state"] == WARMING_UP
    payload = monitor.refresh_volumes()
    assert payload["stride_s"] == 150.0 and payload["sampled_at_ms"] == 1_800_000_000_000


# --------------------------------------------------------------------------- interfaces


def test_interface_rates_first_null_then_numeric() -> None:
    rates = InterfaceRates(interval_ms=1000, gap_factor=3)
    first = rates.update({"eth0": (1000, 2000), "lo": (0, 0)}, 10 * SEC)
    assert [r["name"] for r in first] == ["eth0", "lo"]
    assert all(r["sent_bps"] is None and r["recv_bps"] is None for r in first)
    assert all(r["availability"] == WARMING_UP for r in first)
    second = rates.update({"eth0": (3000, 6000), "lo": (0, 0)}, 12 * SEC)
    eth0 = second[0]
    assert eth0 == {"name": "eth0", "sent_bps": 1000.0, "recv_bps": 2000.0, "availability": "ok"}
    assert second[1]["sent_bps"] == 0.0  # a measured zero stays zero


def test_interface_rates_gap_reset_and_adapter_changes() -> None:
    rates = InterfaceRates(interval_ms=1000, gap_factor=3)
    rates.update({"eth0": (1000, 1000)}, 10 * SEC)
    # dt above gap_factor x interval -> null, like the total network rates.
    gap = rates.update({"eth0": (9000, 9000)}, 14 * SEC)[0]
    assert gap["availability"] == GAP and gap["sent_bps"] is None
    # dt <= 0 -> null as well.
    assert rates.update({"eth0": (9500, 9500)}, 14 * SEC)[0]["availability"] == GAP
    # Counter went backwards (adapter reset) -> 0.0, same as RC-09.
    reset = rates.update({"eth0": (100, 100)}, 15 * SEC)[0]
    assert reset["sent_bps"] == 0.0 and reset["recv_bps"] == 0.0
    # A new adapter warms up; a vanished one drops out.
    rows = rates.update({"wg0": (10, 10)}, 16 * SEC)
    assert [(r["name"], r["availability"]) for r in rows] == [("wg0", WARMING_UP)]


def test_refresh_interfaces_states_and_protected_adapter_read() -> None:
    source, clock = FakeSource(), FakeTime()
    monitor = make_monitor(source, clock)
    assert monitor.interfaces_payload()["state"] == WARMING_UP
    assert monitor.refresh_interfaces()["state"] == WARMING_UP
    clock.advance(1)
    source.counters[REAL_ADAPTER] = (3048, 5000)
    payload = monitor.refresh_interfaces()
    assert payload["state"] == "ok" and payload["interval_ms"] == 1000
    real = next(r for r in payload["interfaces"] if r["name"] == REAL_ADAPTER)
    assert real["sent_bps"] == 2048.0 and real["recv_bps"] == 0.0
    source.nic_error = psutil.AccessDenied()
    denied = monitor.refresh_interfaces()
    assert denied["state"] == "access_denied" and denied["interfaces"] == []
    # Volumes are unaffected by an adapter failure.
    assert monitor.refresh_volumes()["state"] == "ok"


def test_hung_mount_does_not_block_interface_refresh() -> None:
    source = FakeSource()
    source.block = threading.Event()
    monitor = BreakdownMonitor(interval_ms=20, gap_factor=3, source=source)
    monitor.start()
    try:
        deadline = time.monotonic() + 5
        while monitor.refreshes["interfaces"] < 5 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert monitor.refreshes["interfaces"] >= 5
        assert monitor.refreshes["volumes"] == 0  # still stuck in the first mount
        assert monitor.interfaces_payload()["state"] == "ok"
    finally:
        source.block.set()
        monitor.stop()
    assert monitor.refreshes["volumes"] == 1


# --------------------------------------------------------------------------- API


@contextlib.contextmanager
def client_for(
    tmp_path: Any,
    *,
    monitor: BreakdownMonitor | None,
    auth_enabled: bool = False,
    demo: str = "off",
) -> Iterator[TestClient]:
    cfg = make_config(tmp_path, **{"api.public_demo": demo})
    demo_obj = None
    if auth_enabled and demo == "sample":
        root = tmp_path / "demo-root"
        root.mkdir(exist_ok=True)
        demo_obj = DemoData(cfg, base_dir=root)
    app = create_app(cfg, auth=make_auth(enabled=auth_enabled), demo=demo_obj,
                     breakdowns=monitor)
    with TestClient(app) as client:
        yield client


def warmed_monitor() -> BreakdownMonitor:
    source, clock = FakeSource(), FakeTime()
    monitor = make_monitor(source, clock)
    monitor.refresh_volumes()
    monitor.refresh_interfaces()
    clock.advance(1)
    source.counters[REAL_ADAPTER] = (2024, 6024)
    monitor.refresh_interfaces()
    return monitor


def test_api_without_monitor_reports_not_collecting(tmp_path: Any) -> None:
    with client_for(tmp_path, monitor=None) as client:
        volumes = client.get("/api/v1/volumes").json()
        interfaces = client.get("/api/v1/interfaces").json()
    assert volumes["state"] == NOT_COLLECTING and volumes["volumes"] == []
    assert volumes["stride_s"] == 150.0 and "resmon run" in volumes["reason"]
    assert interfaces["state"] == NOT_COLLECTING and interfaces["interfaces"] == []
    assert interfaces["interval_ms"] == 5000


def test_api_serves_live_snapshots(tmp_path: Any) -> None:
    with client_for(tmp_path, monitor=warmed_monitor()) as client:
        volumes = client.get("/api/v1/volumes").json()
        interfaces = client.get("/api/v1/interfaces").json()
    assert volumes["state"] == "ok" and volumes["skipped"] == 2
    assert {v["device"] for v in volumes["volumes"]} == {"C:\\", REAL_MOUNT}
    assert interfaces["state"] == "ok"
    real = next(r for r in interfaces["interfaces"] if r["name"] == REAL_ADAPTER)
    assert real == {"name": REAL_ADAPTER, "sent_bps": 1024.0, "recv_bps": 1024.0,
                    "availability": "ok"}


def test_demo_guest_gets_only_sample_volumes_and_adapters(tmp_path: Any) -> None:
    with client_for(tmp_path, monitor=warmed_monitor(), auth_enabled=True,
                    demo="sample") as client:
        guest_volumes = client.get("/api/v1/volumes")
        guest_interfaces = client.get("/api/v1/interfaces")
        assert guest_volumes.status_code == 200 and guest_interfaces.status_code == 200
        for text in (guest_volumes.text, guest_interfaces.text):
            assert REAL_MOUNT.replace("\\", "\\\\") not in text and REAL_ADAPTER not in text
        names = {r["name"] for r in guest_interfaces.json()["interfaces"]}
        assert names == {"eth0", "lo", "wg0", "wlan0"}
        assert all(v["used_percent"] is not None for v in guest_volumes.json()["volumes"])
        # The owner sees the real host.
        assert client.post("/api/v1/auth/login", json={"password": PASSWORD}).status_code == 200
        owner = client.get("/api/v1/interfaces").json()
        assert REAL_ADAPTER in {r["name"] for r in owner["interfaces"]}


def test_locked_guest_gets_401(tmp_path: Any) -> None:
    with client_for(tmp_path, monitor=warmed_monitor(), auth_enabled=True) as client:
        for path in ("/api/v1/volumes", "/api/v1/interfaces"):
            response = client.get(path)
            assert response.status_code == 401
            assert response.json()["error"]["code"] == "unauthorized"


def test_no_schema_change_for_breakdowns() -> None:
    # Phase 5 keeps breakdowns in memory only: the schema version is still the Phase 3 one.
    assert SCHEMA_VERSION == 5


@pytest.mark.parametrize("path", ["/api/v1/volumes", "/api/v1/interfaces"])
def test_breakdown_routes_are_in_openapi(tmp_path: Any, path: str) -> None:
    with client_for(tmp_path, monitor=None) as client:
        assert path in client.get("/openapi.json").json()["paths"]
