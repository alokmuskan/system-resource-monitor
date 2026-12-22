"""Phase 9: container-aware CPU and memory from fake cgroup v1/v2 trees (no real Linux needed)."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import pytest
from conftest import FakeClock, FakeSource, make_config
from fastapi.testclient import TestClient
from test_auth_demo import api_client

from resmon import cli
from resmon.api.app import create_app
from resmon.api.demo import DEMO_CONTAINER
from resmon.collector import container
from resmon.collector.container import (
    CgroupReader,
    ContainerSource,
    ContainerState,
    build_source,
    detect,
)
from resmon.collector.runner import SamplingSession
from resmon.config import ConfigError, load_config
from resmon.storage.db import connect

MIB = 1024 * 1024
GIB = 1024 * MIB
HOST_CPUS = 12
HOST_MEMORY = 16 * GIB


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="ascii")


def cgroup_v2(tmp_path: Path, *, cpu_max: str = "50000 100000", usage_usec: int = 1_000_000,
              current: int = 300 * MIB, mem_max: str = str(512 * MIB),
              inactive: int = 44 * MIB, swap: int | None = 8 * MIB,
              proc_line: str = "0::/", subdir: str = "") -> CgroupReader:
    root = tmp_path / "cgroup"
    write(root / "cgroup.controllers", "cpu memory io")
    base = root / subdir if subdir else root
    write(base / "cpu.max", cpu_max)
    write(base / "cpu.stat", f"usage_usec {usage_usec}\nuser_usec 1\nsystem_usec 2\n")
    write(base / "memory.current", str(current))
    write(base / "memory.max", mem_max)
    write(base / "memory.stat", f"anon 1\nfile 2\ninactive_file {inactive}\nactive_file 3\n")
    if swap is not None:
        write(base / "memory.swap.current", str(swap))
    write(tmp_path / "proc_cgroup", proc_line + "\n")
    return CgroupReader(root, tmp_path / "proc_cgroup")


def cgroup_v1(tmp_path: Path, *, quota: int = 150000, limit: int = 2 * GIB) -> CgroupReader:
    root = tmp_path / "cgroup"
    write(root / "cpu,cpuacct" / "cpu.cfs_quota_us", str(quota))
    write(root / "cpu,cpuacct" / "cpu.cfs_period_us", "100000")
    write(root / "cpu,cpuacct" / "cpuacct.usage", "5000000000")
    write(root / "memory" / "memory.limit_in_bytes", str(limit))
    write(root / "memory" / "memory.usage_in_bytes", str(900 * MIB))
    write(root / "memory" / "memory.stat", f"cache 5\ntotal_inactive_file {100 * MIB}\n")
    return CgroupReader(root, tmp_path / "missing")


def linux(reader: CgroupReader, mode: str = "auto") -> ContainerState:
    return detect(mode, reader=reader, platform="linux", host_cpus=HOST_CPUS,
                  host_memory=HOST_MEMORY)


class Ticks:
    def __init__(self) -> None:
        self.now = 10_000_000_000

    def __call__(self) -> int:
        return self.now


# --------------------------------------------------------------------------- detection


def test_v2_quota_and_memory_limit_are_detected(tmp_path: Path) -> None:
    state = linux(cgroup_v2(tmp_path))
    assert state.payload() == {
        "mode": "auto", "detected": True, "cgroup_version": 2, "cpu_source": "cgroup",
        "memory_source": "cgroup", "cpu_quota_cores": 0.5, "memory_limit_bytes": 512 * MIB,
        "reason": None, "fallbacks": {},
    }


def test_v2_nested_cgroup_path_from_proc(tmp_path: Path) -> None:
    reader = cgroup_v2(tmp_path, cpu_max="200000 100000", subdir="system.slice/app.service",
                       proc_line="0::/system.slice/app.service")
    assert linux(reader).cpu_quota_cores == 2.0
    assert reader.base.name == "app.service"


@pytest.mark.parametrize(("cpu_max", "mem_max", "cpu_src", "mem_src"), [
    ("max 100000", "max", "host", "host"),               # no limits at all
    ("max 100000", str(512 * MIB), "host", "cgroup"),     # memory only
    ("50000 100000", "max", "cgroup", "host"),            # CPU only
    ("1200000 100000", str(HOST_MEMORY), "host", "host"),  # limits >= host limit nothing
])
def test_unlimited_or_missing_limits_use_host(tmp_path: Path, cpu_max: str, mem_max: str,
                                              cpu_src: str, mem_src: str) -> None:
    state = linux(cgroup_v2(tmp_path, cpu_max=cpu_max, mem_max=mem_max))
    assert (state.cpu_source, state.memory_source) == (cpu_src, mem_src)
    assert state.detected is ("cgroup" in (cpu_src, mem_src))
    if not state.detected:
        assert state.reason == "no CPU quota or memory limit below the host"
        assert state.cpu_quota_cores is None and state.memory_limit_bytes is None


def test_v1_best_effort(tmp_path: Path) -> None:
    reader = cgroup_v1(tmp_path)
    state = linux(reader)
    assert (state.cgroup_version, state.cpu_quota_cores, state.memory_limit_bytes) == (
        1, 1.5, 2 * GIB)
    assert reader.cpu_usage_ns() == 5_000_000_000
    assert reader.memory_used_bytes() == 800 * MIB
    assert reader.swap_used_bytes() is None  # v1: keep the host swap value
    unlimited = linux(cgroup_v1(tmp_path / "u", quota=-1, limit=9223372036854771712))
    assert not unlimited.detected and unlimited.cgroup_version == 1


def test_non_linux_off_and_no_hierarchy_keep_v1_behaviour(tmp_path: Path) -> None:
    reader = cgroup_v2(tmp_path)
    assert detect("auto", reader=reader, platform="win32").reason == "not Linux"
    assert detect("auto", reader=reader, platform="darwin").detected is False
    assert linux(reader, mode="off").reason == "container_mode = off"
    empty = CgroupReader(tmp_path / "nothing", tmp_path / "none")
    state = linux(empty)
    assert state.cgroup_version is None and state.reason == "no cgroup hierarchy found"
    base = FakeSource()
    source, state = build_source(make_config(tmp_path), base, reader=empty)
    assert source is base and not state.detected  # unwrapped: identical to v1


def test_invalid_files_at_detection_fall_back_with_reason(tmp_path: Path,
                                                          caplog: pytest.LogCaptureFixture) -> None:
    reader = cgroup_v2(tmp_path)
    write(reader.root / "cpu.stat", "no usage here\n")
    write(reader.root / "memory.max", "lots")
    with caplog.at_level(logging.WARNING, logger="resmon.collector.container"):
        state = linux(reader)
    assert not state.detected
    assert "cpu: cpu.stat: no usage_usec line" in (state.reason or "")
    assert "memory: memory.max: not a number" in (state.reason or "")
    assert len(caplog.records) == 2


def test_unreadable_file_is_a_fallback_not_a_crash(tmp_path: Path) -> None:
    reader = cgroup_v2(tmp_path)
    (reader.root / "cpu.max").unlink()
    state = linux(reader)
    assert state.cpu_source == "host" and state.memory_source == "cgroup"
    assert "cpu.max: FileNotFoundError" in (state.reason or "")


# --------------------------------------------------------------------------- values


def test_cpu_percent_is_relative_to_the_quota(tmp_path: Path) -> None:
    reader = cgroup_v2(tmp_path, usage_usec=1_000_000)
    state = linux(reader)
    ticks = Ticks()
    source = ContainerSource(FakeSource(cpu_percent=7.0), reader, state, monotonic_ns=ticks)
    source.prime_cpu()
    # 0.25 s of CPU in 1 s of wall time with a 0.5-core quota = 50 % of the allowance.
    write(reader.root / "cpu.stat", "usage_usec 1250000\n")
    ticks.now += 1_000_000_000
    assert source.cpu_percent() == 50.0
    # A burst above the quota is clamped to 100 %.
    write(reader.root / "cpu.stat", "usage_usec 2250000\n")
    ticks.now += 1_000_000_000
    assert source.cpu_percent() == 100.0
    # Counter went backwards (cgroup recreated): unavailable for one tick, never a fake 0.
    write(reader.root / "cpu.stat", "usage_usec 10\n")
    ticks.now += 1_000_000_000
    assert source.cpu_percent() is None
    write(reader.root / "cpu.stat", "usage_usec 100010\n")
    ticks.now += 1_000_000_000
    assert source.cpu_percent() == 20.0


def test_memory_and_swap_use_the_limit(tmp_path: Path) -> None:
    reader = cgroup_v2(tmp_path, current=300 * MIB, inactive=44 * MIB, swap=8 * MIB)
    state = linux(reader)
    source = ContainerSource(FakeSource(swap_used=123), reader, state)
    assert source.memory() == (512 * MIB, 256 * MIB, 256 * MIB)
    assert source.swap_used() == 8 * MIB
    (reader.root / "memory.swap.current").unlink()
    assert source.swap_used() == 123  # no cgroup swap file: existing host behaviour
    write(reader.root / "memory.current", str(900 * MIB))  # usage above the limit is capped
    assert source.memory() == (512 * MIB, 512 * MIB, 0)


def test_pass_through_for_other_metrics(tmp_path: Path) -> None:
    base = FakeSource(disk_read=11, net_sent=22, disk_space_used=33, disk_space_total=44)
    source = ContainerSource(base, cgroup_v2(tmp_path), linux(cgroup_v2(tmp_path)))
    assert source.disk_io() == (11, 0) and source.net_io() == (22, 0)
    assert source.disk_usage("/") == (33, 44)


def test_read_failure_mid_run_falls_back_once(tmp_path: Path,
                                              caplog: pytest.LogCaptureFixture) -> None:
    reader = cgroup_v2(tmp_path)
    state = linux(reader)
    source = ContainerSource(FakeSource(cpu_percent=7.0, mem_total=99), reader, state,
                             monotonic_ns=Ticks())
    source.prime_cpu()
    (reader.root / "cpu.stat").unlink()
    (reader.root / "memory.current").unlink()
    with caplog.at_level(logging.WARNING, logger="resmon.collector.container"):
        for _ in range(3):
            assert source.cpu_percent() == 7.0
            assert source.memory()[0] == 99
    assert len(caplog.records) == 2  # one warning per metric, not per tick
    payload = state.payload()
    assert payload["cpu_source"] == payload["memory_source"] == "host"
    assert payload["detected"] is False
    assert set(payload["fallbacks"]) == {"cpu", "memory"}
    assert "FileNotFoundError" in payload["fallbacks"]["cpu"]


class ClockReader(CgroupReader):
    """CPU usage grows at 0.25 cores of the fake clock's time."""

    def __init__(self, base: CgroupReader, clock: FakeClock) -> None:
        super().__init__(base.root, base.proc_cgroup)
        self.clock = clock

    def cpu_usage_ns(self) -> int:
        return self.clock.mono_ns // 4


def test_collector_stores_container_values(tmp_path: Path) -> None:
    clock = FakeClock()
    reader = ClockReader(cgroup_v2(tmp_path), clock)
    state = linux(reader)
    source = ContainerSource(FakeSource(), reader, state, monotonic_ns=clock.monotonic_ns)
    session = SamplingSession(source, clock, configured_interval_ms=5000, gap_factor=3,
                              disk_space_path="/")
    session.start()
    first, second = session.tick(), session.tick()
    for item in (first, second):
        assert item.cpu_percent == 50.0
        assert (item.mem_total_bytes, item.mem_used_bytes) == (512 * MIB, 256 * MIB)
        assert item.availability["cpu"] == item.availability["memory"] == "ok"
    assert second.swap_used_bytes == 8 * MIB
    assert second.disk_space_total_bytes == 251_321_643_008  # host-visible, unchanged


# --------------------------------------------------------------------------- API, config, CLI


def app_client(tmp_path: Path, state: ContainerState | None) -> TestClient:
    cfg = make_config(tmp_path)
    connect(cfg.storage.path).close()
    return TestClient(create_app(cfg, container=state))


def test_system_and_health_report_container_state(tmp_path: Path) -> None:
    reader = cgroup_v2(tmp_path)
    state = linux(reader)
    with app_client(tmp_path, state) as client:
        system = client.get("/api/v1/system").json()
        assert system["container"]["detected"] is True
        assert system["container"]["cpu_quota_cores"] == 0.5
        assert system["container"]["memory_limit_bytes"] == 512 * MIB
        health = client.get("/api/v1/health").json()
        assert health["container"] == {"detected": True, "cgroup_version": 2,
                                       "cpu_source": "cgroup", "memory_source": "cgroup"}
        state.fall_back("memory", "memory.current: FileNotFoundError")
        health = client.get("/api/v1/health").json()
        assert health["container"]["memory_source"] == "host"
        assert any("container memory: cgroup read failed" in w for w in health["warnings"])
        assert client.get("/api/v1/system").json()["container"]["memory_source"] == "host"


def test_serve_without_collector_reports_not_collecting(tmp_path: Path) -> None:
    with app_client(tmp_path, None) as client:
        payload = client.get("/api/v1/system").json()["container"]
        assert payload["reason"] == "not_collecting" and payload["detected"] is False
        assert payload["cpu_source"] is None and payload["memory_source"] is None
        assert client.get("/api/v1/health").json()["container"]["cpu_source"] is None


def test_demo_uses_fictional_container_facts(tmp_path: Any) -> None:
    with api_client(tmp_path, auth_enabled=True, demo="sample") as (client, _cfg, _app):
        assert client.get("/api/v1/system").json()["container"] == DEMO_CONTAINER
        health = client.get("/api/v1/health").json()["container"]
        assert health == {"detected": False, "cgroup_version": None, "cpu_source": "host",
                          "memory_source": "host"}


def test_container_mode_config(tmp_path: Path) -> None:
    assert load_config(None, environ={})[0].collector.container_mode == "auto"
    assert load_config(None, environ={"RESMON_CONTAINER_MODE": "off"})[0] \
        .collector.container_mode == "off"
    toml = tmp_path / "c.toml"
    toml.write_text('[collector]\ncontainer_mode = "sometimes"\n', encoding="utf-8")
    with pytest.raises(ConfigError, match="collector.container_mode must be one of auto, off"):
        load_config(toml, environ={})


def test_injected_source_is_not_wrapped(tmp_path: Path) -> None:
    base = FakeSource()
    source, state = cli._container_source(make_config(tmp_path), base, lambda _t="": None)
    assert source is base and state.reason == "custom source" and not state.detected


def test_build_source_wraps_when_limited(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(container.sys, "platform", "linux")
    base = FakeSource()
    source, state = build_source(make_config(tmp_path), base, reader=cgroup_v2(tmp_path))
    assert isinstance(source, ContainerSource) and state.detected
    assert source.state is state
