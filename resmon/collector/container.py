"""Container-aware CPU and memory from Linux cgroups (v2 Phase 9, ROADMAP_V2.md §11; L-12, OE-08).

Inside a container, psutil reports the whole host or VM: all of its CPUs and all of its RAM. When the container has
a cgroup CPU quota or memory limit, :class:`ContainerSource` reports CPU % against the quota (100 % = the full
allowance) and memory against the limit instead. Every other metric is passed through to the wrapped source
unchanged (disk I/O, disk space, network, per-core CPU, kernel counters).

cgroup v2 (unified hierarchy, ``cgroup.controllers`` at the mount root) is the supported path; cgroup v1 is best
effort. A read error, a missing file, or a permission problem switches that metric back to the host value for the
rest of the run, with one warning in the log. A container value is never invented: when it cannot be read, the host
value is used and the source says ``host``.

All file access goes through a root directory so the tests can use fake cgroup trees.
"""

from __future__ import annotations

import logging
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

CGROUP_ROOT = "/sys/fs/cgroup"
PROC_SELF_CGROUP = "/proc/self/cgroup"
SOURCE_CGROUP = "cgroup"
SOURCE_HOST = "host"


# ------------------------------------------------------------------------------ reading


class CgroupError(Exception):
    """A cgroup file is missing, unreadable, or has an unexpected format."""


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="ascii").strip()
    except (OSError, UnicodeDecodeError) as exc:
        raise CgroupError(f"{path.name}: {type(exc).__name__}") from None


def _int(text: str, name: str) -> int:
    try:
        return int(text)
    except ValueError:
        raise CgroupError(f"{name}: not a number: {text[:40]!r}") from None


def _stat_value(text: str, key: str, name: str) -> int:
    """One ``key value`` line from a flat-keyed file such as ``cpu.stat`` or ``memory.stat``."""
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0] == key:
            return _int(parts[1], name)
    raise CgroupError(f"{name}: no {key} line")


@dataclass(frozen=True)
class Limits:
    """What the cgroup allows; ``None`` means no limit (or none that is below the host)."""

    version: int | None  # 2, 1, or None when no cgroup hierarchy was found
    cpu_quota_cores: float | None
    memory_limit_bytes: int | None
    reason: str | None = None  # why there is no hierarchy, for /api/v1/system


class CgroupReader:
    """Reads one process's cgroup files. ``root`` and ``proc_cgroup`` exist so tests can fake them."""

    def __init__(self, root: str | Path = CGROUP_ROOT,
                 proc_cgroup: str | Path = PROC_SELF_CGROUP) -> None:
        self.root = Path(root)
        self.proc_cgroup = Path(proc_cgroup)
        self.version: int | None = None
        self.base = self.root  # v2: this process's cgroup directory

    # -- detection -----------------------------------------------------------------------
    def detect(self) -> int | None:
        """2 for a unified hierarchy, 1 for legacy controllers, ``None`` if neither is mounted."""
        if (self.root / "cgroup.controllers").is_file():
            self.version = 2
            self.base = self._v2_dir()
        elif (self.root / "memory").is_dir() or (self.root / "cpu").is_dir():
            self.version = 1
        else:
            self.version = None
        return self.version

    def _v2_dir(self) -> Path:
        """The ``0::/path`` entry of /proc/self/cgroup; with a cgroup namespace it is ``/``."""
        try:
            for line in self.proc_cgroup.read_text(encoding="ascii").splitlines():
                if line.startswith("0::"):
                    relative = line[3:].strip().lstrip("/")
                    candidate = self.root / relative if relative else self.root
                    if (candidate / "cpu.max").exists() or (candidate / "memory.max").exists():
                        return candidate
        except (OSError, UnicodeDecodeError):
            pass
        return self.root

    def _v1(self, controller: str, name: str) -> Path:
        """v1 controllers may be mounted as ``cpu``, ``cpuacct`` or a combined ``cpu,cpuacct``."""
        for directory in (controller, "cpu,cpuacct", "cpuacct,cpu"):
            path = self.root / directory / name
            if path.exists():
                return path
        return self.root / controller / name

    # -- limits --------------------------------------------------------------------------
    def cpu_quota_cores(self) -> float | None:
        if self.version == 2:
            parts = _read(self.base / "cpu.max").split()
            if not parts or parts[0] == "max":
                return None
            if len(parts) != 2:
                raise CgroupError(f"cpu.max: unexpected format {' '.join(parts)!r}")
            quota, period = _int(parts[0], "cpu.max"), _int(parts[1], "cpu.max")
        elif self.version == 1:
            quota = _int(_read(self._v1("cpu", "cpu.cfs_quota_us")), "cpu.cfs_quota_us")
            if quota < 0:  # -1 = unlimited
                return None
            period = _int(_read(self._v1("cpu", "cpu.cfs_period_us")), "cpu.cfs_period_us")
        else:
            return None
        if quota <= 0 or period <= 0:
            raise CgroupError(f"cpu quota/period not positive: {quota}/{period}")
        return quota / period

    def memory_limit_bytes(self) -> int | None:
        if self.version == 2:
            text = _read(self.base / "memory.max")
            return None if text == "max" else _int(text, "memory.max")
        if self.version == 1:
            return _int(_read(self.root / "memory" / "memory.limit_in_bytes"),
                        "memory.limit_in_bytes")
        return None

    # -- usage ---------------------------------------------------------------------------
    def cpu_usage_ns(self) -> int:
        """Cumulative CPU time used by the cgroup, in nanoseconds."""
        if self.version == 2:
            return _stat_value(_read(self.base / "cpu.stat"), "usage_usec", "cpu.stat") * 1000
        return _int(_read(self._v1("cpuacct", "cpuacct.usage")), "cpuacct.usage")

    def memory_used_bytes(self) -> int:
        """Usage minus inactive file cache: page cache the kernel reclaims before the limit bites.

        This is the "working set" that ``docker stats`` and Kubernetes report; plain ``memory.current``
        counts reclaimable cache and would make a container look full while it is not.
        """
        if self.version == 2:
            current = _int(_read(self.base / "memory.current"), "memory.current")
            inactive = _stat_value(_read(self.base / "memory.stat"), "inactive_file", "memory.stat")
        else:
            directory = self.root / "memory"
            current = _int(_read(directory / "memory.usage_in_bytes"), "memory.usage_in_bytes")
            inactive = _stat_value(_read(directory / "memory.stat"), "total_inactive_file",
                                   "memory.stat")
        return max(0, current - inactive)

    def swap_used_bytes(self) -> int | None:
        """cgroup v2 ``memory.swap.current`` when present; ``None`` means keep the host value."""
        if self.version != 2:
            return None
        path = self.base / "memory.swap.current"
        if not path.exists():
            return None
        return _int(_read(path), "memory.swap.current")


# ------------------------------------------------------------------------------ state


@dataclass
class ContainerState:
    """What ``/api/v1/system`` and ``/api/v1/health`` report; updated if a source falls back."""

    mode: str = "off"
    detected: bool = False
    cgroup_version: int | None = None
    cpu_source: str = SOURCE_HOST
    memory_source: str = SOURCE_HOST
    cpu_quota_cores: float | None = None
    memory_limit_bytes: int | None = None
    reason: str | None = None
    fallbacks: dict[str, str] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)

    def fall_back(self, metric: str, reason: str) -> None:
        with self._lock:
            if metric in self.fallbacks:
                return
            self.fallbacks[metric] = reason
            if metric == "cpu":
                self.cpu_source = SOURCE_HOST
            else:
                self.memory_source = SOURCE_HOST
            self.detected = SOURCE_CGROUP in (self.cpu_source, self.memory_source)
        log.warning("container %s: cgroup read failed (%s); using the host value from now on",
                    metric, reason)

    def payload(self) -> dict[str, Any]:
        with self._lock:
            return {
                "mode": self.mode,
                "detected": self.detected,
                "cgroup_version": self.cgroup_version,
                "cpu_source": self.cpu_source,
                "memory_source": self.memory_source,
                "cpu_quota_cores": self.cpu_quota_cores,
                "memory_limit_bytes": self.memory_limit_bytes,
                "reason": self.reason,
                "fallbacks": dict(self.fallbacks),
            }


def not_collecting_payload() -> dict[str, Any]:
    """``resmon serve``: this process does not collect, so it cannot say what the collector saw."""
    return {**ContainerState(mode="unknown", reason="not_collecting").payload(),
            "cpu_source": None, "memory_source": None}


def detect(mode: str, *, reader: CgroupReader | None = None, platform: str | None = None,
           host_cpus: int | None = None, host_memory: int | None = None) -> ContainerState:
    """Decide which metrics use cgroup values. Never raises: any problem means host values."""
    state = ContainerState(mode=mode)
    if mode == "off":
        state.reason = "container_mode = off"
        return state
    if not (platform or sys.platform).startswith("linux"):
        state.reason = "not Linux"
        return state
    reader = reader or CgroupReader()
    version = reader.detect()
    state.cgroup_version = version
    if version is None:
        state.reason = "no cgroup hierarchy found"
        return state

    reasons: list[str] = []
    try:
        cores = reader.cpu_quota_cores()
        reader.cpu_usage_ns()  # the counter must be readable too
    except CgroupError as exc:
        cores = None
        reasons.append(f"cpu: {exc}")
    # A quota at or above the host CPU count limits nothing; keep the host view then.
    if cores is not None and (host_cpus is None or cores < host_cpus):
        state.cpu_source, state.cpu_quota_cores = SOURCE_CGROUP, round(cores, 3)

    try:
        limit = reader.memory_limit_bytes()
        reader.memory_used_bytes()
    except CgroupError as exc:
        limit = None
        reasons.append(f"memory: {exc}")
    # v1 "unlimited" is a huge sentinel; any limit at or above host RAM limits nothing either.
    if limit is not None and limit > 0 and (host_memory is None or limit < host_memory):
        state.memory_source, state.memory_limit_bytes = SOURCE_CGROUP, limit

    state.detected = SOURCE_CGROUP in (state.cpu_source, state.memory_source)
    if not state.detected:
        reasons.append("no CPU quota or memory limit below the host")
    state.reason = "; ".join(reasons) or None
    for reason in reasons:
        if ": " in reason and not reason.startswith("no "):
            log.warning("container detection: %s; using host values", reason)
    return state


# ------------------------------------------------------------------------------ source


class ContainerSource:
    """Wraps a host source; CPU and memory come from the cgroup where :class:`ContainerState` says so."""

    def __init__(self, base: Any, reader: CgroupReader, state: ContainerState, *,
                 monotonic_ns: Callable[[], int] = time.monotonic_ns) -> None:
        self._base = base
        self._reader = reader
        self.state = state
        self._monotonic_ns = monotonic_ns
        self._last: tuple[int, int] | None = None  # (usage_ns, monotonic_ns)
        self._swap_from_cgroup = True

    def __getattr__(self, name: str) -> Any:
        # Everything not overridden here (disk, network, per-core, kernel...) is the host source's.
        return getattr(self._base, name)

    def _cpu_sample(self) -> tuple[int, int]:
        return self._reader.cpu_usage_ns(), self._monotonic_ns()

    def prime_cpu(self) -> float:
        value = self._base.prime_cpu()  # keeps the host per-core baseline (heatmap) and fallback
        if self.state.cpu_source == SOURCE_CGROUP:
            try:
                self._last = self._cpu_sample()
            except CgroupError as exc:
                self.state.fall_back("cpu", str(exc))
        return value

    def cpu_percent(self) -> float | None:
        if self.state.cpu_source != SOURCE_CGROUP or not self.state.cpu_quota_cores:
            return self._base.cpu_percent()
        try:
            usage, now = self._cpu_sample()
        except CgroupError as exc:
            self.state.fall_back("cpu", str(exc))
            return self._base.cpu_percent()
        previous, self._last = self._last, (usage, now)
        if previous is None or now <= previous[1] or usage < previous[0]:
            return None  # first read, or the counter was reset: unavailable for one tick, never 0
        elapsed_ns = now - previous[1]
        percent = (usage - previous[0]) / (elapsed_ns * self.state.cpu_quota_cores) * 100
        return round(min(100.0, max(0.0, percent)), 1)  # short bursts can exceed the quota

    def memory(self) -> tuple[int, int, int]:
        limit = self.state.memory_limit_bytes
        if self.state.memory_source != SOURCE_CGROUP or not limit:
            return self._base.memory()
        try:
            used = min(self._reader.memory_used_bytes(), limit)
        except CgroupError as exc:
            self.state.fall_back("memory", str(exc))
            return self._base.memory()
        return limit, used, limit - used

    def swap_used(self) -> int:
        if self.state.memory_source == SOURCE_CGROUP and self._swap_from_cgroup:
            try:
                value = self._reader.swap_used_bytes()
            except CgroupError as exc:
                self._swap_from_cgroup = False
                log.warning("container swap: %s; using the host swap value", exc)
                value = None
            if value is not None:
                return value
        return self._base.swap_used()


def build_source(config: Any, base: Any | None = None, *,
                 reader: CgroupReader | None = None) -> tuple[Any, ContainerState]:
    """The collector's source for this machine plus its container state (never raises)."""
    import psutil

    from resmon.collector.metrics import PsutilSource

    base = base if base is not None else PsutilSource()
    try:
        host_cpus = psutil.cpu_count(logical=True)
        host_memory = psutil.virtual_memory().total
    except (OSError, psutil.Error):
        host_cpus = host_memory = None
    reader = reader or CgroupReader()
    state = detect(config.collector.container_mode, reader=reader, host_cpus=host_cpus,
                   host_memory=host_memory)
    if not state.detected:
        return base, state
    log.info("container limits in use: cpu=%s (%s cores), memory=%s (%s bytes), cgroup v%s",
             state.cpu_source, state.cpu_quota_cores, state.memory_source,
             state.memory_limit_bytes, state.cgroup_version)
    return ContainerSource(base, reader, state), state
