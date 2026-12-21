"""Live per-volume and per-adapter breakdowns (v2 Phase 5, ROADMAP_V2.md §7).

These are **current snapshots only**: nothing here is written to the database, so the sample
schema and the v1 size budget are unchanged. The aggregate disk-space and network totals in
``samples`` stay the chart source.

Two small daemon threads keep the snapshots fresh, separate from the collector thread, so a slow
or hung network mount can delay only the volume list, never a sample or the adapter rates:

* **Interfaces** are read every collector interval. Rates use the same guards as the total
  network rates (``rates._rate``): no baseline -> ``null``; ``dt <= 0`` or ``dt > gap_factor x
  interval`` -> ``null`` (gap); a counter that went backwards -> ``0.0`` (counter reset).
* **Volumes** are rescanned every C-03 stride (30 collector intervals). A mount that fails is
  skipped and counted; optical drives are skipped without being touched.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from typing import Any

import psutil

from resmon.collector.metrics import ACCESS_DENIED, ERROR, OK, UNSUPPORTED
from resmon.collector.rates import _rate
from resmon.collector.runner import DISK_SPACE_EVERY_N_TICKS

log = logging.getLogger("resmon.collector.breakdowns")

WARMING_UP = "warming_up"
GAP = "gap"
NOT_COLLECTING = "not_collecting"


class PsutilBreakdownSource:
    """Adapter over psutil; tests replace it with a fake returning plain primitives."""

    def partitions(self) -> list[tuple[str, str, str]]:
        return [(p.mountpoint, p.fstype, p.opts) for p in psutil.disk_partitions(all=False)]

    def disk_usage(self, path: str) -> tuple[int, int, int]:
        usage = psutil.disk_usage(path)
        return usage.total, usage.used, usage.free

    def net_io_pernic(self) -> dict[str, tuple[int, int]]:
        counters = psutil.net_io_counters(pernic=True) or {}
        return {name: (c.bytes_sent, c.bytes_recv) for name, c in counters.items()}


def _failure_status(exc: BaseException) -> str:
    if isinstance(exc, NotImplementedError):
        return UNSUPPORTED
    if isinstance(exc, psutil.AccessDenied | PermissionError):
        return ACCESS_DENIED
    return ERROR


def scan_volumes(source: Any) -> tuple[list[dict[str, Any]], int]:
    """Accessible local volumes, and how many mounts were skipped because they failed.

    The partition list itself failing propagates to the caller (the whole list is unknown).
    """
    volumes: list[dict[str, Any]] = []
    skipped = 0
    seen: set[str] = set()
    for mountpoint, fstype, opts in source.partitions():
        if mountpoint in seen:
            continue
        seen.add(mountpoint)
        if "cdrom" in {o.strip().lower() for o in (opts or "").split(",")}:
            continue  # optical drive: reading it can spin the drive or block
        try:
            total, used, free = source.disk_usage(mountpoint)
        except Exception as exc:  # noqa: BLE001 - one bad mount must not hide the others
            skipped += 1
            log.debug("volume skipped mount=%s reason=%s", mountpoint, type(exc).__name__)
            continue
        if not total or total <= 0:
            skipped += 1  # e.g. an empty card reader reporting a zero-size volume
            continue
        volumes.append({
            "device": mountpoint,
            "fstype": fstype or None,
            "total_bytes": int(total),
            "used_bytes": int(used),
            "available_bytes": int(free),
            "used_percent": round(used * 100.0 / total, 1),
        })
    volumes.sort(key=lambda v: v["device"].lower())
    return volumes, skipped


class InterfaceRates:
    """Per-adapter byte counters -> bytes/s, keeping one baseline per adapter name."""

    def __init__(self, *, interval_ms: int, gap_factor: int) -> None:
        self.interval_ms = interval_ms
        self.gap_factor = gap_factor
        self._previous: dict[str, tuple[int, int]] = {}
        self._previous_ns: int | None = None

    def update(self, counters: dict[str, tuple[int, int]], now_ns: int) -> list[dict[str, Any]]:
        dt_ns = None if self._previous_ns is None else now_ns - self._previous_ns
        gap = dt_ns is not None and (
            dt_ns <= 0 or dt_ns > self.gap_factor * self.interval_ms * 1_000_000
        )
        rows: list[dict[str, Any]] = []
        for name in sorted(counters, key=str.lower):
            sent, recv = counters[name]
            previous = self._previous.get(name)
            if previous is None or dt_ns is None:
                availability, sent_bps, recv_bps = WARMING_UP, None, None
            elif gap:
                availability, sent_bps, recv_bps = GAP, None, None
            else:
                errors: list[str] = []
                sent_bps = _rate(sent, previous[0], dt_ns, f"net_sent[{name}]", errors)
                recv_bps = _rate(recv, previous[1], dt_ns, f"net_recv[{name}]", errors)
                availability = OK if sent_bps is not None and recv_bps is not None else ERROR
            rows.append({
                "name": name,
                "sent_bps": sent_bps,
                "recv_bps": recv_bps,
                "availability": availability,
            })
        # Adapters that vanished drop out; a returning adapter warms up again.
        self._previous = dict(counters)
        self._previous_ns = now_ns
        return rows


class BreakdownMonitor:
    """Owns the two refresh threads and the latest volume and interface snapshots."""

    def __init__(
        self,
        *,
        interval_ms: int,
        gap_factor: int,
        source: Any | None = None,
        monotonic_ns: Callable[[], int] = time.monotonic_ns,
        wall_ms: Callable[[], int] = lambda: int(time.time() * 1000),
    ) -> None:
        self.interval_ms = interval_ms
        self.stride_s = DISK_SPACE_EVERY_N_TICKS * interval_ms / 1000
        self._source = source if source is not None else PsutilBreakdownSource()
        self._monotonic_ns = monotonic_ns
        self._wall_ms = wall_ms
        self._rates = InterfaceRates(interval_ms=interval_ms, gap_factor=gap_factor)
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        # Snapshots are replaced whole; readers never see a half-built one.
        self._volumes: dict[str, Any] | None = None
        self._interfaces: dict[str, Any] | None = None
        # Thread CPU spent refreshing, for the NFR-01 overhead measurement.
        self.cpu_ns = {"volumes": 0, "interfaces": 0}
        self.refreshes = {"volumes": 0, "interfaces": 0}

    # -- refresh steps (also called directly by tests) --------------------------------------
    def refresh_volumes(self) -> dict[str, Any]:
        started = time.thread_time_ns()
        try:
            volumes, skipped = scan_volumes(self._source)
            snapshot: dict[str, Any] = {"state": OK, "reason": None, "volumes": volumes,
                                        "skipped": skipped}
        except Exception as exc:  # noqa: BLE001 - reported as a state, never raised
            log.warning("volume scan failed: %s", type(exc).__name__)
            snapshot = {"state": _failure_status(exc), "reason": type(exc).__name__,
                        "volumes": [], "skipped": 0}
        snapshot.update(sampled_at_ms=self._wall_ms(), stride_s=self.stride_s)
        self._volumes = snapshot
        self.cpu_ns["volumes"] += time.thread_time_ns() - started
        self.refreshes["volumes"] += 1
        return snapshot

    def refresh_interfaces(self) -> dict[str, Any]:
        started = time.thread_time_ns()
        try:
            counters = self._source.net_io_pernic()
            rows = self._rates.update(counters, self._monotonic_ns())
            warming = bool(rows) and all(r["availability"] == WARMING_UP for r in rows)
            snapshot: dict[str, Any] = {"state": WARMING_UP if warming else OK, "reason": None,
                                        "interfaces": rows}
        except Exception as exc:  # noqa: BLE001 - reported as a state, never raised
            log.warning("interface read failed: %s", type(exc).__name__)
            snapshot = {"state": _failure_status(exc), "reason": type(exc).__name__,
                        "interfaces": []}
        snapshot.update(sampled_at_ms=self._wall_ms(), interval_ms=self.interval_ms)
        self._interfaces = snapshot
        self.cpu_ns["interfaces"] += time.thread_time_ns() - started
        self.refreshes["interfaces"] += 1
        return snapshot

    # -- readers -----------------------------------------------------------------------------
    def volumes_payload(self) -> dict[str, Any]:
        snapshot = self._volumes
        if snapshot is None:
            return {"state": WARMING_UP, "reason": "first volume scan still running",
                    "sampled_at_ms": None, "stride_s": self.stride_s, "volumes": [],
                    "skipped": 0}
        return dict(snapshot)

    def interfaces_payload(self) -> dict[str, Any]:
        snapshot = self._interfaces
        if snapshot is None:
            return {"state": WARMING_UP, "reason": "first adapter read still running",
                    "sampled_at_ms": None, "interval_ms": self.interval_ms, "interfaces": []}
        return dict(snapshot)

    # -- lifecycle ---------------------------------------------------------------------------
    def _loop(self, step: Callable[[], Any], every_s: float) -> None:
        while not self._stop.is_set():
            try:
                step()
            except Exception:  # pragma: no cover - refresh steps already catch everything
                log.exception("breakdown refresh failed")
            if self._stop.wait(every_s):
                return

    def start(self) -> None:
        for name, step, every_s in (
            ("resmon-interfaces", self.refresh_interfaces, self.interval_ms / 1000),
            ("resmon-volumes", self.refresh_volumes, self.stride_s),
        ):
            thread = threading.Thread(target=self._loop, args=(step, every_s), name=name,
                                      daemon=True)
            thread.start()
            self._threads.append(thread)

    def stop(self, timeout: float = 2.0) -> None:
        """Signal both threads; a thread stuck in a hung mount is a daemon and is left behind."""
        self._stop.set()
        for thread in self._threads:
            thread.join(timeout)


def not_collecting_payloads(interval_ms: int) -> tuple[dict[str, Any], dict[str, Any]]:
    """What ``serve`` mode and tests without a monitor report: honest "unavailable"."""
    reason = "live breakdowns need the collector on this machine (resmon run)"
    stride_s = DISK_SPACE_EVERY_N_TICKS * interval_ms / 1000
    return (
        {"state": NOT_COLLECTING, "reason": reason, "sampled_at_ms": None, "stride_s": stride_s,
         "volumes": [], "skipped": 0},
        {"state": NOT_COLLECTING, "reason": reason, "sampled_at_ms": None,
         "interval_ms": interval_ms, "interfaces": []},
    )
