"""CSV / JSON export of a bounded time range, OE-02 (DECISIONS.md D-029).

Used by ``resmon db export`` and by ``GET /api/v1/export``. Rules from D-029:

* a range is **required** and bounded (:data:`MAX_RANGE_MS`); invalid ranges are rejected;
* every value keeps its stored unit, and the unit is written next to it;
* ``null`` is always an **empty field** in CSV (``null`` in JSON) — never ``0``;
* rows are streamed from a read cursor in batches, so a large export neither builds the whole
  file in memory nor holds a write lock the collector needs.

Two CSV layouts exist for samples. ``long`` (the D-029 default) has one row per
``(timestamp, metric)`` with ``value`` and ``unit`` columns — easy to filter and pivot. ``wide``
has one row per sample and one column per metric — easy to chart in a spreadsheet.
"""

from __future__ import annotations

import csv
import io
import json
import sqlite3
from collections.abc import Iterator
from datetime import datetime
from typing import Any

from resmon.storage import repository

MAX_RANGE_MS = 31 * repository.DAY_MS

# (column in the Sample payload, unit) — the stored unit, never converted.
EXPORT_METRICS: tuple[tuple[str, str], ...] = (
    ("cpu_percent", "percent"),
    ("mem_percent", "percent"),
    ("mem_used_bytes", "bytes"),
    ("mem_available_bytes", "bytes"),
    ("swap_used_bytes", "bytes"),
    ("disk_read_bps", "bytes_per_second"),
    ("disk_write_bps", "bytes_per_second"),
    ("disk_space_percent", "percent"),
    ("net_sent_bps", "bytes_per_second"),
    ("net_recv_bps", "bytes_per_second"),
    ("ctx_switches_ps", "per_second"),
    ("interrupts_ps", "per_second"),
    ("soft_interrupts_ps", "per_second"),
    ("syscalls_ps", "per_second"),
    ("process_count", "count"),
)
WIDE_HEADER = ["timestamp", "ts_ms", "interval_ms", "is_gap", *(m for m, _ in EXPORT_METRICS)]
LONG_HEADER = ["timestamp", "ts_ms", "is_gap", "metric", "value", "unit"]
EVENT_HEADER = [
    "id", "rule", "metric", "severity", "started", "ended", "duration_s", "peak_value",
    "threshold_value", "unit", "sample_count", "end_reason", "top_processes",
]

FORMATS = ("csv", "json")
LAYOUTS = ("long", "wide")
DATASETS = ("samples", "events")


class ExportError(ValueError):
    """Invalid export request (bad range, format, layout or dataset)."""


def validate(from_ms: int | None, to_ms: int | None, *, fmt: str, layout: str,
             dataset: str) -> None:
    if from_ms is None or to_ms is None:
        raise ExportError("both from and to are required (exports must be bounded)")
    if from_ms >= to_ms:
        raise ExportError("from must be earlier than to")
    if to_ms - from_ms > MAX_RANGE_MS:
        raise ExportError(f"range too large: at most {MAX_RANGE_MS // repository.DAY_MS} days")
    if fmt not in FORMATS:
        raise ExportError(f"format must be one of {', '.join(FORMATS)}")
    if layout not in LAYOUTS:
        raise ExportError(f"layout must be one of {', '.join(LAYOUTS)}")
    if dataset not in DATASETS:
        raise ExportError(f"dataset must be one of {', '.join(DATASETS)}")


def _cell(value: Any) -> Any:
    """CSV cell: ``None`` -> empty field (D-029); bools as 0/1; floats unrounded."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return int(value)
    return value


def _csv_lines(rows: Iterator[list[Any]], header: list[str]) -> Iterator[str]:
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(header)
    yield buffer.getvalue()
    for row in rows:
        buffer.seek(0)
        buffer.truncate()
        writer.writerow([_cell(v) for v in row])
        yield buffer.getvalue()


def _sample_rows(samples: Iterator[dict[str, Any]], layout: str) -> Iterator[list[Any]]:
    for s in samples:
        if layout == "wide":
            yield [s["ts_iso"], s["ts_ms"], s["interval_ms"], s["is_gap"],
                   *(s[m] for m, _ in EXPORT_METRICS)]
        else:
            for metric, unit in EXPORT_METRICS:
                yield [s["ts_iso"], s["ts_ms"], s["is_gap"], metric, s[metric], unit]


def _event_unit(metric: str) -> str:
    return "percent" if metric in ("cpu", "memory") else "bytes_per_second"


def _top_processes(event: dict[str, Any]) -> str:
    attribution = (event.get("detail") or {}).get("attribution") or {}
    names = [f"{p['name']} ({p['pid']})" for p in attribution.get("processes", [])[:3]]
    return "; ".join(names)


def _events(con: sqlite3.Connection, from_ms: int, to_ms: int) -> list[dict[str, Any]]:
    listed = repository.list_events(con, from_ms=from_ms, to_ms=to_ms, limit=100_000)
    return [repository.get_event(con, e["id"]) or e for e in reversed(listed)]  # oldest first


def _event_rows(events: list[dict[str, Any]]) -> Iterator[list[Any]]:
    for e in events:
        yield [
            e["id"], e["rule"], e["metric"], e["severity"], e["started_iso"], e["ended_iso"],
            None if e["duration_ms"] is None else e["duration_ms"] / 1000, e["peak_value"],
            e["threshold_value"], _event_unit(e["metric"]), e["sample_count"], e["end_reason"],
            _top_processes(e),
        ]


def stream(con: sqlite3.Connection, *, from_ms: int, to_ms: int, fmt: str = "csv",
           layout: str = "long", dataset: str = "samples") -> Iterator[str]:
    """Yield the export as text chunks. Call :func:`validate` first."""
    if dataset == "events":
        events = _events(con, from_ms, to_ms)
        if fmt == "csv":
            yield from _csv_lines(_event_rows(events), EVENT_HEADER)
        else:
            yield json.dumps({"from_ms": from_ms, "to_ms": to_ms, "events": events}, indent=1)
        return

    samples = repository.iter_samples(con, from_ms=from_ms, to_ms=to_ms)
    if fmt == "csv":
        yield from _csv_lines(_sample_rows(samples, layout), LONG_HEADER if layout == "long"
                              else WIDE_HEADER)
        return
    # JSON: one object per sample, streamed element by element.
    yield f'{{"from_ms":{from_ms},"to_ms":{to_ms},"units":'
    yield json.dumps(dict(EXPORT_METRICS))
    yield ',"samples":['
    first = True
    for s in samples:
        row = {"timestamp": s["ts_iso"], "ts_ms": s["ts_ms"], "interval_ms": s["interval_ms"],
               "is_gap": s["is_gap"], **{m: s[m] for m, _ in EXPORT_METRICS}}
        yield ("" if first else ",") + json.dumps(row)
        first = False
    yield "]}"


def filename(from_ms: int, to_ms: int, *, fmt: str, dataset: str) -> str:
    def stamp(ms: int) -> str:
        return datetime.fromtimestamp(ms / 1000).strftime("%Y%m%d-%H%M%S")
    return f"resmon-{dataset}-{stamp(from_ms)}-{stamp(to_ms)}.{fmt}"


def parse_time(text: str, *, now_ms: int) -> int:
    """Accept epoch milliseconds, ``now``, a local ISO date/time, or ``-<n>{m,h,d}`` relative."""
    value = text.strip()
    if value == "now":
        return now_ms
    if value.isdigit():
        return int(value)
    if value.startswith("-") and value[-1:] in ("m", "h", "d") and value[1:-1].isdigit():
        factor = {"m": 60_000, "h": 3_600_000, "d": repository.DAY_MS}[value[-1]]
        return now_ms - int(value[1:-1]) * factor
    try:
        return int(datetime.fromisoformat(value).timestamp() * 1000)
    except ValueError as exc:
        raise ExportError(
            f"cannot read time {text!r}: use epoch ms, 'now', '-30m'/'-2h'/'-1d', "
            "or an ISO date like 2026-11-04T10:00"
        ) from exc

