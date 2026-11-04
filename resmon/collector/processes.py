"""Top-process attribution, OE-01 (DECISIONS.md D-027).

CPU and resident memory (RSS / working set) only, no administrator rights, and deliberately **no
command lines, usernames or executable paths**: those are the privacy concern in
SYSTEM_ARCHITECTURE.md §9. Processes that deny access or vanish mid-scan are skipped and counted,
never fatal (L-08).

**Why there are two backends (measured, not assumed).** On Windows, psutil opens each process
with ``OpenProcess``; for protected processes (services, other users) that fails and psutil falls
back to a query of the *whole* process table — once per such process. On the development machine
(375 processes) that made one scan cost ~1.5 s of CPU, i.e. ~75 % of a core at a 2 s refresh,
far outside NFR-01. :class:`WindowsProcessTable` instead asks the kernel for the entire table in
one ``NtQuerySystemInformation(SystemProcessInformation)`` call — the same structure psutil uses
internally — so the cost is one call per scan regardless of process count. Other platforms use
psutil, whose ``/proc`` backend is already cheap.

**CPU needs two readings**, exactly like system CPU: each backend reports cumulative CPU seconds
per process, and :class:`ProcessSampler` turns two scans into a percentage, keyed by
``(pid, create_time)`` so a recycled pid is never compared with a different program. The very
first scan only primes the baselines (``warming_up``).
"""

from __future__ import annotations

import logging
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

import psutil

log = logging.getLogger("resmon.collector.processes")

# Windows reports idle time as a "process" with pid 0; it would top every CPU list.
IGNORED_PIDS = frozenset({0})


@dataclass(frozen=True)
class RawProcess:
    pid: int
    name: str
    create_time: float  # any stable per-process value; only used to detect pid reuse
    cpu_seconds: float  # cumulative user + kernel time
    rss_bytes: int


class ProcessTable(Protocol):
    def scan(self) -> tuple[list[RawProcess], int]:
        """Return ``(processes, skipped_access_denied)``."""
        ...


# --------------------------------------------------------------------------------------
# Backends
# --------------------------------------------------------------------------------------


class PsutilProcessTable:
    """Portable backend (Linux, macOS, and the Windows fallback)."""

    def scan(self) -> tuple[list[RawProcess], int]:
        rows: list[RawProcess] = []
        skipped = 0
        for proc in psutil.process_iter():
            try:
                with proc.oneshot():
                    times = proc.cpu_times()
                    rows.append(RawProcess(
                        pid=proc.pid,
                        name=proc.name(),
                        create_time=proc.create_time(),
                        cpu_seconds=times.user + times.system,
                        rss_bytes=proc.memory_info().rss,
                    ))
            except (psutil.NoSuchProcess, psutil.ZombieProcess):
                continue
            except (psutil.AccessDenied, OSError):
                skipped += 1
        return rows, skipped


class WindowsProcessTable:
    """Whole process table in one ``NtQuerySystemInformation`` call (64-bit Windows)."""

    _SYSTEM_PROCESS_INFORMATION = 5
    _STATUS_INFO_LENGTH_MISMATCH = 0xC0000004

    def __init__(self) -> None:
        import ctypes
        from ctypes import wintypes

        if ctypes.sizeof(ctypes.c_void_p) != 8:
            raise OSError("WindowsProcessTable supports 64-bit Python only")
        self._ctypes = ctypes

        class UnicodeString(ctypes.Structure):
            _fields_ = [("Length", wintypes.USHORT), ("MaximumLength", wintypes.USHORT),
                        ("Buffer", ctypes.c_void_p)]

        # SYSTEM_PROCESS_INFORMATION, documented prefix of the structure (winternl.h).
        class SystemProcessInformation(ctypes.Structure):
            _fields_ = [
                ("NextEntryOffset", wintypes.ULONG),
                ("NumberOfThreads", wintypes.ULONG),
                ("WorkingSetPrivateSize", ctypes.c_longlong),
                ("HardFaultCount", wintypes.ULONG),
                ("NumberOfThreadsHighWatermark", wintypes.ULONG),
                ("CycleTime", ctypes.c_ulonglong),
                ("CreateTime", ctypes.c_longlong),
                ("UserTime", ctypes.c_longlong),
                ("KernelTime", ctypes.c_longlong),
                ("ImageName", UnicodeString),
                ("BasePriority", ctypes.c_long),
                ("UniqueProcessId", ctypes.c_void_p),
                ("InheritedFromUniqueProcessId", ctypes.c_void_p),
                ("HandleCount", wintypes.ULONG),
                ("SessionId", wintypes.ULONG),
                ("UniqueProcessKey", ctypes.c_void_p),
                ("PeakVirtualSize", ctypes.c_size_t),
                ("VirtualSize", ctypes.c_size_t),
                ("PageFaultCount", wintypes.ULONG),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
            ]

        self._info_type = SystemProcessInformation
        self._query = ctypes.WinDLL("ntdll").NtQuerySystemInformation
        self._query.restype = ctypes.c_ulong
        self._query.argtypes = [ctypes.c_ulong, ctypes.c_void_p, ctypes.c_ulong,
                                ctypes.POINTER(ctypes.c_ulong)]
        self._size = 1 << 20

    def scan(self) -> tuple[list[RawProcess], int]:
        ctypes = self._ctypes
        while True:
            buffer = ctypes.create_string_buffer(self._size)
            needed = ctypes.c_ulong(0)
            status = self._query(self._SYSTEM_PROCESS_INFORMATION, buffer, self._size,
                                 ctypes.byref(needed))
            if status == self._STATUS_INFO_LENGTH_MISMATCH:
                self._size = max(self._size * 2, needed.value + (64 << 10))
                continue
            if status != 0:
                raise OSError(f"NtQuerySystemInformation failed: 0x{status:08X}")
            break

        base = ctypes.addressof(buffer)
        rows: list[RawProcess] = []
        offset = 0
        while True:
            info = self._info_type.from_address(base + offset)
            pid = int(info.UniqueProcessId or 0)
            if info.ImageName.Buffer and info.ImageName.Length:
                name = ctypes.wstring_at(info.ImageName.Buffer, info.ImageName.Length // 2)
            else:
                name = "System Idle Process" if pid == 0 else f"pid {pid}"
            rows.append(RawProcess(
                pid=pid,
                name=name,
                create_time=float(info.CreateTime),
                cpu_seconds=(info.UserTime + info.KernelTime) / 1e7,  # 100 ns units
                rss_bytes=int(info.WorkingSetSize),  # what psutil reports as rss on Windows
            ))
            if info.NextEntryOffset == 0:
                break
            offset += info.NextEntryOffset
        return rows, 0  # the kernel table needs no per-process access rights


def default_table() -> ProcessTable:
    if sys.platform == "win32":
        try:
            return WindowsProcessTable()
        except (OSError, AttributeError) as exc:
            log.warning("bulk process table unavailable (%s); using psutil", exc)
    return PsutilProcessTable()


# --------------------------------------------------------------------------------------
# Sampler and monitor
# --------------------------------------------------------------------------------------


class ProcessSampler:
    """Two scans -> per-process CPU % (whole-machine scale) and the top N lists."""

    def __init__(
        self,
        table: ProcessTable | None = None,
        *,
        cpu_count: int | None = None,
        mem_total: int | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        now_ms: Callable[[], int] = lambda: int(time.time() * 1000),
    ) -> None:
        self.table = table or default_table()
        self.cpu_count = cpu_count or psutil.cpu_count(logical=True) or 1
        self.mem_total = mem_total or psutil.virtual_memory().total
        self._monotonic = monotonic
        self._now_ms = now_ms
        self._previous: dict[tuple[int, float], float] = {}
        self._previous_at: float | None = None
        self.scans = 0

    def sample(self, limit: int = 5) -> dict[str, Any]:
        started = time.perf_counter()
        processes, skipped = self.table.scan()
        now = self._monotonic()
        elapsed = None if self._previous_at is None else now - self._previous_at
        current: dict[tuple[int, float], float] = {}
        rows: list[dict[str, Any]] = []
        for proc in processes:
            if proc.pid in IGNORED_PIDS:
                continue
            key = (proc.pid, proc.create_time)
            current[key] = proc.cpu_seconds
            before = self._previous.get(key)
            cpu = None
            if elapsed and elapsed > 0 and before is not None:
                # CPU seconds used / (wall seconds x cores) = share of the whole machine.
                share = (proc.cpu_seconds - before) / (elapsed * self.cpu_count) * 100
                cpu = round(min(100.0, max(0.0, share)), 1)
            rows.append({
                "pid": proc.pid,
                "name": proc.name,
                "cpu_percent": cpu,
                "rss_bytes": proc.rss_bytes,
                "mem_percent": round(proc.rss_bytes / self.mem_total * 100, 1)
                if self.mem_total else None,
            })
        self._previous = current
        self._previous_at = now
        self.scans += 1
        by_cpu = sorted(rows, key=lambda r: (r["cpu_percent"] or 0.0, r["rss_bytes"]),
                        reverse=True)
        by_mem = sorted(rows, key=lambda r: r["rss_bytes"], reverse=True)
        return {
            "ts_ms": self._now_ms(),
            "warming_up": elapsed is None,
            "process_count": len(rows) + skipped,
            "skipped_access_denied": skipped,
            "scan_ms": round((time.perf_counter() - started) * 1000, 1),
            "backend": type(self.table).__name__,
            "top_cpu": by_cpu[:limit],
            "top_memory": by_mem[:limit],
        }


class ProcessMonitor(threading.Thread):
    """Keeps a fresh snapshot available so readers (API, detector) never scan themselves."""

    def __init__(self, sampler: ProcessSampler | None = None, *, refresh_s: float = 2.0,
                 limit: int = 5) -> None:
        super().__init__(name="resmon-processes", daemon=True)
        self.sampler = sampler or ProcessSampler()
        self.refresh_s = refresh_s
        self.limit = limit
        self._stop_event = threading.Event()
        self._latest: dict[str, Any] | None = None
        self.ready = threading.Event()

    @property
    def latest(self) -> dict[str, Any] | None:
        return self._latest  # replaced atomically; readers never see a half-built snapshot

    def refresh(self) -> dict[str, Any]:
        self._latest = self.sampler.sample(self.limit)
        return self._latest

    def run(self) -> None:
        try:
            self.refresh()  # primes per-process CPU baselines
            if self._stop_event.wait(1.0):
                return
            self.refresh()
            self.ready.set()
            while not self._stop_event.wait(self.refresh_s):
                try:
                    self.refresh()
                except Exception:  # one bad scan is not fatal to the monitor
                    log.exception("process scan failed")
        except Exception:
            log.exception("process monitor stopped")
        finally:
            self.ready.set()

    def stop(self) -> None:
        self._stop_event.set()


def attribution(snapshot: dict[str, Any] | None, metric: str, limit: int = 5) -> dict[str, Any] | None:
    """The part of a snapshot worth storing in an episode's ``detail`` (CPU / memory only).

    Disk and network bytes cannot be attributed to a process portably (L-07), so those metrics
    get ``None`` rather than a misleading list.
    """
    if snapshot is None or snapshot.get("warming_up") or metric not in ("cpu", "memory"):
        return None
    key = "top_cpu" if metric == "cpu" else "top_memory"
    return {
        "ts_ms": snapshot["ts_ms"],
        "basis": "cpu_percent" if metric == "cpu" else "rss_bytes",
        "processes": [
            {k: p[k] for k in ("pid", "name", "cpu_percent", "rss_bytes", "mem_percent")}
            for p in snapshot[key][:limit]
        ],
    }
