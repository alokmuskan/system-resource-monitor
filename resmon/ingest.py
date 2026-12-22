"""Validation of agent batches for ``POST /api/v1/ingest`` (v2 Phase 10, ROADMAP_V2.md §12).

A batch carries the API ``Sample`` and ``Event`` shapes the server already returns, plus collector runs, the host's
system facts and its effective thresholds. Every value is checked here (types, ranges, timestamps, string and list
lengths) before anything is written; the first problem rejects the whole batch with its JSON path.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from typing import Any

from resmon.collector.metrics import Reading
from resmon.config import AnomalyConfig
from resmon.thresholds import validate_proposed, values_from_anomaly

MAX_BODY_BYTES = 4 * 1024 * 1024
MAX_SAMPLES = 2000
MAX_EVENTS = 500
MAX_RUNS = 20
MAX_SYSTEM_BYTES = 32 * 1024
MAX_DETAIL_BYTES = 8 * 1024
MIN_TS_MS = 946_684_800_000  # 2000-01-01: anything older is a broken clock
FUTURE_TOLERANCE_MS = 5 * 60_000  # host clocks differ; a few minutes ahead is accepted
MAX_INTERVAL_MS = 3_600_000
MAX_BYTES = 2**62
MAX_RATE = 1e15

RULES = ("static_threshold", "zscore")
METRICS = ("cpu", "memory", "disk_read", "disk_write", "net_sent", "net_recv")
SEVERITIES = ("warning", "critical")
END_REASONS = ("cleared", "collector_gap", "shutdown_unknown", "manual")
SYSTEM_KEY = "agent_system"


class IngestError(ValueError):
    def __init__(self, path: str, message: str) -> None:
        super().__init__(f"{path}: {message}")
        self.path = path
        self.message = message


@dataclass
class Batch:
    host_id: str
    samples: list[Reading] = field(default_factory=list)
    events: list[dict[str, Any]] = field(default_factory=list)
    runs: list[dict[str, Any]] = field(default_factory=list)
    system: dict[str, Any] | None = None
    thresholds: dict[str, float | int] | None = None


# ------------------------------------------------------------------------------ field checks


def _number(value: Any, path: str, *, low: float, high: float, optional: bool = True,
            integer: bool = False) -> Any:
    if value is None:
        if optional:
            return None
        raise IngestError(path, "is required")
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise IngestError(path, "must be a number")
    if integer and not isinstance(value, int):
        raise IngestError(path, "must be a whole number")
    if not math.isfinite(value) or not low <= value <= high:
        raise IngestError(path, f"must be between {low:g} and {high:g}")
    return value


def _ts(value: Any, path: str, now_ms: int, *, optional: bool = False) -> int | None:
    return _number(value, path, low=MIN_TS_MS, high=now_ms + FUTURE_TOLERANCE_MS,
                   optional=optional, integer=True)


def _text(value: Any, path: str, *, limit: int, optional: bool = False) -> str | None:
    if value is None and optional:
        return None
    if not isinstance(value, str) or len(value) > limit:
        raise IngestError(path, f"must be text of at most {limit} characters")
    return value


def _choice(value: Any, path: str, options: tuple[str, ...], *, optional: bool = False) -> Any:
    if value is None and optional:
        return None
    if value not in options:
        raise IngestError(path, f"must be one of {', '.join(options)}")
    return value


def _list(body: dict[str, Any], key: str, limit: int) -> list[Any]:
    value = body.get(key, [])
    if not isinstance(value, list):
        raise IngestError(key, "must be a list")
    if len(value) > limit:
        raise IngestError(key, f"at most {limit} items per batch")
    return value


def _json_size(value: Any) -> int:
    return len(json.dumps(value, separators=(",", ":")).encode("utf-8"))


# ------------------------------------------------------------------------------ records


def _sample(raw: Any, path: str, now_ms: int) -> Reading:
    if not isinstance(raw, dict):
        raise IngestError(path, "must be an object")

    def num(key: str, **kw: Any) -> Any:
        return _number(raw.get(key), f"{path}.{key}", **kw)

    availability = raw.get("availability", {})
    if (not isinstance(availability, dict) or len(availability) > 16
            or not all(isinstance(k, str) and len(k) <= 32 and isinstance(v, str) and len(v) <= 32
                       for k, v in availability.items())):
        raise IngestError(f"{path}.availability", "must map up to 16 short names to short text")
    cores = raw.get("cpu_per_core")
    if cores is not None:
        if not isinstance(cores, list) or len(cores) > 1024:
            raise IngestError(f"{path}.cpu_per_core", "must be a list of at most 1024 numbers")
        cores = tuple(float(_number(v, f"{path}.cpu_per_core[{i}]", low=0, high=100,
                                    optional=False)) for i, v in enumerate(cores))
    is_gap = raw.get("is_gap", False)
    if not isinstance(is_gap, bool):
        raise IngestError(f"{path}.is_gap", "must be true or false")
    return Reading(
        ts_ms=_ts(raw.get("ts_ms"), f"{path}.ts_ms", now_ms),  # type: ignore[arg-type]
        interval_ms=num("interval_ms", low=1, high=MAX_INTERVAL_MS, optional=False, integer=True),
        cpu_percent=num("cpu_percent", low=0, high=100),
        mem_total_bytes=num("mem_total_bytes", low=0, high=MAX_BYTES, integer=True),
        mem_used_bytes=num("mem_used_bytes", low=0, high=MAX_BYTES, integer=True),
        mem_available_bytes=num("mem_available_bytes", low=0, high=MAX_BYTES, integer=True),
        swap_used_bytes=num("swap_used_bytes", low=0, high=MAX_BYTES, integer=True),
        disk_read_bps=num("disk_read_bps", low=0, high=MAX_RATE),
        disk_write_bps=num("disk_write_bps", low=0, high=MAX_RATE),
        disk_space_used_bytes=num("disk_space_used_bytes", low=0, high=MAX_BYTES, integer=True),
        disk_space_total_bytes=num("disk_space_total_bytes", low=0, high=MAX_BYTES, integer=True),
        net_sent_bps=num("net_sent_bps", low=0, high=MAX_RATE),
        net_recv_bps=num("net_recv_bps", low=0, high=MAX_RATE),
        is_gap=is_gap,
        availability=dict(availability),
        errors=[],
        cpu_per_core=cores,
        ctx_switches_ps=num("ctx_switches_ps", low=0, high=MAX_RATE),
        interrupts_ps=num("interrupts_ps", low=0, high=MAX_RATE),
        soft_interrupts_ps=num("soft_interrupts_ps", low=0, high=MAX_RATE),
        syscalls_ps=num("syscalls_ps", low=0, high=MAX_RATE),
        process_count=num("process_count", low=0, high=10_000_000, integer=True),
    )


def _event(raw: Any, path: str, now_ms: int) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise IngestError(path, "must be an object")
    started = _ts(raw.get("started_at_ms"), f"{path}.started_at_ms", now_ms)
    ended = _ts(raw.get("ended_at_ms"), f"{path}.ended_at_ms", now_ms, optional=True)
    assert started is not None
    if ended is not None and ended < started:
        raise IngestError(f"{path}.ended_at_ms", "must not be before started_at_ms")
    end_reason = _choice(raw.get("end_reason"), f"{path}.end_reason", END_REASONS, optional=True)
    if (ended is None) != (end_reason is None):
        raise IngestError(f"{path}.end_reason", "is required exactly when ended_at_ms is set")
    detail = raw.get("detail") or {}
    if not isinstance(detail, dict) or _json_size(detail) > MAX_DETAIL_BYTES:
        raise IngestError(f"{path}.detail", f"must be an object of at most {MAX_DETAIL_BYTES} bytes")
    return {
        "rule": _choice(raw.get("rule"), f"{path}.rule", RULES),
        "metric": _choice(raw.get("metric"), f"{path}.metric", METRICS),
        "severity": _choice(raw.get("severity"), f"{path}.severity", SEVERITIES),
        "started_at_ms": started,
        "ended_at_ms": ended,
        "end_reason": end_reason,
        "peak_value": float(_number(raw.get("peak_value"), f"{path}.peak_value", low=-MAX_RATE,
                                    high=MAX_RATE, optional=False)),
        "threshold_value": float(_number(raw.get("threshold_value"), f"{path}.threshold_value",
                                         low=-MAX_RATE, high=MAX_RATE, optional=False)),
        "sample_count": _number(raw.get("sample_count", 0), f"{path}.sample_count", low=0,
                                high=10**9, optional=False, integer=True),
        "detail": detail,
    }


def _run(raw: Any, path: str, now_ms: int) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise IngestError(path, "must be an object")
    started = _ts(raw.get("started_at_ms"), f"{path}.started_at_ms", now_ms)
    ended = _ts(raw.get("ended_at_ms"), f"{path}.ended_at_ms", now_ms, optional=True)
    assert started is not None
    if ended is not None and ended < started:
        raise IngestError(f"{path}.ended_at_ms", "must not be before started_at_ms")
    return {
        "started_at_ms": started,
        "ended_at_ms": ended,
        "host": _text(raw.get("host"), f"{path}.host", limit=255),
        "platform": _text(raw.get("platform"), f"{path}.platform", limit=255),
        "python_version": _text(raw.get("python_version"), f"{path}.python_version", limit=32),
        "psutil_version": _text(raw.get("psutil_version"), f"{path}.psutil_version", limit=32),
        "app_version": _text(raw.get("app_version"), f"{path}.app_version", limit=32),
        "sample_interval_ms": _number(raw.get("sample_interval_ms"), f"{path}.sample_interval_ms",
                                      low=1, high=MAX_INTERVAL_MS, optional=False, integer=True),
        "exit_reason": _text(raw.get("exit_reason"), f"{path}.exit_reason", limit=32,
                             optional=True),
    }


def parse_batch(body: Any, *, now_ms: int, base_anomaly: AnomalyConfig) -> Batch:
    """Validate a decoded JSON body. Raises :class:`IngestError` on the first problem."""
    if not isinstance(body, dict):
        raise IngestError("$", "must be a JSON object")
    host_id = _text(body.get("host_id"), "host_id", limit=32)
    assert host_id is not None
    batch = Batch(host_id=host_id)
    batch.samples = [_sample(raw, f"samples[{i}]", now_ms)
                     for i, raw in enumerate(_list(body, "samples", MAX_SAMPLES))]
    seen: set[int] = set()
    for i, reading in enumerate(batch.samples):
        if reading.ts_ms in seen:
            raise IngestError(f"samples[{i}].ts_ms", "appears twice in this batch")
        seen.add(reading.ts_ms)
    batch.events = [_event(raw, f"events[{i}]", now_ms)
                    for i, raw in enumerate(_list(body, "events", MAX_EVENTS))]
    batch.runs = [_run(raw, f"runs[{i}]", now_ms)
                  for i, raw in enumerate(_list(body, "runs", MAX_RUNS))]
    system = body.get("system")
    if system is not None:
        if not isinstance(system, dict) or _json_size(system) > MAX_SYSTEM_BYTES:
            raise IngestError("system", f"must be an object of at most {MAX_SYSTEM_BYTES} bytes")
        batch.system = system
    thresholds = body.get("thresholds")
    if thresholds is not None:
        merged, fields = validate_proposed(thresholds,
                                           base_values=values_from_anomaly(base_anomaly))
        if fields:
            key, message = min(fields.items())
            raise IngestError(f"thresholds.{key}", message)
        batch.thresholds = merged
    return batch
