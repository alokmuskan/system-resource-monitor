"""Fixed sample data for public demo mode (v2 Phase 1).

The demo database is generated in a temporary directory. It contains fictional samples,
events, kernel values, per-core bytes, processes and host facts. No real host data is read
or copied into it. As the process runs, the generator tops up recent samples so the charts
stay alive without exposing a real machine.
"""

from __future__ import annotations

import logging
import math
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from resmon import __version__
from resmon.anomaly.detector import static_limits
from resmon.collector.metrics import Reading
from resmon.config import AnomalyConfig, Config
from resmon.storage import repository
from resmon.storage.db import SCHEMA_VERSION, connect, connect_readonly, init_schema

log = logging.getLogger("resmon.demo")

MIB = 1024 * 1024
GIB = 1024 * MIB


# v2 Phase 9: the sample host is a fictional 16 GiB machine, not a container; never the real facts.
DEMO_CONTAINER: dict[str, Any] = {
    "mode": "auto",
    "detected": False,
    "cgroup_version": None,
    "cpu_source": "host",
    "memory_source": "host",
    "cpu_quota_cores": None,
    "memory_limit_bytes": None,
    "reason": "sample data: not a container",
    "fallbacks": {},
}


class DemoData:
    """Build and maintain the read-only sample database used for public demo requests."""

    INTERVAL_MS = 5000
    HISTORY_MS = 6 * 3600 * 1000
    KEEP_MS = 24 * 3600 * 1000
    CORES = 8
    CPU_SPIKE_OFFSET_MS = 50 * 60 * 1000
    CPU_SPIKE_SAMPLES = 30
    DISK_SPIKE_OFFSET_MS = 125 * 60 * 1000
    DISK_SPIKE_SAMPLES = 24

    def __init__(
        self,
        config: Config,
        *,
        clock: Callable[[], int] | None = None,
        base_dir: str | Path | None = None,
    ) -> None:
        self.config = config
        self._clock = clock or (lambda: int(time.time() * 1000))
        self._started_monotonic = time.monotonic()
        self._lock = threading.Lock()
        self._closed = False
        self._tmp = tempfile.TemporaryDirectory(prefix="resmon-demo-", dir=base_dir)
        self.path = Path(self._tmp.name) / "demo.db"
        self._base_ms = (self._clock() // self.INTERVAL_MS) * self.INTERVAL_MS
        self._seed_history()

    # ------------------------------------------------------------------ generation
    def _reading_for(self, ts_ms: int) -> Reading:
        idx = ts_ms // self.INTERVAL_MS
        wave = math.sin(idx / 43.0)
        cpu = 24.0 + 12.0 * wave + 5.0 * math.sin(idx / 11.0) + 1.5 * math.sin(idx / 3.0)
        cpu_spike_start = self._base_ms - self.CPU_SPIKE_OFFSET_MS
        cpu_spike_end = cpu_spike_start + self.CPU_SPIKE_SAMPLES * self.INTERVAL_MS
        if cpu_spike_start <= ts_ms < cpu_spike_end:
            cpu = 95.0 + 4.0 * (0.5 + 0.5 * math.sin(idx * 0.7))
        cpu = max(1.0, min(99.9, cpu))

        mem_total = 16 * GIB
        mem_used = int(
            mem_total * (0.58 + 0.04 * math.sin(idx / 59.0) + 0.01 * math.sin(idx / 9.0))
        )
        mem_available = mem_total - mem_used

        space_total = 256 * GIB
        elapsed = max(0, ts_ms - (self._base_ms - self.HISTORY_MS))
        # About 2 GiB per day (24 bytes per ms): a slow, steady rise the capacity forecast can
        # show as "rising" without the sample disk ever looking full.
        space_used = min(
            int(120 * GIB + elapsed * 24), space_total - 10 * GIB
        )

        disk_read = (1.8 + 0.9 * abs(math.sin(idx / 41.0)) + 0.4 * math.sin(idx / 9.0)) * MIB
        disk_spike_start = self._base_ms - self.DISK_SPIKE_OFFSET_MS
        disk_spike_end = disk_spike_start + self.DISK_SPIKE_SAMPLES * self.INTERVAL_MS
        if disk_spike_start <= ts_ms < disk_spike_end:
            disk_read = (26.0 + 4.0 * abs(math.sin(idx / 3.0))) * MIB
        disk_write = (0.8 + 0.6 * abs(math.sin(idx / 31.0)) + 0.3 * math.sin(idx / 13.0)) * MIB

        net_sent = (0.35 + 0.25 * abs(math.sin(idx / 23.0)) + 0.1 * math.sin(idx / 7.0)) * MIB
        net_recv = (0.8 + 0.55 * abs(math.sin(idx / 19.0)) + 0.15 * math.sin(idx / 5.0)) * MIB

        cores = tuple(
            min(100.0, max(0.0, cpu + 10.0 * math.sin(idx / 13.0 + core * 0.9) + core * 0.7))
            for core in range(self.CORES)
        )
        return Reading(
            ts_ms=ts_ms,
            interval_ms=self.INTERVAL_MS,
            cpu_percent=round(cpu, 1),
            mem_total_bytes=mem_total,
            mem_used_bytes=mem_used,
            mem_available_bytes=mem_available,
            swap_used_bytes=512 * MIB,
            disk_read_bps=round(max(0.0, disk_read), 1),
            disk_write_bps=round(max(0.0, disk_write), 1),
            disk_space_used_bytes=space_used,
            disk_space_total_bytes=space_total,
            net_sent_bps=round(max(0.0, net_sent), 1),
            net_recv_bps=round(max(0.0, net_recv), 1),
            is_gap=False,
            availability={
                "cpu": "ok",
                "memory": "ok",
                "disk_io": "ok",
                "disk_space": "ok",
                "network": "ok",
            },
            errors=[],
            cpu_per_core=cores,
            ctx_switches_ps=round(12_000 + 3_500 * math.sin(idx / 17.0), 1),
            interrupts_ps=round(6_000 + 1_400 * math.sin(idx / 23.0), 1),
            soft_interrupts_ps=round(2_200 + 500 * abs(math.sin(idx / 29.0)), 1),
            syscalls_ps=round(4_000 + 900 * math.sin(idx / 19.0), 1),
            process_count=142,
        )

    def _seed_history(self) -> None:
        con = connect(self.path)
        try:
            init_schema(con)
            start = self._base_ms - self.HISTORY_MS
            for ts_ms in range(start, self._base_ms + 1, self.INTERVAL_MS):
                repository.insert_sample(con, self._reading_for(ts_ms))
            con.commit()
            self._seed_events(con)
        finally:
            con.close()

    def _seed_events(self, con: Any) -> None:
        cpu_start = self._base_ms - self.CPU_SPIKE_OFFSET_MS
        cpu_end = cpu_start + (self.CPU_SPIKE_SAMPLES - 1) * self.INTERVAL_MS
        cpu_detail = {
            "rule": "static_threshold",
            "metric": "cpu",
            "params": {"threshold_pct": 85.0, "trigger_samples": 3},
            "trigger": {"threshold_pct": 85.0, "value": 95.1, "samples": 3},
            "attribution": {
                "basis": "cpu_percent",
                "processes": [
                    {"name": "demo-worker", "pid": 4201, "cpu_percent": 41.2, "rss_bytes": 184 * MIB},
                    {"name": "demo-renderer", "pid": 4310, "cpu_percent": 23.7, "rss_bytes": 96 * MIB},
                    {"name": "demo-indexer", "pid": 4077, "cpu_percent": 12.5, "rss_bytes": 64 * MIB},
                ],
            },
        }
        event_id = repository.insert_event(
            con,
            rule="static_threshold",
            metric="cpu",
            severity="critical",
            started_at_ms=cpu_start,
            peak_value=99.2,
            threshold_value=85.0,
            sample_count=self.CPU_SPIKE_SAMPLES,
            detail=cpu_detail,
        )
        repository.close_event(
            con,
            event_id,
            ended_at_ms=cpu_end,
            end_reason="cleared",
            peak_value=99.2,
            severity="critical",
            sample_count=self.CPU_SPIKE_SAMPLES,
            detail=cpu_detail,
        )

        disk_start = self._base_ms - self.DISK_SPIKE_OFFSET_MS
        disk_end = disk_start + (self.DISK_SPIKE_SAMPLES - 1) * self.INTERVAL_MS
        disk_detail = {
            "rule": "static_threshold",
            "metric": "disk_read",
            "params": {"threshold_bps": 20 * MIB, "trigger_samples": 3},
            "trigger": {"threshold_bps": 20 * MIB, "value": 26.4 * MIB, "samples": 3},
        }
        event_id = repository.insert_event(
            con,
            rule="static_threshold",
            metric="disk_read",
            severity="warning",
            started_at_ms=disk_start,
            peak_value=30.1 * MIB,
            threshold_value=20 * MIB,
            sample_count=self.DISK_SPIKE_SAMPLES,
            detail=disk_detail,
        )
        repository.close_event(
            con,
            event_id,
            ended_at_ms=disk_end,
            end_reason="cleared",
            peak_value=30.1 * MIB,
            severity="warning",
            sample_count=self.DISK_SPIKE_SAMPLES,
            detail=disk_detail,
        )

    def ensure_current(self) -> None:
        """Top up samples up to the current 5 s tick so the demo stays in motion."""
        with self._lock:
            if self._closed:
                return
            now = self._clock()
            target = (now // self.INTERVAL_MS) * self.INTERVAL_MS
            con = connect(self.path)
            try:
                last = con.execute("SELECT MAX(ts_ms) FROM samples").fetchone()[0]
                if last is None:
                    return
                if target <= last:
                    return
                start = last + self.INTERVAL_MS
                if target - start > self.KEEP_MS:
                    start = target - self.KEEP_MS + self.INTERVAL_MS
                for ts_ms in range(start, target + 1, self.INTERVAL_MS):
                    repository.insert_sample(con, self._reading_for(ts_ms))
                con.execute("DELETE FROM samples WHERE ts_ms < ?", (target - self.KEEP_MS,))
                con.commit()
            finally:
                con.close()

    # ------------------------------------------------------------------ payloads
    def health_payload(self) -> dict[str, Any]:
        self.ensure_current()
        con = connect_readonly(self.path)
        try:
            latest = repository.latest_sample(con)
            counts = repository.table_counts(con)
        finally:
            con.close()
        now = self._clock()
        last_ts = latest["ts_ms"] if latest else None
        age = None if last_ts is None else max(0, now - last_ts)
        availability = dict(latest["availability"]) if latest else {}
        demo_anomaly = AnomalyConfig()
        limits = static_limits(demo_anomaly)
        size = self.path.stat().st_size if self.path.exists() else 0
        wal = Path(str(self.path) + "-wal")
        return {
            "status": "ok",
            "app_version": __version__,
            "uptime_s": round(time.monotonic() - self._started_monotonic, 1),
            "collector": {
                "state": "running",
                "run_id": 1,
                "interval_ms": self.INTERVAL_MS,
                "last_sample_ts_ms": last_ts,
                "last_sample_age_ms": age,
                "samples_written": counts["samples"],
                "samples_skipped": 0,
                "write_errors": 0,
                "metric_errors": 0,
                "overhead": {
                    "cycles": 1,
                    "sample_overhead_ms_mean": 0.4,
                    "cpu_share_pct_of_one_core": 0.18,
                },
            },
            "storage": {
                "schema_version": SCHEMA_VERSION,
                "writable": True,
                "size_bytes": size,
                "wal_bytes": wal.stat().st_size if wal.exists() else 0,
                "sample_rows": counts["samples"],
                "oldest_sample_ts_ms": counts["oldest_ts_ms"],
                "last_prune_ts_ms": None,
            },
            "metrics_available": availability,
            "thresholds": {
                "cpu_percent": limits["cpu"],
                "memory_percent": limits["memory"],
                "disk_read_bps": limits["disk_read"],
                "disk_write_bps": limits["disk_write"],
                "net_sent_bps": limits["net_sent"],
                "net_recv_bps": limits["net_recv"],
                "trigger_samples": demo_anomaly.trigger_samples,
                "clear_samples": demo_anomaly.clear_samples,
                "clear_margin_pct": demo_anomaly.clear_margin_pct,
                "clear_margin_ratio": demo_anomaly.clear_margin_ratio,
            },
            "events": {"total": counts["events"], "open": counts["open_events"]},
            "container": {key: DEMO_CONTAINER[key] for key in
                          ("detected", "cgroup_version", "cpu_source", "memory_source")},
            "warnings": [],
        }

    def host_entry(self) -> dict[str, Any]:
        """The only host guests see in ``/api/v1/hosts`` (fictional, like all demo data)."""
        self.ensure_current()
        latest_ts = self._base_ms
        return {
            "id": "local", "name": "demo-node", "kind": "local", "created_at_ms": None,
            "last_seen_ms": None, "last_sample_ts_ms": latest_ts, "sample_count": None,
            "interval_ms": self.INTERVAL_MS, "db_size_bytes": None, "status": "ok",
        }

    def system_payload(self) -> dict[str, Any]:
        return {
            "host": "demo-node",
            "platform": "Sample demo (not a real machine)",
            "python_version": "3.13",
            "psutil_version": "demo",
            "app_version": __version__,
            "boot_time_ms": self._base_ms - 5 * 24 * 3600 * 1000,
            "ui_refresh_ms": self.config.api.ui_refresh_ms,
            "interval_ms": self.INTERVAL_MS,
            "cpu": {"logical": self.CORES, "physical": 4},
            "mem_total_bytes": 16 * GIB,
            "swap_total_bytes": 2 * GIB,
            "container": dict(DEMO_CONTAINER, fallbacks={}),
            "volumes": [
                {"device": "/data", "fstype": "ext4", "total_bytes": 256 * GIB, "used_bytes": 122 * GIB},
                {"device": "/var/log", "fstype": "ext4", "total_bytes": 64 * GIB, "used_bytes": 18 * GIB},
            ],
            "interfaces": ["eth0", "wlan0"],
            "monitored_disk_space_path": "/data",
            "processes_enabled": True,
            "demo": True,
        }

    def volumes_payload(self) -> dict[str, Any]:
        """Fictional volumes; real mount paths never reach a guest (v2 Phase 5)."""
        volumes = []
        for device, fstype, total, used in (
            ("/", "ext4", 64 * GIB, 21 * GIB),
            ("/data", "ext4", 256 * GIB, 122 * GIB),
            ("/var/log", "ext4", 64 * GIB, 18 * GIB),
            ("/mnt/backup", "xfs", 1024 * GIB, 911 * GIB),
        ):
            volumes.append({
                "device": device,
                "fstype": fstype,
                "total_bytes": total,
                "used_bytes": used,
                "available_bytes": total - used,
                "used_percent": round(used * 100.0 / total, 1),
            })
        return {"state": "ok", "reason": None, "sampled_at_ms": self._clock(),
                "stride_s": 30 * self.INTERVAL_MS / 1000, "volumes": volumes, "skipped": 0}

    def interfaces_payload(self) -> dict[str, Any]:
        """Fictional adapters with gently moving rates; no real adapter names."""
        now = self._clock()
        phase = (now // self.INTERVAL_MS) % 60 / 60 * 2 * math.pi
        rows = [
            {"name": "eth0", "sent_bps": round(180_000 + 60_000 * math.sin(phase), 1),
             "recv_bps": round(1_400_000 + 400_000 * math.cos(phase), 1), "availability": "ok"},
            {"name": "lo", "sent_bps": 2_048.0, "recv_bps": 2_048.0, "availability": "ok"},
            {"name": "wg0", "sent_bps": round(24_000 + 8_000 * math.cos(phase), 1),
             "recv_bps": round(96_000 + 30_000 * math.sin(phase), 1), "availability": "ok"},
            {"name": "wlan0", "sent_bps": None, "recv_bps": None, "availability": "warming_up"},
        ]
        return {"state": "ok", "reason": None, "sampled_at_ms": now,
                "interval_ms": self.INTERVAL_MS, "interfaces": rows}

    def processes_payload(self) -> dict[str, Any]:
        now = self._clock()
        top_cpu = [
            {"name": "demo-worker", "pid": 4201, "cpu_percent": 18.4, "rss_bytes": 184 * MIB, "mem_percent": 1.1},
            {"name": "demo-indexer", "pid": 4077, "cpu_percent": 11.2, "rss_bytes": 96 * MIB, "mem_percent": 0.6},
            {"name": "demo-gateway", "pid": 1320, "cpu_percent": 6.8, "rss_bytes": 72 * MIB, "mem_percent": 0.4},
            {"name": "demo-cache", "pid": 1198, "cpu_percent": 3.1, "rss_bytes": 512 * MIB, "mem_percent": 3.1},
            {"name": "demo-shell", "pid": 8801, "cpu_percent": 0.4, "rss_bytes": 18 * MIB, "mem_percent": 0.1},
        ]
        top_memory = [
            {"name": "demo-cache", "pid": 1198, "cpu_percent": 3.1, "rss_bytes": 512 * MIB, "mem_percent": 3.1},
            {"name": "demo-worker", "pid": 4201, "cpu_percent": 18.4, "rss_bytes": 184 * MIB, "mem_percent": 1.1},
            {"name": "demo-indexer", "pid": 4077, "cpu_percent": 11.2, "rss_bytes": 96 * MIB, "mem_percent": 0.6},
            {"name": "demo-gateway", "pid": 1320, "cpu_percent": 6.8, "rss_bytes": 72 * MIB, "mem_percent": 0.4},
            {"name": "demo-shell", "pid": 8801, "cpu_percent": 0.4, "rss_bytes": 18 * MIB, "mem_percent": 0.1},
        ]
        return {
            "ts_ms": now,
            "warming_up": False,
            "process_count": 128,
            "skipped_access_denied": 0,
            "scan_ms": 3.8,
            "backend": "DemoSampler",
            "top_cpu": top_cpu,
            "top_memory": top_memory,
            "age_ms": 0,
            "refresh_ms": 2000,
        }

    def cleanup(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            try:
                self._tmp.cleanup()
            except OSError:  # pragma: no cover - best-effort temp cleanup
                log.debug("could not remove demo temp directory", exc_info=True)
