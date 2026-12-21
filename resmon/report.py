"""Standalone HTML report (v2 Phase 6, ROADMAP_V2.md §8.2).

One pure renderer shared by ``resmon report`` and ``GET /api/v1/report``, so the same database,
range and clock give byte-identical HTML. The document has no external CSS, fonts, scripts,
images or links: charts are inline SVG, styling is one ``<style>`` block with A4 print rules,
and the output is plain ASCII (anything else becomes an HTML character reference). Times are
shown in UTC because a report is often read on another machine.
"""

from __future__ import annotations

import html
import math
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from resmon import __version__, export
from resmon.alerts import format_bytes, format_metric_value
from resmon.anomaly.detector import static_limits
from resmon.config import AnomalyConfig, Config, ForecastConfig
from resmon.forecast import fmt_hours, forecast_range
from resmon.storage import repository
from resmon.thresholds import resolve_anomaly_config, resolve_override

MAX_CHART_POINTS = 240
MAX_EVENTS = 200
WINDOWS_MS: dict[str, int] = {
    "1h": 3_600_000,
    "6h": 6 * 3_600_000,
    "24h": repository.DAY_MS,
    "7d": 7 * repository.DAY_MS,
}
DEFAULT_WINDOW = "24h"
METRIC_LABELS = {
    "cpu": "CPU",
    "memory": "Memory",
    "disk_read": "Disk read",
    "disk_write": "Disk write",
    "net_sent": "Network sent",
    "net_recv": "Network received",
}

_W, _H = 720, 200
_PAD_L, _PAD_R, _PAD_T, _PAD_B = 74, 12, 12, 28
_COLORS = ("#1f5fa8", "#c2410c")


class ReportError(ValueError):
    """Invalid report range."""


def resolve_range(
    *, window: str | None, from_ms: int | None, to_ms: int | None, now_ms: int
) -> tuple[int, int]:
    """``window`` (ending now) or explicit ``from``/``to``, bounded like exports (31 days)."""
    if from_ms is not None or to_ms is not None:
        if window is not None:
            raise ReportError("use either window or from/to, not both")
        if from_ms is None:
            raise ReportError("from is required when to is given")
        end = now_ms if to_ms is None else to_ms
        try:
            export.validate(from_ms, end, fmt="csv", layout="long", dataset="samples")
        except export.ExportError as exc:
            raise ReportError(str(exc)) from exc
        return from_ms, end
    key = window or DEFAULT_WINDOW
    if key not in WINDOWS_MS:
        raise ReportError(f"window must be one of {', '.join(WINDOWS_MS)}")
    return now_ms - WINDOWS_MS[key], now_ms


def filename(from_ms: int, to_ms: int) -> str:
    def stamp(ms: int) -> str:
        return datetime.fromtimestamp(ms / 1000, UTC).strftime("%Y%m%d-%H%M%SZ")
    return f"resmon-report-{stamp(from_ms)}-{stamp(to_ms)}.html"


@dataclass(frozen=True)
class ReportInputs:
    """Everything the renderer needs besides the database; the caller decides the data source."""

    from_ms: int
    to_ms: int
    now_ms: int
    anomaly: AnomalyConfig
    forecast: ForecastConfig
    interval_ms: int
    host: Mapping[str, Any] | None = None  # None: read from collector_runs
    demo: bool = False


DEMO_HOST: dict[str, Any] = {
    "host": "demo-node",
    "platform": "Sample demo (not a real machine)",
    "python_version": "3.13",
    "psutil_version": "demo",
    "app_version": __version__,
    "sample_interval_ms": 5000,
}


def owner_inputs(con: sqlite3.Connection, config: Config, *, from_ms: int, to_ms: int,
                 now_ms: int) -> ReportInputs:
    """Real-host report: effective thresholds incl. a saved dashboard override; DB host facts."""
    raw = repository.get_app_setting_json(con, repository.THRESHOLDS_KEY)
    anomaly = resolve_anomaly_config(config.anomaly, resolve_override(raw, config.anomaly))
    return ReportInputs(from_ms=from_ms, to_ms=to_ms, now_ms=now_ms, anomaly=anomaly,
                        forecast=config.forecast, interval_ms=config.collector.interval_ms)


def demo_inputs(config: Config, *, from_ms: int, to_ms: int, now_ms: int,
                interval_ms: int) -> ReportInputs:
    """Sample report for public demo guests: fixed thresholds and fictional host facts."""
    return ReportInputs(from_ms=from_ms, to_ms=to_ms, now_ms=now_ms, anomaly=AnomalyConfig(),
                        forecast=config.forecast, interval_ms=interval_ms, host=DEMO_HOST,
                        demo=True)


# ------------------------------------------------------------------------------ formatting


def _e(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _utc(ms: int | None, *, seconds: bool = False) -> str:
    if ms is None:
        return "-"
    fmt = "%Y-%m-%d %H:%M:%S" if seconds else "%Y-%m-%d %H:%M"
    return datetime.fromtimestamp(ms / 1000, UTC).strftime(fmt) + " UTC"


def _duration(ms: int | None) -> str:
    if ms is None:
        return "open"
    seconds = ms // 1000
    if seconds < 60:
        return f"{seconds} s"
    minutes, seconds = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes} min {seconds:02d} s"
    hours, minutes = divmod(minutes, 60)
    if hours < 48:
        return f"{hours} h {minutes:02d} min"
    return f"{hours // 24} d {hours % 24} h"


def _value(metric: str, value: float | None) -> str:
    return "unavailable" if value is None else format_metric_value(metric, value)


# ------------------------------------------------------------------------------ charts


def _nice_rate_axis(max_bps: float) -> tuple[float, str, float]:
    """``(axis_max_bps, unit, unit_bytes)`` with a 1/2/5 x 10^k top in the largest fitting unit."""
    unit, size = "B", 1.0
    for name, factor in (("KiB", 1024.0), ("MiB", 1024.0**2), ("GiB", 1024.0**3)):
        if max_bps >= factor:
            unit, size = name, factor
    scaled = max(max_bps / size, 1e-9)
    power = 10 ** math.floor(math.log10(scaled))
    for step in (1, 2, 5, 10):
        if scaled <= step * power:
            return step * power * size, unit, size
    return 10 * power * size, unit, size  # pragma: no cover - loop always returns


def _axis_label(value: float, unit: str, size: float, percent: bool) -> str:
    if percent:
        return f"{value:g} %"
    return f"{value / size:g} {unit}/s"


def _chart(
    title: str,
    points: Sequence[Mapping[str, Any]],
    series: Sequence[tuple[str, str]],
    *,
    percent: bool,
    limits: Sequence[tuple[str, float]],
    from_ms: int,
    to_ms: int,
    bucket_ms: int,
) -> str:
    values = [p[key] for p in points for _label, key in series if p.get(key) is not None]
    if not values:
        return (f'<figure class="chart"><figcaption>{_e(title)}</figcaption>'
                '<p class="muted">No values recorded in this window (unavailable or not '
                'collected).</p></figure>')
    if percent:
        top, unit, size = 100.0, "%", 1.0
    else:
        top, unit, size = _nice_rate_axis(max(max(values), 1.0))
    plot_w = _W - _PAD_L - _PAD_R
    plot_h = _H - _PAD_T - _PAD_B
    span = max(1, to_ms - from_ms)

    def x(ts: int) -> float:
        return _PAD_L + plot_w * min(1.0, max(0.0, (ts - from_ms) / span))

    def y(v: float) -> float:
        return _PAD_T + plot_h * (1.0 - min(1.0, max(0.0, v / top)))

    parts: list[str] = [
        f'<svg viewBox="0 0 {_W} {_H}" width="100%" role="img" aria-label="{_e(title)}">'
    ]
    for frac in (0.0, 0.5, 1.0):
        gy = y(top * frac)
        parts.append(f'<line x1="{_PAD_L}" y1="{gy:.1f}" x2="{_W - _PAD_R}" y2="{gy:.1f}" '
                     'class="grid"/>')
        parts.append(f'<text x="{_PAD_L - 6}" y="{gy + 4:.1f}" text-anchor="end" class="tick">'
                     f'{_e(_axis_label(top * frac, unit, size, percent))}</text>')
    for frac, anchor in ((0.0, "start"), (0.5, "middle"), (1.0, "end")):
        ts = from_ms + round(span * frac)
        label = datetime.fromtimestamp(ts / 1000, UTC).strftime(
            "%m-%d %H:%M" if span > repository.DAY_MS else "%H:%M")
        parts.append(f'<text x="{x(ts):.1f}" y="{_H - 8}" text-anchor="{anchor}" class="tick">'
                     f'{label}</text>')

    notes: list[str] = []
    for label, limit in limits:
        if limit <= top:
            ly = y(limit)
            parts.append(f'<line x1="{_PAD_L}" y1="{ly:.1f}" x2="{_W - _PAD_R}" y2="{ly:.1f}" '
                         'class="limit"/>')
            parts.append(f'<text x="{_W - _PAD_R - 4}" y="{ly - 4:.1f}" text-anchor="end" '
                         f'class="tick">{_e(label)}</text>')
        else:
            notes.append(f"{label} is above the axis")

    for index, (_label, key) in enumerate(series):
        color = _COLORS[index % len(_COLORS)]
        dash = ' stroke-dasharray="6 4"' if index else ""
        segment: list[str] = []
        previous_ts: int | None = None

        def flush(seg: list[str], color: str = color, dash: str = dash) -> None:
            if len(seg) > 1:
                parts.append(f'<polyline points="{" ".join(seg)}" fill="none" '
                             f'stroke="{color}" stroke-width="1.6"{dash}/>')
            elif seg:
                cx, cy = seg[0].split(",")
                parts.append(f'<circle cx="{cx}" cy="{cy}" r="1.8" fill="{color}"/>')

        for point in points:
            value = point.get(key)
            ts = int(point["ts_ms"])
            # A missing value or a missing bucket breaks the line; nothing is drawn as 0.
            if value is None or (previous_ts is not None and ts - previous_ts > 2 * bucket_ms):
                flush(segment)
                segment = []
            if value is not None:
                segment.append(f"{x(ts):.1f},{y(float(value)):.1f}")
            previous_ts = ts
        flush(segment)
    parts.append("</svg>")

    legend = " ".join(
        f'<span class="key"><span class="swatch{" dashed" if i else ""}" '
        f'style="border-color:{_COLORS[i % len(_COLORS)]}"></span>{_e(label)}</span>'
        for i, (label, _key) in enumerate(series)
    )
    note = f' <span class="muted">({_e("; ".join(notes))})</span>' if notes else ""
    return (f'<figure class="chart"><figcaption>{_e(title)} {legend}{note}</figcaption>'
            f'{"".join(parts)}</figure>')


# ------------------------------------------------------------------------------ sections


def _host_section(host: Mapping[str, Any] | None, demo: bool) -> str:
    if not host:
        return '<p class="muted">No collector run is recorded for this range.</p>'
    rows = [
        ("Host", host.get("host")),
        ("Platform", host.get("platform")),
        ("Python", host.get("python_version")),
        ("psutil", host.get("psutil_version")),
        ("resmon (collector)", host.get("app_version")),
    ]
    interval = host.get("sample_interval_ms")
    if interval:
        rows.append(("Sample interval", f"{int(interval) / 1000:g} s"))
    body = "".join(f"<tr><th>{_e(k)}</th><td>{_e(v or '-')}</td></tr>" for k, v in rows)
    note = ('<p class="muted">Sample demo data: not a real machine.</p>' if demo else "")
    return f'<table class="facts">{body}</table>{note}'


def _summary_section(summary: Mapping[str, Any]) -> str:
    head = ("<tr><th>Metric</th><th class=\"num\">Min</th><th class=\"num\">Avg</th>"
            "<th class=\"num\">p95</th><th class=\"num\">Max</th>"
            "<th class=\"num\">Samples</th></tr>")
    rows = []
    for metric, label in METRIC_LABELS.items():
        stats = summary["metrics"].get(metric, {})
        cells = "".join(f'<td class="num">{_e(_value(metric, stats.get(k)))}</td>'
                        for k in ("min", "avg", "p95", "max"))
        rows.append(f"<tr><td>{label}</td>{cells}"
                    f'<td class="num">{int(stats.get("samples") or 0)}</td></tr>')
    meta = (f'<p class="muted">{int(summary["sample_count"])} stored rows, '
            f'{int(summary["gap_count"])} gap rows. Percentiles use the nearest-rank method.</p>')
    return f"<table>{head}{''.join(rows)}</table>{meta}"


def _thresholds_section(anomaly: AnomalyConfig, demo: bool) -> str:
    limits = static_limits(anomaly)
    rows = [(METRIC_LABELS[m], _value(m, v)) for m, v in limits.items()]
    rows += [
        ("Trigger samples", str(anomaly.trigger_samples)),
        ("Clear samples", str(anomaly.clear_samples)),
        ("Clear margin (percent limits)", f"{anomaly.clear_margin_pct:g} points"),
        ("Clear margin (rate limits)", f"{anomaly.clear_margin_ratio:g} of the limit"),
        ("Z-score", f"k = {anomaly.zscore.k:g} over {anomaly.zscore.window} samples"),
    ]
    body = "".join(f"<tr><th>{_e(k)}</th><td>{_e(v)}</td></tr>" for k, v in rows)
    source = ("Fixed sample thresholds." if demo else
              "Effective values: saved dashboard override, else environment, config file, "
              "or built-in default.")
    return f'<table class="facts">{body}</table><p class="muted">{source}</p>'


def _events_section(events: Sequence[Mapping[str, Any]], truncated: bool) -> str:
    if not events:
        return '<p class="muted">No anomaly episodes overlap this window.</p>'
    head = ("<tr><th>Started</th><th>Metric</th><th>Severity</th><th>Rule</th>"
            "<th>Duration</th><th class=\"num\">Peak</th><th class=\"num\">Threshold</th>"
            "<th>End reason</th></tr>")
    rows = []
    for ev in events:
        metric = str(ev.get("metric") or "")
        rows.append(
            f"<tr><td>{_utc(ev['started_at_ms'])}</td>"
            f"<td>{_e(METRIC_LABELS.get(metric, metric))}</td>"
            f"<td>{_e(ev.get('severity'))}</td><td>{_e(ev.get('rule'))}</td>"
            f"<td>{_duration(ev.get('duration_ms'))}</td>"
            f'<td class="num">{_e(_value(metric, ev.get("peak_value")))}</td>'
            f'<td class="num">{_e(_value(metric, ev.get("threshold_value")))}</td>'
            f"<td>{_e(ev.get('end_reason') or ('still open' if ev.get('is_open') else '-'))}"
            "</td></tr>")
    more = (f'<p class="muted">Showing the newest {MAX_EVENTS} episodes only.</p>'
            if truncated else "")
    return f"<table>{head}{''.join(rows)}</table>{more}"


def _forecast_section(fc: Mapping[str, Any]) -> str:
    current = fc.get("current")
    lines: list[str] = []
    if current:
        lines.append(
            f"<tr><th>Used now</th><td>{_e(format_bytes(current['used_bytes']))} of "
            f"{_e(format_bytes(current['total_bytes']))} ({current['used_percent']:.1f} %), "
            f"{_utc(current['ts_ms'])}</td></tr>")
    span = fc.get("span_hours")
    lines.append(f"<tr><th>Data used</th><td>{int(fc.get('samples') or 0)} samples"
                 f"{'' if span is None else ' over ' + fmt_hours(span)}</td></tr>")
    trend = fc.get("trend_bytes_per_day")
    if trend is not None:
        sign = "-" if trend < 0 else "+"
        lines.append(f"<tr><th>Trend</th><td>{sign}{_e(format_bytes(abs(trend)))} per day</td>"
                     "</tr>")
    for target in fc.get("targets") or []:
        if target["state"] == "estimated":
            text = f"{_utc(target['eta_ms'])} (in {target['days']:.1f} days)"
        else:
            text = target["message"]
        lines.append(f"<tr><th>Reaches {target['percent']} %</th><td>{_e(text)}</td></tr>")
    state = {"rising": "Rising", "not_rising": "Not rising",
             "insufficient_data": "Not enough data"}.get(fc["state"], fc["state"])
    return (f'<p><strong>{_e(state)}.</strong> {_e(fc["message"])}</p>'
            f'<table class="facts">{"".join(lines)}</table>'
            f'<p class="muted">{_e(fc["method"])}</p>')


def _notes_section(summary: Mapping[str, Any], latest: Mapping[str, Any] | None,
                   forecast_state: str) -> str:
    notes: list[str] = []
    for metric, label in METRIC_LABELS.items():
        if not summary["metrics"].get(metric, {}).get("samples"):
            notes.append(f"{label}: no values in this window (unavailable on this host or not "
                         "collected). It is left out, never drawn as 0.")
    for group, status in sorted(((latest or {}).get("availability") or {}).items()):
        if status != "ok":
            notes.append(f"Newest sample: {group.replace('_', ' ')} is {status}.")
    if summary.get("gap_count"):
        notes.append(f"{int(summary['gap_count'])} gap rows (collector stopped, sleep, or a "
                     "late tick): charts break the line there.")
    if forecast_state != "rising":
        notes.append("No fill-up date is given unless used space is rising and there is "
                     "enough data.")
    notes += [
        ("Charts are averaged into at most 240 points each; short spikes may look lower than "
         "their peak. The summary table uses every stored row."),
        ("Network totals include virtual and VPN adapters, which can double-count traffic; "
         "Windows does not count loopback traffic."),
        "Times are UTC.",
    ]
    return "<ul>" + "".join(f"<li>{_e(n)}</li>" for n in notes) + "</ul>"


_STYLE = """
:root { color-scheme: light; }
* { box-sizing: border-box; }
body { margin: 0 auto; max-width: 980px; padding: 24px; color: #1d1b18; background: #fff;
  font: 14px/1.5 -apple-system, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif; }
h1 { margin: 0 0 4px; font-size: 24px; }
h2 { margin: 28px 0 8px; padding-bottom: 4px; border-bottom: 1px solid #d6d1c8; font-size: 16px; }
.muted { color: #6b645a; font-size: 12px; }
table { width: 100%; border-collapse: collapse; font-size: 12.5px; font-variant-numeric: tabular-nums; }
th, td { padding: 5px 8px; border-bottom: 1px solid #e7e2d9; text-align: left; vertical-align: top; }
th { color: #4a453e; font-weight: 600; }
.num { text-align: right; white-space: nowrap; }
table.facts th { width: 32%; }
.charts { display: grid; grid-template-columns: 1fr; gap: 14px; }
.chart { margin: 0; padding: 8px; border: 1px solid #e7e2d9; break-inside: avoid; }
.chart figcaption { margin-bottom: 4px; font-size: 12.5px; font-weight: 600; }
.chart svg { display: block; height: auto; }
.grid { stroke: #e7e2d9; stroke-width: 1; }
.limit { stroke: #b42318; stroke-width: 1; stroke-dasharray: 3 3; }
.tick { fill: #6b645a; font-size: 11px; font-family: inherit; }
.key { margin-left: 10px; font-weight: 400; color: #4a453e; white-space: nowrap; }
.swatch { display: inline-block; width: 18px; margin-right: 4px; vertical-align: middle;
  border-top: 2px solid; }
.swatch.dashed { border-top-style: dashed; }
section { break-inside: avoid-page; }
ul { margin: 0; padding-left: 20px; }
@media (max-width: 700px) { body { padding: 12px; } }
@page { size: A4; margin: 14mm; }
@media print {
  body { max-width: none; padding: 0; font-size: 11px; }
  h2 { break-after: avoid; }
  tr { break-inside: avoid; }
}
"""


def build(con: sqlite3.Connection, inputs: ReportInputs) -> str:
    """Render the report for ``[from_ms, to_ms]`` from an open (read-only) connection."""
    from_ms, to_ms = inputs.from_ms, inputs.to_ms
    host = inputs.host if inputs.host is not None else repository.run_facts_before(con, to_ms)
    summary = repository.summary(con, from_ms=from_ms, to_ms=to_ms)
    events = repository.list_events(con, from_ms=from_ms, to_ms=to_ms, limit=MAX_EVENTS + 1)
    truncated = len(events) > MAX_EVENTS
    events = events[:MAX_EVENTS]
    bucket = repository.choose_bucket_ms(from_ms, to_ms, interval_ms=inputs.interval_ms,
                                         max_points=MAX_CHART_POINTS, requested=None)
    points = repository.series(con, from_ms=from_ms, to_ms=to_ms, bucket_ms=bucket)
    points = points[-MAX_CHART_POINTS:]  # boundary alignment can add one partial bucket
    # Availability notes only describe the newest sample when it lies inside the window.
    newest = repository.latest_sample(con)
    latest = newest if newest and from_ms <= newest["ts_ms"] <= to_ms else None
    fc = forecast_range(con, from_ms=from_ms, to_ms=to_ms, settings=inputs.forecast)
    limits = static_limits(inputs.anomaly)

    def rate_limits(first: str, second: str) -> list[tuple[str, float]]:
        """One limit line when both directions share a limit, else one per direction."""
        if limits[first] == limits[second]:
            return [(f"limit {format_metric_value(first, limits[first])}", limits[first])]
        return [(f"{METRIC_LABELS[m].split()[-1].lower()} limit "
                 + format_metric_value(m, limits[m]), limits[m]) for m in (first, second)]

    window = {"from_ms": from_ms, "to_ms": to_ms, "bucket_ms": bucket}
    charts = [
        _chart("CPU utilization (%)", points, [("CPU", "cpu_percent")], percent=True,
               limits=[(f"limit {limits['cpu']:g} %", limits["cpu"])], **window),
        _chart("Memory used (%)", points, [("Memory", "mem_percent")], percent=True,
               limits=[(f"limit {limits['memory']:g} %", limits["memory"])], **window),
        _chart("Disk throughput", points,
               [("Read", "disk_read_bps"), ("Write", "disk_write_bps")],
               percent=False, limits=rate_limits("disk_read", "disk_write"), **window),
        _chart("Network throughput", points,
               [("Received", "net_recv_bps"), ("Sent", "net_sent_bps")],
               percent=False, limits=rate_limits("net_recv", "net_sent"), **window),
    ]
    title = "resmon report" + (" (sample demo)" if inputs.demo else "")
    span_text = _duration(to_ms - from_ms)
    document = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{_e(title)} {_utc(from_ms)} to {_utc(to_ms)}</title>
<style>{_STYLE}</style>
</head>
<body>
<header>
<h1>{_e(title)}</h1>
<p class="muted">Window {_utc(from_ms, seconds=True)} to {_utc(to_ms, seconds=True)} ({span_text}).
Generated {_utc(inputs.now_ms, seconds=True)} by resmon {_e(__version__)}.</p>
</header>
<section><h2>Host</h2>{_host_section(host, inputs.demo)}</section>
<section><h2>Summary</h2>{_summary_section(summary)}</section>
<section><h2>Charts</h2><div class="charts">{"".join(charts)}</div>
<p class="muted">Each chart has at most {MAX_CHART_POINTS} points ({_duration(bucket)} buckets).
Dashed red lines are the static limits.</p></section>
<section><h2>Anomaly episodes</h2>{_events_section(events, truncated)}</section>
<section><h2>Capacity forecast</h2>{_forecast_section(fc)}</section>
<section><h2>Thresholds</h2>{_thresholds_section(inputs.anomaly, inputs.demo)}</section>
<section><h2>Notes and limitations</h2>{_notes_section(summary, latest, fc["state"])}</section>
</body>
</html>
"""
    # Plain ASCII on the wire: anything else (a host name, a mount path) becomes &#NNN;.
    return document.encode("ascii", "xmlcharrefreplace").decode("ascii")


def summary_text(con: sqlite3.Connection, inputs: ReportInputs) -> str:
    """Short plain-text summary for chat webhooks and the email body."""
    summary = repository.summary(con, from_ms=inputs.from_ms, to_ms=inputs.to_ms)
    events = repository.list_events(con, from_ms=inputs.from_ms, to_ms=inputs.to_ms,
                                    limit=MAX_EVENTS + 1)
    cpu = summary["metrics"]["cpu"]
    mem = summary["metrics"]["memory"]
    fc = forecast_range(con, from_ms=inputs.from_ms, to_ms=inputs.to_ms,
                        settings=inputs.forecast)
    count = f"{MAX_EVENTS}+" if len(events) > MAX_EVENTS else str(len(events))
    return (
        f"resmon report {_utc(inputs.from_ms)} to {_utc(inputs.to_ms)}: "
        f"CPU avg {_value('cpu', cpu['avg'])} (max {_value('cpu', cpu['max'])}), "
        f"memory avg {_value('memory', mem['avg'])}, {count} anomaly episodes. "
        f"Disk forecast: {fc['message']}"
    )
