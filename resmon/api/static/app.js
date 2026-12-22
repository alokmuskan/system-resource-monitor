/* resmon dashboard (DASHBOARD_SPECIFICATION.md). Plain ES2020, no build step.
 *
 * Every number shown comes from the API: the client never invents, interpolates or smooths a
 * value. Missing data is shown as "unavailable" or as a break in the line, never as 0.
 */
(() => {
  "use strict";

  const API = "/api/v1";
  const WINDOWS = { "5m": 300e3, "15m": 900e3, "1h": 3600e3, "6h": 21600e3, "24h": 86400e3 };
  const WINDOW_FLOOR_MS = { "5m": 1000, "15m": 1000, "1h": 2000, "6h": 5000, "24h": 5000 };
  const BACKOFF_MS = [1000, 5000, 15000];
  const MAX_BANDS = 40;
  const MIB = 1024 * 1024;

  const COLORS = {
    cpu: "#e05a38", mem: "#2f9a90",
    diskRead: "#3c9a62", diskWrite: "#cf9321",
    netRecv: "#4488cc", netSent: "#bd6698",
    bandWarn: "rgba(176, 108, 24, 0.16)", bandCrit: "rgba(190, 55, 38, 0.16)",
    // Kernel chart: three distinct hues + dash patterns, readable on light and dark surfaces.
    ctx: "#2f9a90", intr: "#e05a38", sys: "#4488cc",
  };
  const METRIC_LABEL = {
    cpu: "CPU", memory: "MEMORY", disk_read: "DISK READ", disk_write: "DISK WRITE",
    net_sent: "NET SENT", net_recv: "NET RECV",
  };
  const CHART_METRICS = {
    cpu: ["cpu"], mem: ["memory"], disk: ["disk_read", "disk_write"], net: ["net_sent", "net_recv"],
    kernel: [],
  };

  const state = {
    window: "5m",
    refreshMs: 5000,
    system: null,
    health: null,
    latest: null,
    series: null,
    events: [],
    dismissed: new Set(),
    selectedEvent: null,
    failures: 0,
    timer: null,
    inflight: new Set(),
    collecting: false,
    theme: localStorage.getItem("resmon.theme") || "auto",
    notify: localStorage.getItem("resmon.notify") === "1",
    seenEvents: new Set(),
    eventsPrimed: false,
    heat: null,
    auth: null,
    csrfToken: "",
    alertData: null,
    alertDeliveries: null,
    alertsLoadedAt: 0,
    forecastAt: 0,
    alertsBusy: false,
    alertLoadFailed: false,
    alertHistoryFailed: false,
    alertsSeq: 0,
    thresholdData: null,
    thresholdsLoadFailed: false,
    thresholdsBusy: false,
    thresholdsSeq: 0,
    thresholdFieldErrors: {},
    thresholdPreview: null,
  };
  const THRESHOLD_RATE_KEYS = new Set([
    "disk_read_bps", "disk_write_bps", "net_sent_bps", "net_recv_bps",
  ]);
  const THRESHOLD_PREVIEW_METRICS = [
    "cpu", "memory", "disk_read", "disk_write", "net_sent", "net_recv",
  ];
  const THRESHOLD_SOURCE_LABEL = {
    ui: "saved override",
    environment: "environment",
    config: "config.toml",
    cli: "command line",
    default: "built-in default",
  };

  // ---------------------------------------------------------------- formatting (only place /1024)
  const fmtPct = (v) => (v == null ? "unavailable" : `${v.toFixed(1)} %`);
  function fmtBytes(v) {
    if (v == null) return "unavailable";
    const units = ["B", "KiB", "MiB", "GiB", "TiB"];
    let i = 0;
    let n = v;
    while (Math.abs(n) >= 1024 && i < units.length - 1) { n /= 1024; i += 1; }
    return i === 0 ? `${Math.round(n)} B` : `${n.toFixed(1)} ${units[i]}`;
  }
  const fmtRate = (v) => (v == null ? "unavailable" : `${fmtBytes(v)}/s`);
  function fmtCount(v) {
    if (v == null) return "—";
    if (Math.abs(v) < 1000) return v.toFixed(0);
    if (Math.abs(v) < 1e6) return `${(v / 1e3).toFixed(v < 1e4 ? 1 : 0)}k`;
    return `${(v / 1e6).toFixed(2)}M`;
  }
  function fmtUptime(ms) {
    const m = Math.floor(ms / 60000);
    const d = Math.floor(m / 1440);
    const h = Math.floor((m % 1440) / 60);
    return d ? `${d} d ${h} h` : h ? `${h} h ${m % 60} m` : `${m} m`;
  }
  function fmtMiB(v) {
    if (v == null) return "—";
    const m = v / MIB;
    return m === 0 ? "0" : m < 0.1 ? m.toFixed(3) : m < 10 ? m.toFixed(2).replace(/\.?0+$/, "") : m.toFixed(0);
  }
  function niceStep(raw) {
    if (!(raw > 0)) return 1;
    const mag = 10 ** Math.floor(Math.log10(raw));
    const f = raw / mag;
    return (f <= 1 ? 1 : f <= 2 ? 2 : f <= 2.5 ? 2.5 : f <= 5 ? 5 : 10) * mag;
  }
  const pad = (n) => String(n).padStart(2, "0");
  function fmtClock(ms, withSeconds = true) {
    const d = new Date(ms);
    const base = `${pad(d.getHours())}:${pad(d.getMinutes())}`;
    return withSeconds ? `${base}:${pad(d.getSeconds())}` : base;
  }
  function fmtDuration(ms) {
    if (ms == null) return "ongoing";
    const s = Math.round(ms / 1000);
    if (s < 60) return `${s} s`;
    if (s < 3600) return `${Math.floor(s / 60)} m ${s % 60} s`;
    return `${Math.floor(s / 3600)} h ${Math.floor((s % 3600) / 60)} m`;
  }
  const isPercentMetric = (m) => m === "cpu" || m === "memory";
  const fmtMetricValue = (m, v) => (isPercentMetric(m) ? fmtPct(v) : fmtRate(v));
  const $ = (sel, root = document) => root.querySelector(sel);

  // ---------------------------------------------------------------- fetch with per-endpoint guard
  async function getJSON(key, path) {
    if (state.inflight.has(key)) return { skipped: true };
    state.inflight.add(key);
    try {
      const res = await fetch(API + path, { cache: "no-store", credentials: "same-origin" });
      const body = await res.json().catch(() => null);
      if (res.status === 401) window.location.assign("/login?next=/dashboard");
      return { status: res.status, ok: res.ok, body };
    } finally {
      state.inflight.delete(key);
    }
  }

  // ---------------------------------------------------------------- charts
  const bandPlugin = {
    id: "anomalyBands",
    beforeDatasetsDraw(chart, _args, opts) {
      const events = opts && opts.events;
      if (!events || !events.length) return;
      const { ctx, chartArea: area, scales: { x } } = chart;
      ctx.save();
      for (const ev of events) {
        const start = x.getPixelForValue(ev.started_at_ms);
        const end = x.getPixelForValue(ev.ended_at_ms ?? Date.now());
        const left = Math.max(area.left, Math.min(start, end));
        const right = Math.min(area.right, Math.max(start, end));
        if (right < area.left || left > area.right) continue;
        ctx.fillStyle = ev.severity === "critical" ? COLORS.bandCrit : COLORS.bandWarn;
        ctx.fillRect(left, area.top, Math.max(2, right - left), area.bottom - area.top);
      }
      ctx.restore();
    },
  };

  /** Dashed reference line at the static anomaly threshold, labelled; off-axis limits get a note. */
  const thresholdPlugin = {
    id: "thresholdLines",
    afterDatasetsDraw(chart, _args, opts) {
      const lines = (opts && opts.lines) || [];
      if (!lines.length) return;
      const { ctx, chartArea: area, scales: { y } } = chart;
      ctx.save();
      ctx.font = "11px 'Cascadia Code', Consolas, monospace";
      ctx.textAlign = "right";
      let offAxis = 0;
      const placed = [];
      for (const line of lines) {
        if (line.value > y.max) {
          ctx.fillStyle = inkColor();
          ctx.fillText(`${line.label} ↑ (above axis)`, area.right - 4, area.top + 12 + offAxis * 13);
          offAxis += 1;
          continue;
        }
        const py = y.getPixelForValue(line.value);
        ctx.strokeStyle = COLORS.thresholdInk || inkColor();
        ctx.globalAlpha = 0.85;
        ctx.setLineDash([4, 4]);
        ctx.lineWidth = 1;
        ctx.beginPath();
        ctx.moveTo(area.left, py);
        ctx.lineTo(area.right, py);
        ctx.stroke();
        ctx.setLineDash([]);
        ctx.globalAlpha = 1;
        // Labels on a surface-coloured backing so they stay readable over the data line.
        // Stack labels upward when two limits sit close together (for example read + write).
        let labelY = py - 4;
        while (placed.some((prev) => Math.abs(prev - labelY) < 13)) labelY -= 13;
        if (labelY - 11 < area.top) labelY = area.top + 12;
        placed.push(labelY);
        const width = ctx.measureText(line.label).width;
        ctx.fillStyle = getComputedStyle(document.documentElement).getPropertyValue("--surface-1").trim();
        ctx.globalAlpha = 0.85;
        ctx.fillRect(area.right - width - 8, labelY - 11, width + 6, 13);
        ctx.globalAlpha = 1;
        ctx.fillStyle = inkColor();
        ctx.fillText(line.label, area.right - 4, labelY);
      }
      ctx.restore();
    },
  };

  function gridColor() {
    return getComputedStyle(document.documentElement).getPropertyValue("--grid").trim() || "#eee";
  }
  function inkColor() {
    return getComputedStyle(document.documentElement).getPropertyValue("--muted").trim() || "#666";
  }

  function makeChart(id, datasets, { percent, count = false }) {
    const canvas = document.getElementById(id);
    return new Chart(canvas, {
      type: "line",
      data: { datasets },
      plugins: [bandPlugin, thresholdPlugin],
      options: {
        animation: false,
        parsing: false,
        normalized: true,
        spanGaps: false,
        maintainAspectRatio: false,
        interaction: { mode: "index", intersect: false },
        elements: { point: { radius: 0, hoverRadius: 4 }, line: { borderWidth: 2, tension: 0 } },
        scales: {
          x: {
            type: "linear",
            grid: { color: gridColor() },
            ticks: {
              color: inkColor(), maxRotation: 0, autoSkipPadding: 18,
              callback: (v) => fmtClock(v, WINDOWS[state.window] <= 3600e3),
            },
          },
          y: {
            beginAtZero: true,
            min: 0,
            max: percent ? 100 : undefined,
            // Rates are stored in bytes/s; choose round ticks in MiB/s so the axis reads cleanly.
            afterDataLimits: percent || count ? undefined : (scale) => {
              const step = niceStep(Math.max(scale.max, 0.01 * MIB) / MIB / 5);
              scale.max = Math.ceil(Math.max(scale.max, 0.01 * MIB) / MIB / step) * step * MIB;
              scale.min = 0;
            },
            afterBuildTicks: percent || count ? undefined : (scale) => {
              const step = niceStep(scale.max / MIB / 5);
              const ticks = [];
              for (let v = 0; v <= scale.max / MIB + step / 2; v += step) ticks.push({ value: v * MIB });
              scale.ticks = ticks;
            },
            grid: { color: gridColor() },
            ticks: { color: inkColor(), callback: (v) => (percent ? `${v}` : count ? fmtCount(v) : fmtMiB(v)) },
          },
        },
        plugins: {
          legend: {
            display: datasets.length > 1,
            position: "top", align: "end",
            labels: { color: inkColor(), boxWidth: 18, boxHeight: 2, usePointStyle: false },
          },
          anomalyBands: { events: [] },
          thresholdLines: { lines: [] },
          tooltip: {
            callbacks: {
              title: (items) => (items.length ? new Date(items[0].parsed.x).toLocaleString() : ""),
              label: (item) => {
                const raw = item.raw || {};
                const name = item.dataset.label;
                if (item.parsed.y == null) return `${name}: unavailable`;
                if (percent) {
                  const extra = raw.used != null && raw.total != null
                    ? ` (${fmtBytes(raw.used)} / ${fmtBytes(raw.total)})` : "";
                  return `${name}: ${item.parsed.y.toFixed(1)} %${extra}`;
                }
                if (count) return `${name}: ${fmtCount(item.parsed.y)}/s`;
                return `${name}: ${fmtRate(item.parsed.y)}`;
              },
              afterBody: (items) => {
                const n = items.length && items[0].raw ? items[0].raw.n : null;
                return n && n > 1 ? `average of ${n} samples` : "";
              },
            },
          },
        },
      },
    });
  }

  const ds = (label, color, dashed = false) => ({
    label, data: [], borderColor: color, backgroundColor: color,
    borderDash: Array.isArray(dashed) ? dashed : dashed ? [6, 4] : [],
    fill: false,
  });

  const charts = {
    cpu: makeChart("chart-cpu", [ds("CPU %", COLORS.cpu)], { percent: true }),
    mem: makeChart("chart-mem", [ds("Memory %", COLORS.mem)], { percent: true }),
    disk: makeChart("chart-disk",
      [ds("Read", COLORS.diskRead), ds("Write", COLORS.diskWrite, true)], { percent: false }),
    net: makeChart("chart-net",
      [ds("Received", COLORS.netRecv), ds("Sent", COLORS.netSent, true)], { percent: false }),
    kernel: makeChart("chart-kernel", [
      ds("Context switches", COLORS.ctx),
      ds("Interrupts", COLORS.intr, true),
      ds("System calls", COLORS.sys, [2, 3]),
    ], { percent: false, count: true }),
  };

  /** Build {x, y} points, inserting a null wherever the line must break (gap or missing time). */
  function toPoints(points, bucketMs, pick) {
    const out = [];
    let prev = null;
    for (const p of points) {
      if (prev !== null && (p.any_gap || p.ts_ms - prev > 2.5 * bucketMs)) {
        out.push({ x: Math.round((prev + p.ts_ms) / 2), y: null });
      }
      const extra = pick(p);
      out.push({ x: p.ts_ms, n: p.sample_count, ...extra });
      prev = p.ts_ms;
    }
    return out;
  }

  function setPlaceholder(chartKey, text) {
    const box = charts[chartKey].canvas.parentElement;
    const ph = $(".placeholder", box);
    if (text) { ph.textContent = text; ph.hidden = false; } else { ph.hidden = true; }
  }

  function renderCharts() {
    const s = state.series;
    if (!s) return;
    const b = s.bucket_applied_ms;
    const now = Date.now();
    const from = now - WINDOWS[state.window];
    const pts = s.points;

    charts.cpu.data.datasets[0].data = toPoints(pts, b, (p) => ({ y: p.cpu_percent }));
    charts.mem.data.datasets[0].data = toPoints(pts, b, (p) => ({
      y: p.mem_percent, used: p.mem_used_bytes, total: p.mem_total_bytes,
    }));
    charts.disk.data.datasets[0].data = toPoints(pts, b, (p) => ({ y: p.disk_read_bps }));
    charts.disk.data.datasets[1].data = toPoints(pts, b, (p) => ({ y: p.disk_write_bps }));
    charts.net.data.datasets[0].data = toPoints(pts, b, (p) => ({ y: p.net_recv_bps }));
    charts.net.data.datasets[1].data = toPoints(pts, b, (p) => ({ y: p.net_sent_bps }));
    const kernel = charts.kernel.data.datasets;
    kernel[0].data = toPoints(pts, b, (p) => ({ y: p.ctx_switches_ps }));
    kernel[1].data = toPoints(pts, b, (p) => ({ y: p.interrupts_ps }));
    kernel[2].data = toPoints(pts, b, (p) => ({ y: p.syscalls_ps }));
    // A counter this OS never reports (syscalls on Linux) is left out, not drawn as a flat 0.
    for (const d of kernel) d.hidden = !d.data.some((p) => p.y != null);

    const t = state.health && state.health.thresholds;
    const pctLine = (v) => [{ value: v, label: `limit ${v} %` }];
    const rateLines = (a, b2, la, lb) => (a === b2 ? [{ value: a, label: `limit ${fmtRate(a)}` }]
      : [{ value: a, label: `${la} limit ${fmtRate(a)}` }, { value: b2, label: `${lb} limit ${fmtRate(b2)}` }]);
    charts.cpu.options.plugins.thresholdLines.lines = t ? pctLine(t.cpu_percent) : [];
    charts.mem.options.plugins.thresholdLines.lines = t ? pctLine(t.memory_percent) : [];
    charts.disk.options.plugins.thresholdLines.lines = t
      ? rateLines(t.disk_read_bps, t.disk_write_bps, "read", "write") : [];
    charts.net.options.plugins.thresholdLines.lines = t
      ? rateLines(t.net_recv_bps, t.net_sent_bps, "recv", "sent") : [];

    const avail = (state.latest && state.latest.availability) || {};
    for (const [key, chart] of Object.entries(charts)) {
      chart.options.scales.x.min = from;
      chart.options.scales.x.max = now;
      const metrics = CHART_METRICS[key];
      chart.options.plugins.anomalyBands.events = state.events
        .filter((e) => metrics.includes(e.metric)).slice(0, MAX_BANDS);
      const hasValue = chart.data.datasets.some((d) => d.data.some((p) => p.y != null));
      let msg = "";
      const stopped = state.health && state.health.collector.state === "stopped";
      if (!pts.length) {
        msg = !state.collecting ? "No data in this range"
          : stopped ? "No samples recorded yet — start 'resmon run' or 'resmon collect'" : "waiting for the first sample…";
      }
      else if (!hasValue && key === "kernel") msg = "No kernel counters in this range (recorded from v1.0 on)";
      else if (!hasValue) {
        const group = key === "disk" ? "disk_io" : key === "net" ? "network" : key === "mem" ? "memory" : "cpu";
        const why = avail[group] && avail[group] !== "ok" ? ` (${avail[group].replace("_", " ")})` : "";
        msg = `${key === "disk" ? "Disk I/O" : key === "net" ? "Network" : key.toUpperCase()} unavailable${why}`;
      }
      setPlaceholder(key, msg);
      chart.update("none");
    }
    if (pts.length > 1200) console.warn(`series has ${pts.length} points (> 1200)`);
  }

  // ---------------------------------------------------------------- KPI tiles
  function openSeverity(metric) {
    let sev = null;
    for (const e of state.events) {
      if (e.is_open && e.metric === metric) sev = sev === "critical" ? sev : e.severity;
    }
    return sev;
  }

  function setTile(id, { value, valueClass = "", sub, bar, barClass = "", title = "" }) {
    const tile = document.getElementById(id);
    const v = $('[data-field="value"]', tile);
    v.textContent = value;
    v.className = `value ${tile.id === "tile-net" ? "net" : ""} ${valueClass}`.trim();
    v.title = title;
    if (sub !== undefined) $('[data-field="sub"]', tile).textContent = sub;
    const barEl = $('[data-field="bar"]', tile);
    if (barEl) {
      barEl.style.width = bar == null ? "0" : `${Math.max(0, Math.min(100, bar))}%`;
      barEl.className = barClass;
    }
  }

  function drawSparkline() {
    const canvas = $("#tile-cpu .spark");
    const ctx = canvas.getContext("2d");
    const w = canvas.width;
    const h = canvas.height;
    ctx.clearRect(0, 0, w, h);
    const pts = state.series ? state.series.points.slice(-60) : [];
    if (pts.length < 2) return;
    ctx.strokeStyle = COLORS.cpu;
    ctx.lineWidth = 2;
    ctx.beginPath();
    let pen = false;
    pts.forEach((p, i) => {
      const x = (i / (pts.length - 1)) * (w - 2) + 1;
      if (p.cpu_percent == null || p.any_gap) { pen = false; return; }
      const y = h - 2 - (p.cpu_percent / 100) * (h - 4);
      if (pen) ctx.lineTo(x, y); else ctx.moveTo(x, y);
      pen = true;
    });
    ctx.stroke();
  }

  function renderTiles() {
    const s = state.latest;
    const stopped = state.health && state.health.collector.state === "stopped";
    if (!s) {
      // With no collector in this process, nothing is being collected: say so instead of "collecting…".
      const text = state.collecting ? (stopped ? "no samples recorded yet" : "collecting…") : "—";
      for (const id of ["tile-cpu", "tile-mem", "tile-disk", "tile-net"]) {
        setTile(id, { value: text, valueClass: "unavailable" });
      }
      return;
    }
    const a = s.availability || {};
    const why = (g) => (a[g] && a[g] !== "ok" ? `${g.replace("_", " ")}: ${a[g]}` : "");

    const cpuSev = openSeverity("cpu");
    setTile("tile-cpu", {
      value: fmtPct(s.cpu_percent),
      valueClass: s.cpu_percent == null ? "unavailable" : (cpuSev || ""),
      sub: (() => {
        // A stale "current" value must say how old it is (serve mode over old history, or a stall).
        // Age comes from the server's clock (/health), never the browser's, so client clock skew
        // cannot mislabel a live value.
        const c = state.health && state.health.collector;
        if (c && c.last_sample_age_ms != null && c.last_sample_age_ms > 3 * c.interval_ms) {
          return `last sample ${new Date(s.ts_ms).toLocaleString()}`;
        }
        return s.process_count == null ? "all logical cores"
          : `${s.process_count} processes · ${fmtCount(s.ctx_switches_ps)} context switches/s`;
      })(),
      title: why("cpu"),
    });
    drawSparkline();

    const memSev = openSeverity("memory");
    setTile("tile-mem", {
      value: fmtPct(s.mem_percent),
      valueClass: s.mem_percent == null ? "unavailable" : (memSev || ""),
      sub: s.mem_used_bytes == null ? "unavailable"
        : `${fmtBytes(s.mem_used_bytes)} / ${fmtBytes(s.mem_total_bytes)} · swap ${fmtBytes(s.swap_used_bytes)}`,
      bar: s.mem_percent, barClass: memSev || "", title: why("memory"),
    });

    const dp = s.disk_space_percent;
    // Display-only affordance (not an anomaly rule): amber at >= 85 %, red at >= 95 %.
    const diskClass = dp == null ? "" : dp >= 95 ? "critical" : dp >= 85 ? "warning" : "";
    const mount = state.system ? state.system.monitored_disk_space_path : "";
    setTile("tile-disk", {
      value: fmtPct(dp),
      valueClass: dp == null ? "unavailable" : "",
      sub: s.disk_space_used_bytes == null ? "unavailable"
        : `${fmtBytes(s.disk_space_used_bytes)} / ${fmtBytes(s.disk_space_total_bytes)} on ${mount}${diskClass ? " · nearly full" : ""}`,
      bar: dp, barClass: diskClass, title: why("disk_space"),
    });

    setTile("tile-net", {
      value: s.net_recv_bps == null && s.net_sent_bps == null ? "unavailable"
        : `↓ ${fmtRate(s.net_recv_bps)}\n↑ ${fmtRate(s.net_sent_bps)}`,
      valueClass: s.net_recv_bps == null ? "unavailable" : "",
      title: why("network"),
    });
    $('#tile-net [data-field="value"]').style.whiteSpace = "pre-line";
    $('#tile-net [data-field="disk"]').textContent =
      `disk I/O: read ${fmtRate(s.disk_read_bps)} · write ${fmtRate(s.disk_write_bps)}`;

    $("#cpu-latest").textContent = `now ${fmtPct(s.cpu_percent)}`;
    $("#mem-latest").textContent = `now ${fmtPct(s.mem_percent)}`;
    $("#disk-latest").textContent = `now R ${fmtRate(s.disk_read_bps)} · W ${fmtRate(s.disk_write_bps)}`;
    $("#net-latest").textContent = `now ↓ ${fmtRate(s.net_recv_bps)} · ↑ ${fmtRate(s.net_sent_bps)}`;
    $("#kernel-latest").textContent = s.ctx_switches_ps == null ? ""
      : `now ${fmtCount(s.ctx_switches_ps)} ctx · ${fmtCount(s.interrupts_ps)} intr` +
        (s.syscalls_ps == null ? "" : ` · ${fmtCount(s.syscalls_ps)} syscalls`);
    const cores = s.cpu_per_core;
    if (cores && cores.length) {
      let busiest = 0;
      cores.forEach((v, i) => { if (v > cores[busiest]) busiest = i; });
      const idle = cores.filter((v) => v < 1).length;
      $("#cores-latest").textContent =
        `busiest CPU ${busiest} at ${cores[busiest].toFixed(0)} % · ${idle} of ${cores.length} idle`;
    } else {
      $("#cores-latest").textContent = "";
    }
  }

  // ---------------------------------------------------------------- per-core heatmap
  const HEAT_LEFT = 46;
  const HEAT_BOTTOM = 18;

  function heatRgb() {
    return getComputedStyle(document.documentElement).getPropertyValue("--heat").trim() || "29, 78, 216";
  }

  function heatColumns() {
    const width = $("#heatmap-box").clientWidth || 600;
    return Math.max(30, Math.min(240, Math.floor((width - HEAT_LEFT) / 4)));
  }

  function drawHeatmap() {
    const box = $("#heatmap-box");
    const canvas = $("#heatmap");
    const ph = $(".placeholder", box);
    const h = state.heat;
    if (!h || !h.cores) {
      ph.textContent = h ? "No per-core data in this range (recorded from v1.0 on)" : "loading…";
      ph.hidden = false;
      return;
    }
    ph.hidden = true;
    const dpr = window.devicePixelRatio || 1;
    const w = box.clientWidth;
    const ht = box.clientHeight;
    canvas.width = Math.round(w * dpr);
    canvas.height = Math.round(ht * dpr);
    const ctx = canvas.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, ht);
    const plotW = w - HEAT_LEFT;
    const plotH = ht - HEAT_BOTTOM;
    const cellW = plotW / h.columns;
    const cellH = plotH / h.cores;
    const rgb = heatRgb();
    for (let core = 0; core < h.cores; core += 1) {
      const row = h.matrix[core];
      for (let col = 0; col < h.columns; col += 1) {
        const v = row[col];
        if (v == null) continue;  // no sample: leave the surface showing, never paint "0 %"
        ctx.fillStyle = `rgba(${rgb}, ${0.08 + 0.92 * Math.min(100, Math.max(0, v)) / 100})`;
        ctx.fillRect(HEAT_LEFT + col * cellW, core * cellH, Math.ceil(cellW), Math.max(1, cellH - 1));
      }
    }
    ctx.fillStyle = inkColor();
    ctx.font = "11px 'Cascadia Code', Consolas, monospace";
    ctx.textBaseline = "middle";
    ctx.textAlign = "right";
    const labelEvery = Math.ceil(12 / cellH);
    for (let core = 0; core < h.cores; core += labelEvery) {
      ctx.fillText(`CPU ${core}`, HEAT_LEFT - 6, core * cellH + cellH / 2);
    }
    ctx.textBaseline = "alphabetic";
    const short = WINDOWS[state.window] <= 3600e3;
    [[0, "left"], [0.5, "center"], [1, "right"]].forEach(([f, align]) => {
      ctx.textAlign = align;
      ctx.fillText(fmtClock(h.from_ms + f * (h.to_ms - h.from_ms), short), HEAT_LEFT + f * plotW, ht - 4);
    });
  }

  function heatTip(ev) {
    const h = state.heat;
    const tip = $("#heatmap-tip");
    const box = $("#heatmap-box");
    if (!h || !h.cores) { tip.hidden = true; return; }
    const rect = box.getBoundingClientRect();
    const x = ev.clientX - rect.left;
    const y = ev.clientY - rect.top;
    const plotW = rect.width - HEAT_LEFT;
    const plotH = rect.height - HEAT_BOTTOM;
    const col = Math.floor(((x - HEAT_LEFT) / plotW) * h.columns);
    const core = Math.floor((y / plotH) * h.cores);
    if (x < HEAT_LEFT || col < 0 || col >= h.columns || core < 0 || core >= h.cores) { tip.hidden = true; return; }
    const v = h.matrix[core][col];
    const start = h.from_ms + col * h.bucket_ms;
    tip.textContent = `CPU ${core} · ${fmtClock(start)}–${fmtClock(start + h.bucket_ms)} · ` +
      (v == null ? "no samples" : `${v.toFixed(1)} % (avg of ${h.column_samples[col]})`);
    tip.hidden = false;
    tip.style.left = `${Math.min(x + 12, rect.width - tip.offsetWidth - 4)}px`;
    tip.style.top = `${Math.max(0, y - 30)}px`;
  }

  // ---------------------------------------------------------------- notifications (local only)
  function notifyNewEvents() {
    const open = state.events.filter((e) => e.is_open);
    if (!state.eventsPrimed) {  // events that were already open when the page loaded are not "new"
      for (const e of open) state.seenEvents.add(e.id);
      state.eventsPrimed = true;
      return;
    }
    if (state.auth && state.auth.mode === "demo") return;
    for (const e of open) {
      if (state.seenEvents.has(e.id)) continue;
      state.seenEvents.add(e.id);
      if (!state.notify || !("Notification" in window) || Notification.permission !== "granted") continue;
      const n = new Notification(`${METRIC_LABEL[e.metric]} ${e.severity}`, {
        body: `peak ${fmtMetricValue(e.metric, e.peak_value)} · limit ${fmtMetricValue(e.metric, e.threshold_value)}` +
          ` · ${e.rule === "zscore" ? "z-score" : "static threshold"}`,
        tag: `resmon-${e.id}`,
      });
      n.onclick = () => { window.focus(); showEventDetail(e.id); };
    }
  }

  function renderNotifyButton() {
    const btn = $("#notify-btn");
    if (state.auth && state.auth.mode === "demo") {
      btn.disabled = true;
      btn.textContent = "Alerts (sign in)";
      btn.setAttribute("aria-pressed", "false");
      btn.title = "Sign in as owner to use browser alerts on real data";
      return;
    }
    btn.disabled = false;
    if (!("Notification" in window)) {
      btn.disabled = true;
      btn.textContent = "Alerts n/a";
      btn.title = "This browser does not support desktop notifications";
      return;
    }
    const on = state.notify && Notification.permission === "granted";
    btn.textContent = on ? "Alerts on" : "Alerts off";
    btn.setAttribute("aria-pressed", String(on));
    btn.title = "Desktop notification when an anomaly opens (browser only, nothing leaves this machine)";
  }

  // ---------------------------------------------------------------- auth mode
  function renderAuth() {
    const mode = state.auth ? state.auth.mode : "open";
    const demo = mode === "demo";
    document.body.classList.toggle("demo-mode", demo);
    const banner = $("#demo-banner");
    if (banner) banner.hidden = !demo;
    const btn = $("#auth-btn");
    if (btn) {
      btn.hidden = !(mode === "demo" || mode === "owner");
      btn.textContent = mode === "owner" ? "Sign out" : "Sign in";
      btn.title = mode === "owner"
        ? "Sign out of the owner dashboard"
        : "Sign in as owner to see real host data";
    }
    renderNotifyButton();
    renderAlerts();
    renderThresholds();
  }

  async function loadAuth() {
    try {
      const res = await fetch(`${API}/auth/session`, { cache: "no-store", credentials: "same-origin" });
      if (!res.ok) return;
      const body = await res.json().catch(() => null);
      if (!body) return;
      state.auth = body;
      state.csrfToken = body.csrf_token || "";
    } catch (_) { /* keep open/local behavior */ }
    renderAuth();
  }

  // ---------------------------------------------------------------- alert delivery management
  function setAlertAction(text, isError = false) {
    const el = $("#alerts-action");
    if (!el) return;
    if (!text) {
      el.hidden = true;
      el.textContent = "";
      el.classList.remove("error");
      return;
    }
    el.textContent = text;
    el.classList.toggle("error", Boolean(isError));
    el.hidden = false;
  }

  async function alertRequest(method, path, body) {
    const headers = {};
    if (state.csrfToken) headers["X-Resmon-CSRF"] = state.csrfToken;
    const options = { method, credentials: "same-origin", cache: "no-store", headers };
    if (body !== undefined) {
      headers["Content-Type"] = "application/json";
      options.body = JSON.stringify(body);
    }
    try {
      const res = await fetch(API + path, options);
      const payload = await res.json().catch(() => null);
      return { ok: res.ok, status: res.status, body: payload };
    } catch (_) {
      return { ok: false, status: 0, body: null };
    }
  }

  function alertErrorText(r, fallback) {
    if (r && r.body && r.body.error && r.body.error.message) return r.body.error.message;
    if (r && r.status === 429) return "too many test messages; wait a minute";
    return fallback;
  }

  function channelDetails(ch) {
    if (ch.status === "disabled") return "channel is disabled";
    if (ch.name === "webhook") {
      if (ch.status === "ready") return `${ch.kind} · ${ch.timeout_s} s timeout`;
      return ch.reason || "webhook is not configured";
    }
    if (ch.status === "ready") {
      const to = Array.isArray(ch.to) && ch.to.length ? ch.to.join(", ") : "no recipients";
      return `${ch.host}:${ch.port} · from ${ch.from || "unset"} · to ${to}`;
    }
    return ch.reason || "email is not configured";
  }

  function renderAlertChannels(data) {
    const tbody = $("#alert-channels-table tbody");
    if (!tbody) return;
    const rows = (data.channels || []).map((ch) => {
      const tr = document.createElement("tr");
      const name = document.createElement("td");
      name.textContent = ch.name;
      const status = document.createElement("td");
      const badge = document.createElement("span");
      badge.className = `alert-status ${ch.status}`;
      badge.textContent = ch.status === "not_configured" ? "not configured" : ch.status;
      status.appendChild(badge);
      const details = document.createElement("td");
      details.textContent = channelDetails(ch);
      const test = document.createElement("td");
      const button = document.createElement("button");
      button.type = "button";
      button.className = "alert-action";
      button.textContent = "Send test";
      const ready = data.enabled && ch.status === "ready";
      button.disabled = state.alertsBusy || !ready;
      button.title = ready ? `Send a test ${ch.name} message` : (ch.reason || "channel is not ready");
      button.addEventListener("click", () => sendAlertTest(ch.name));
      test.appendChild(button);
      tr.append(name, status, details, test);
      return tr;
    });
    tbody.replaceChildren(...rows);
  }

  function deliveryDetail(d) {
    const parts = [];
    if (d.reason) parts.push(d.reason);
    if (d.last_error) parts.push(d.last_error);
    if (d.attempts) parts.push(`attempt ${d.attempts}`);
    if (d.next_retry_at_ms) parts.push(`retry ${new Date(d.next_retry_at_ms).toLocaleTimeString()}`);
    return parts.join(" · ") || "—";
  }

  function renderAlertHistory() {
    const tbody = $("#alert-history-table tbody");
    const empty = $("#alerts-history-empty");
    const table = $("#alert-history-table");
    const count = $("#alerts-history-count");
    if (!tbody || !empty || !table) return;
    if (state.alertHistoryFailed) {
      table.hidden = true;
      empty.textContent = "Could not load delivery history.";
      empty.hidden = false;
      if (count) count.textContent = "unavailable";
      return;
    }
    const rows = state.alertDeliveries;
    if (!rows) {
      table.hidden = true;
      empty.textContent = "loading…";
      empty.hidden = false;
      if (count) count.textContent = "";
      return;
    }
    if (count) count.textContent = `${rows.length} shown`;
    if (!rows.length) {
      table.hidden = true;
      empty.textContent = "No alert deliveries yet.";
      empty.hidden = false;
      tbody.replaceChildren();
      return;
    }
    empty.hidden = true;
    table.hidden = false;
    tbody.replaceChildren(...rows.map((d) => {
      const tr = document.createElement("tr");
      const cells = [
        [new Date(d.created_at_ms).toLocaleString(), ""],
        [d.channel, ""],
        [d.trigger, ""],
        [d.reason ? `${d.status} (${d.reason})` : d.status, ""],
        [d.event_id == null ? "test" : `#${d.event_id}`, ""],
        [deliveryDetail(d), "alert-detail-cell"],
      ];
      cells.forEach(([text, cls]) => {
        const td = document.createElement("td");
        td.textContent = text;
        if (cls) td.className = cls;
        tr.appendChild(td);
      });
      return tr;
    }));
  }

  function renderAlerts() {
    const meta = $("#alerts-meta");
    const demoNote = $("#alerts-demo-note");
    const content = $("#alerts-content");
    if (!meta || !demoNote || !content) return;
    const mode = state.auth ? state.auth.mode : "open";
    const demo = mode === "demo";
    demoNote.hidden = !demo;
    content.hidden = demo;
    if (demo) {
      meta.textContent = "owner only";
      return;
    }
    const data = state.alertData;
    const loadError = $("#alerts-load-error");
    if (loadError) loadError.hidden = !state.alertLoadFailed;
    const disabledNote = $("#alerts-disabled");
    if (!data) {
      meta.textContent = state.alertLoadFailed ? "unavailable" : "loading…";
      if (disabledNote) disabledNote.hidden = true;
      const muteText = $("#alerts-mute-text");
      if (muteText) muteText.textContent = state.alertLoadFailed ? "Mute state unavailable" : "Not muted";
      const muteBtn = $("#alert-mute-btn");
      if (muteBtn) muteBtn.disabled = true;
      const clearBtn = $("#alert-unmute-btn");
      if (clearBtn) { clearBtn.hidden = true; clearBtn.disabled = true; }
      const tbody = $("#alert-channels-table tbody");
      if (tbody) tbody.replaceChildren();
      renderAlertHistory();
      return;
    }
    if (disabledNote) disabledNote.hidden = data.enabled;
    const mute = data.mute || { muted: false, muted_until_ms: null };
    const muteText = $("#alerts-mute-text");
    if (muteText) {
      muteText.textContent = mute.muted
        ? `Muted until ${new Date(mute.muted_until_ms).toLocaleString()}`
        : "Not muted";
    }
    const muteBtn = $("#alert-mute-btn");
    if (muteBtn) muteBtn.disabled = state.alertsBusy || !data.enabled;
    const clearBtn = $("#alert-unmute-btn");
    if (clearBtn) {
      clearBtn.hidden = !mute.muted;
      clearBtn.disabled = state.alertsBusy;
    }
    meta.textContent = data.enabled
      ? `delivery on · ${data.min_severity}+ · cooldown ${data.cooldown_minutes} min`
      : "delivery off";
    renderAlertChannels(data);
    renderAlertHistory();
  }

  async function fetchAlertJSON(path) {
    try {
      const res = await fetch(API + path, { cache: "no-store", credentials: "same-origin" });
      const body = await res.json().catch(() => null);
      if (res.status === 401) window.location.assign("/login?next=/dashboard");
      return { status: res.status, ok: res.ok, body };
    } catch (_) {
      return { status: 0, ok: false, body: null };
    }
  }

  async function loadAlerts() {
    const mode = state.auth ? state.auth.mode : "open";
    if (mode === "demo" || mode === "locked") {
      renderAlerts();
      return;
    }
    const seq = ++state.alertsSeq;
    const [settings, history] = await Promise.all([
      fetchAlertJSON("/alerts"),
      fetchAlertJSON("/alerts/deliveries?limit=50"),
    ]);
    if (seq !== state.alertsSeq) return;
    if (settings && settings.ok && settings.body) {
      state.alertData = settings.body;
      state.alertLoadFailed = false;
      state.alertsLoadedAt = Date.now();
    } else {
      state.alertData = null;
      state.alertLoadFailed = true;
    }
    if (history && history.ok && history.body) {
      state.alertDeliveries = history.body.deliveries || [];
      state.alertHistoryFailed = false;
    } else {
      state.alertDeliveries = null;
      state.alertHistoryFailed = true;
    }
    renderAlerts();
  }

  async function sendAlertTest(channel) {
    if (state.alertsBusy) return;
    state.alertsBusy = true;
    setAlertAction(`Sending a test message to ${channel}…`);
    renderAlerts();
    const r = await alertRequest("POST", "/alerts/test", { channel });
    await loadAlerts();
    state.alertsBusy = false;
    if (r.ok) setAlertAction(`Test message sent to ${channel}.`);
    else setAlertAction(`Test failed: ${alertErrorText(r, "could not send test message")}.`, true);
    renderAlerts();
  }

  async function muteAlertsForHour() {
    if (state.alertsBusy) return;
    state.alertsBusy = true;
    renderAlerts();
    const r = await alertRequest("POST", "/alerts/mute", { minutes: 60 });
    await loadAlerts();
    state.alertsBusy = false;
    if (r.ok) setAlertAction("Delivery is muted for 1 hour.");
    else setAlertAction(`Mute failed: ${alertErrorText(r, "could not set the mute")}.`, true);
    renderAlerts();
  }

  async function clearAlertMute() {
    if (state.alertsBusy) return;
    state.alertsBusy = true;
    renderAlerts();
    const r = await alertRequest("DELETE", "/alerts/mute");
    await loadAlerts();
    state.alertsBusy = false;
    if (r.ok) setAlertAction("Mute cleared.");
    else setAlertAction(`Clear mute failed: ${alertErrorText(r, "could not clear the mute")}.`, true);
    renderAlerts();
  }

  // ---------------------------------------------------------------- threshold editor management
  function setThresholdAction(text, isError = false) {
    const el = $("#thresholds-action");
    if (!el) return;
    if (!text) {
      el.hidden = true;
      el.textContent = "";
      el.classList.remove("error");
      return;
    }
    el.textContent = text;
    el.classList.toggle("error", Boolean(isError));
    el.hidden = false;
  }

  function thresholdRequest(method, path, body) {
    return alertRequest(method, path, body);
  }

  function setThresholdFieldErrors(fields) {
    const errors = fields || {};
    for (const input of document.querySelectorAll("input[data-threshold]")) {
      const key = input.dataset.threshold;
      const error = errors[key] || "";
      const el = document.querySelector(`[data-error-for="${key}"]`);
      if (el) el.textContent = error;
      if (error) input.setAttribute("aria-invalid", "true");
      else input.removeAttribute("aria-invalid");
    }
  }

  function formatThresholdInput(key, value) {
    if (value == null) return "";
    if (THRESHOLD_RATE_KEYS.has(key)) {
      const mib = Number(value) / MIB;
      return String(Number(mib.toPrecision(10)));
    }
    return String(value);
  }

  function fillThresholdForm(data) {
    if (!data || !data.effective) return;
    for (const input of document.querySelectorAll("input[data-threshold]")) {
      const key = input.dataset.threshold;
      input.value = formatThresholdInput(key, data.effective[key]);
      const source = document.querySelector(`[data-source-for="${key}"]`);
      if (source) {
        const label = THRESHOLD_SOURCE_LABEL[(data.sources || {})[key]] || "unknown";
        source.textContent = `source: ${label}`;
      }
    }
  }

  function collectThresholdValues() {
    const values = {};
    for (const input of document.querySelectorAll("input[data-threshold]")) {
      const key = input.dataset.threshold;
      const raw = input.value.trim();
      if (raw === "") { values[key] = null; continue; }
      const n = Number(raw);
      if (!Number.isFinite(n)) { values[key] = null; continue; }
      values[key] = THRESHOLD_RATE_KEYS.has(key) ? n * MIB : n;
    }
    return values;
  }

  function thresholdErrorFields(r) {
    return (r && r.body && r.body.error && r.body.error.details
      && r.body.error.details.fields) || {};
  }

  function renderThresholdPreview() {
    const wrap = $("#threshold-preview-wrap");
    const meta = $("#threshold-preview-meta");
    const empty = $("#threshold-preview-empty");
    const table = $("#threshold-preview-table");
    if (!wrap || !meta || !empty || !table) return;
    const p = state.thresholdPreview;
    if (!p) { wrap.hidden = true; return; }
    wrap.hidden = false;
    const tbody = $("#threshold-preview-table tbody");
    meta.textContent = `last ${p.window} · ${p.sample_count} sample${p.sample_count === 1 ? "" : "s"}`;
    if (!p.sample_count) {
      table.hidden = true;
      empty.textContent = "No samples in this window. Nothing was changed.";
      empty.hidden = false;
      if (tbody) tbody.replaceChildren();
      return;
    }
    empty.hidden = true;
    table.hidden = false;
    const current = (p.current && p.current.episodes) || {};
    const proposed = (p.proposed && p.proposed.episodes) || {};
    const rows = THRESHOLD_PREVIEW_METRICS.map((metric) => {
      const tr = document.createElement("tr");
      const cells = [
        METRIC_LABEL[metric],
        String(current[metric] ?? 0),
        String(proposed[metric] ?? 0),
      ];
      cells.forEach((text, index) => {
        const td = document.createElement("td");
        td.textContent = text;
        if (index > 0) td.className = "num";
        tr.appendChild(td);
      });
      return tr;
    });
    if (tbody) tbody.replaceChildren(...rows);
  }

  function renderThresholds() {
    const meta = $("#thresholds-meta");
    const demoNote = $("#thresholds-demo-note");
    const content = $("#thresholds-content");
    const form = $("#thresholds-form");
    if (!meta || !demoNote || !content || !form) return;
    const mode = state.auth ? state.auth.mode : "open";
    const restricted = mode === "demo" || mode === "locked";
    demoNote.hidden = !restricted;
    content.hidden = restricted;
    if (restricted) {
      meta.textContent = "owner only";
      return;
    }
    const data = state.thresholdData;
    const loadError = $("#thresholds-load-error");
    if (loadError) loadError.hidden = !state.thresholdsLoadFailed;
    const ready = Boolean(data) && !state.thresholdsLoadFailed;
    meta.textContent = data
      ? (data.override ? "saved override active" : "configured values")
      : (state.thresholdsLoadFailed ? "unavailable" : "loading…");
    for (const input of form.querySelectorAll("input[data-threshold]")) {
      input.disabled = state.thresholdsBusy || !ready;
    }
    for (const button of form.querySelectorAll("button")) {
      button.disabled = state.thresholdsBusy || !ready;
    }
    const select = $("#threshold-preview-window");
    if (select) select.disabled = state.thresholdsBusy || !ready;
    renderThresholdPreview();
  }

  async function loadThresholds() {
    const mode = state.auth ? state.auth.mode : "open";
    if (mode === "demo" || mode === "locked") {
      renderThresholds();
      return;
    }
    const seq = ++state.thresholdsSeq;
    const r = await fetchAlertJSON("/thresholds");
    if (seq !== state.thresholdsSeq) return;
    if (r && r.ok && r.body) {
      state.thresholdData = r.body;
      state.thresholdsLoadFailed = false;
      state.thresholdFieldErrors = {};
      setThresholdFieldErrors({});
      fillThresholdForm(r.body);
    } else {
      state.thresholdData = null;
      state.thresholdsLoadFailed = true;
    }
    renderThresholds();
  }

  async function saveThresholds(event) {
    if (event) event.preventDefault();
    if (state.thresholdsBusy) return;
    setThresholdAction("");
    setThresholdFieldErrors({});
    state.thresholdsBusy = true;
    renderThresholds();
    const values = collectThresholdValues();
    const r = await thresholdRequest("PUT", "/thresholds", { values });
    state.thresholdsBusy = false;
    if (r && r.ok && r.body) {
      state.thresholdData = r.body;
      state.thresholdsLoadFailed = false;
      state.thresholdFieldErrors = {};
      state.thresholdPreview = null;
      setThresholdFieldErrors({});
      fillThresholdForm(r.body);
      const closed = r.body.closed_events || 0;
      setThresholdAction(closed
        ? `Saved. ${closed} open static episode${closed === 1 ? "" : "s"} closed with reason manual.`
        : "Saved. Effective thresholds updated.");
      renderThresholds();
      tick();
      return;
    }
    const fields = thresholdErrorFields(r);
    state.thresholdFieldErrors = fields;
    state.thresholdPreview = null;
    setThresholdFieldErrors(fields);
    const message = r && r.body && r.body.error && r.body.error.message;
    if (Object.keys(fields).length) setThresholdAction("Check the highlighted values.", true);
    else setThresholdAction(`Save failed: ${message || "could not save thresholds"}.`, true);
    renderThresholds();
  }

  async function previewThresholds() {
    if (state.thresholdsBusy) return;
    setThresholdAction("");
    setThresholdFieldErrors({});
    state.thresholdsBusy = true;
    renderThresholds();
    const values = collectThresholdValues();
    const windowValue = ($("#threshold-preview-window") || {}).value || "24h";
    const r = await thresholdRequest("POST", "/thresholds/preview", {
      values, window: windowValue,
    });
    state.thresholdsBusy = false;
    if (r && r.ok && r.body) {
      state.thresholdFieldErrors = {};
      state.thresholdPreview = r.body;
      setThresholdFieldErrors({});
      setThresholdAction(r.body.sample_count
        ? `Previewed the last ${r.body.window} (${r.body.sample_count} samples). Nothing was changed.`
        : `No samples in the last ${r.body.window}. Nothing was changed.`);
      renderThresholds();
      return;
    }
    const fields = thresholdErrorFields(r);
    state.thresholdFieldErrors = fields;
    state.thresholdPreview = null;
    setThresholdFieldErrors(fields);
    const message = r && r.body && r.body.error && r.body.error.message;
    if (Object.keys(fields).length) setThresholdAction("Check the highlighted values.", true);
    else setThresholdAction(`Preview failed: ${message || "could not replay history"}.`, true);
    renderThresholds();
  }

  async function resetThresholds() {
    if (state.thresholdsBusy) return;
    setThresholdAction("");
    setThresholdFieldErrors({});
    state.thresholdsBusy = true;
    renderThresholds();
    const r = await thresholdRequest("DELETE", "/thresholds");
    state.thresholdsBusy = false;
    if (r && r.ok && r.body) {
      state.thresholdData = r.body;
      state.thresholdsLoadFailed = false;
      state.thresholdFieldErrors = {};
      state.thresholdPreview = null;
      setThresholdFieldErrors({});
      fillThresholdForm(r.body);
      const closed = r.body.closed_events || 0;
      setThresholdAction(closed
        ? `Reset to configured values. ${closed} open static episode${closed === 1 ? "" : "s"} closed with reason manual.`
        : "Reset to configured values.");
      renderThresholds();
      tick();
      return;
    }
    const fields = thresholdErrorFields(r);
    state.thresholdFieldErrors = fields;
    setThresholdFieldErrors(fields);
    const message = r && r.body && r.body.error && r.body.error.message;
    setThresholdAction(`Reset failed: ${message || "could not reset thresholds"}.`, true);
    renderThresholds();
  }

  // ---------------------------------------------------------------- theme
  const THEME_LABEL = { auto: "◐ Auto", light: "☀ Light", dark: "☾ Dark" };

  function applyTheme() {
    document.documentElement.dataset.theme = state.theme;
    $("#theme-btn").textContent = THEME_LABEL[state.theme];
    $("#theme-btn").title = `Theme: ${state.theme === "auto" ? "follows the system" : state.theme} (click to change)`;
    for (const chart of Object.values(charts)) {
      const { x, y } = chart.options.scales;
      x.grid.color = y.grid.color = gridColor();
      x.ticks.color = y.ticks.color = inkColor();
      chart.options.plugins.legend.labels.color = inkColor();
      chart.update("none");
    }
    drawHeatmap();
  }

  // ---------------------------------------------------------------- banner and events
  function ruleLabel(e) {
    if (e.rule === "zscore") return "z-score";
    return "static threshold";
  }

  function renderBanner() {
    const open = state.events.filter((e) => e.is_open && !state.dismissed.has(e.id));
    const banner = $("#banner");
    if (!open.length) { banner.hidden = true; return; }
    open.sort((a, b) => (a.severity === b.severity ? b.started_at_ms - a.started_at_ms
      : a.severity === "critical" ? -1 : 1));
    const e = open[0];
    const more = open.length > 1 ? ` · and ${open.length - 1} more` : "";
    $("#banner-text").textContent =
      `ACTIVE: ${METRIC_LABEL[e.metric]} ${e.severity} · peak ${fmtMetricValue(e.metric, e.peak_value)}` +
      ` · started ${fmtClock(e.started_at_ms)} · ${ruleLabel(e)} ${fmtMetricValue(e.metric, e.threshold_value)}${more}`;
    banner.className = `banner ${e.severity === "critical" ? "critical" : ""}`;
    banner.dataset.eventId = e.id;
    banner.hidden = false;
  }

  function renderEvents(payload) {
    const tbody = $("#events-table tbody");
    const list = state.events;
    $("#events-count").textContent = payload
      ? `${payload.count} event${payload.count === 1 ? "" : "s"} (${payload.open_count} open)` : "";
    if (!list.length) {
      $("#events-table").hidden = true;
      const t = state.health && state.health.thresholds;
      $("#events-empty").textContent = "No anomalies in this window." + (t
        ? ` Thresholds: CPU ${t.cpu_percent} %, RAM ${t.memory_percent} %, disk ${fmtRate(t.disk_read_bps)}, network ${fmtRate(t.net_recv_bps)}.`
        : "");
      $("#events-empty").hidden = false;
      return;
    }
    $("#events-empty").hidden = true;
    $("#events-table").hidden = false;
    const rows = list.map((e) => {
      const tr = document.createElement("tr");
      tr.tabIndex = 0;
      tr.dataset.id = e.id;
      if (state.selectedEvent === e.id) tr.classList.add("selected");
      const cells = [
        fmtClock(e.started_at_ms),
        METRIC_LABEL[e.metric],
        null,
        e.rule === "zscore" ? "zscore" : "static",
        e.is_open ? "ongoing" : fmtDuration(e.duration_ms),
        fmtMetricValue(e.metric, e.peak_value),
        `(${fmtMetricValue(e.metric, e.threshold_value)})`,
      ];
      cells.forEach((text, i) => {
        const td = document.createElement("td");
        if (i === 2) {
          const badge = document.createElement("span");
          badge.className = `badge ${e.severity}`;
          badge.textContent = e.severity;
          td.appendChild(badge);
          if (e.is_open) {
            const open = document.createElement("span");
            open.className = "badge open";
            open.textContent = "open";
            td.append(" ", open);
          }
        } else {
          td.textContent = text;
        }
        if (i === 3) td.title = e.rule === "zscore"
          ? "Rolling z-score: value is k standard deviations above its recent baseline"
          : "Static threshold: value at or above the configured limit";
        tr.appendChild(td);
      });
      return tr;
    });
    tbody.replaceChildren(...rows);
  }

  async function showEventDetail(id) {
    state.selectedEvent = id;
    const box = $("#event-detail");
    box.hidden = false;
    box.textContent = "loading…";
    const r = await getJSON(`event-${id}`, `/events/${id}`);
    if (!r.ok || !r.body) { box.textContent = "could not load this event"; return; }
    const e = r.body;
    const d = e.detail || {};
    const rows = [
      ["Rule", ruleLabel(e)],
      ["Metric", METRIC_LABEL[e.metric]],
      ["Severity", e.severity],
      ["Started", new Date(e.started_at_ms).toLocaleString()],
      ["Ended", e.ended_at_ms ? new Date(e.ended_at_ms).toLocaleString() : "still open"],
      ["Duration", fmtDuration(e.duration_ms)],
      ["Peak", fmtMetricValue(e.metric, e.peak_value)],
      ["Threshold", fmtMetricValue(e.metric, e.threshold_value)],
      ["Samples", String(e.sample_count)],
      ["End reason", e.end_reason || "—"],
    ];
    const t = d.trigger || {};
    if (e.rule === "zscore") {
      rows.push(["Baseline mean", fmtMetricValue(e.metric, t.mean)]);
      rows.push(["Baseline σ", fmtMetricValue(e.metric, t.stddev)]);
      rows.push(["z at trigger", t.z == null ? "—" : String(t.z)]);
      rows.push(["Window samples", String(t.samples_in_window ?? "—")]);
    }
    if (d.params) rows.push(["Parameters", JSON.stringify(d.params)]);
    const dl = document.createElement("dl");
    for (const [k, v] of rows) {
      const dt = document.createElement("dt"); dt.textContent = k;
      const dd = document.createElement("dd"); dd.textContent = v;
      dl.append(dt, dd);
    }
    const title = document.createElement("strong");
    title.textContent = `Event #${e.id}`;
    const parts = [title, dl];
    const attr = d.attribution;
    if (attr && attr.processes && attr.processes.length) {
      const head = document.createElement("p");
      head.textContent = `Heaviest processes when it started (${attr.basis === "rss_bytes" ? "by memory" : "by CPU"}):`;
      const ol = document.createElement("ol");
      for (const p of attr.processes) {
        const li = document.createElement("li");
        li.textContent = `${p.name} (pid ${p.pid}) · CPU ${p.cpu_percent == null ? "—" : `${p.cpu_percent} %`} · ${fmtBytes(p.rss_bytes)}`;
        ol.appendChild(li);
      }
      parts.push(head, ol);
    } else if (e.metric === "cpu" || e.metric === "memory") {
      const note = document.createElement("p");
      note.className = "muted";
      note.textContent = "No process attribution recorded (process monitoring was off).";
      parts.push(note);
    }
    box.replaceChildren(...parts);
    renderEvents(null);
  }

  function renderSummary(sum) {
    const tbody = $("#summary-table tbody");
    if (!sum || !sum.metrics) { tbody.replaceChildren(); return; }
    const rows = Object.entries(sum.metrics).map(([m, s]) => {
      const tr = document.createElement("tr");
      const f = (v) => (s.samples ? fmtMetricValue(m, v) : "—");
      [METRIC_LABEL[m], f(s.min), f(s.avg), f(s.p95), f(s.max), String(s.samples)].forEach((t) => {
        const td = document.createElement("td"); td.textContent = t; tr.appendChild(td);
      });
      return tr;
    });
    tbody.replaceChildren(...rows);
  }

  // ---------------------------------------------------------------- top processes (OE-01)
  function procRow(cells) {
    const tr = document.createElement("tr");
    cells.forEach(([text, cls], i) => {
      const td = document.createElement("td");
      td.textContent = text;
      if (cls) td.className = cls;
      if (i === 0) td.title = text;
      tr.appendChild(td);
    });
    return tr;
  }

  function renderProcesses(r) {
    const enabled = state.system && state.system.processes_enabled;
    $("#proc-disabled").hidden = Boolean(enabled);
    $("#proc-tables").hidden = !enabled;
    if (!enabled) { $("#proc-meta").textContent = ""; return; }
    if (!r || !r.ok) {
      $("#proc-meta").textContent = r && r.status === 503 ? "first scan running…" : "unavailable";
      return;
    }
    const p = r.body;
    const cpuText = (v) => (v == null ? "—" : `${v.toFixed(1)} %`);
    $("#proc-cpu tbody").replaceChildren(...p.top_cpu.map((x) => procRow([
      [x.name], [String(x.pid), "muted"], [p.warming_up ? "measuring…" : cpuText(x.cpu_percent), "num"],
      [fmtBytes(x.rss_bytes), "num"]])));
    $("#proc-mem tbody").replaceChildren(...p.top_memory.map((x) => procRow([
      [x.name], [String(x.pid), "muted"], [`${fmtBytes(x.rss_bytes)} (${x.mem_percent} %)`, "num"],
      [cpuText(x.cpu_percent), "num"]])));
    $("#proc-meta").textContent =
      `${p.process_count} processes · scanned every ${p.refresh_ms / 1000} s in ${p.scan_ms} ms · CPU as share of the whole machine`;
  }

  // ---------------------------------------------------------------- volumes and adapters (v2 Phase 5)
  const BREAKDOWN_STATE_TEXT = {
    warming_up: "first reading in progress…",
    not_collecting: "Live breakdowns need the collector on this machine. Start with python -m resmon run.",
    unsupported: "unavailable: not supported on this platform",
    access_denied: "unavailable: access denied",
    error: "unavailable: the last reading failed",
  };

  function breakdownCell(text, cls) {
    const td = document.createElement("td");
    td.textContent = text;
    if (cls) td.className = cls;
    return td;
  }

  // Shows the note instead of the table when there is nothing honest to list. Returns true if
  // the table should be filled.
  function breakdownState(r, key, listKey, emptyText) {
    const note = $(`#${key}-note`);
    const table = $(`#${key}-table`);
    const meta = $(`#${key}-meta`);
    const body = r && r.ok ? r.body : null;
    let message = null;
    if (!body) message = "unavailable: the server did not answer";
    else if (body.state !== "ok" && !(body.state === "warming_up" && body[listKey].length)) {
      message = BREAKDOWN_STATE_TEXT[body.state] || `unavailable: ${body.reason || body.state}`;
    } else if (!body[listKey].length) message = emptyText;
    note.textContent = message || "";
    note.hidden = !message;
    table.hidden = Boolean(message);
    if (!body || !body.sampled_at_ms) meta.textContent = "";
    return message ? null : body;
  }

  function renderVolumes(r) {
    const body = breakdownState(r, "volumes", "volumes", "No accessible local volumes found.");
    if (!body) return;
    $("#volumes-table tbody").replaceChildren(...body.volumes.map((v) => {
      const tr = document.createElement("tr");
      const name = breakdownCell(v.device);
      name.title = v.fstype ? `${v.device} (${v.fstype})` : v.device;
      tr.append(name, breakdownCell(fmtBytes(v.used_bytes), "num"), breakdownCell(fmtBytes(v.total_bytes), "num"));
      const use = document.createElement("td");
      if (v.used_percent == null) {
        use.textContent = "unavailable";
        use.className = "unavailable";
      } else {
        const wrap = document.createElement("div");
        wrap.className = "usage";
        const bar = document.createElement("span");
        bar.className = v.used_percent >= 90 ? "usage-bar high" : "usage-bar";
        bar.setAttribute("aria-hidden", "true");
        const fill = document.createElement("span");
        fill.style.width = `${Math.min(100, Math.max(0, v.used_percent))}%`;
        bar.appendChild(fill);
        const text = document.createElement("span");
        text.className = "usage-text";
        text.textContent = fmtPct(v.used_percent);
        wrap.append(bar, text);
        use.appendChild(wrap);
      }
      tr.appendChild(use);
      return tr;
    }));
    const skipped = body.skipped ? ` · ${body.skipped} skipped` : "";
    $("#volumes-meta").textContent =
      `checked ${fmtClock(body.sampled_at_ms)} · every ${Math.round(body.stride_s)} s${skipped}`;
  }

  function renderAdapters(r) {
    const body = breakdownState(r, "adapters", "interfaces", "No network adapters reported.");
    if (!body) return;
    const rate = (v, a) => (v != null ? fmtRate(v) : a === "warming_up" ? "measuring…" : "unavailable");
    $("#adapters-table tbody").replaceChildren(...body.interfaces.map((x) => {
      const tr = document.createElement("tr");
      const name = breakdownCell(x.name);
      name.title = x.name;
      const cls = (v) => (v == null ? "num unavailable" : "num");
      tr.append(name, breakdownCell(rate(x.sent_bps, x.availability), cls(x.sent_bps)),
        breakdownCell(rate(x.recv_bps, x.availability), cls(x.recv_bps)));
      return tr;
    }));
    $("#adapters-meta").textContent =
      `${body.interfaces.length} adapters · every ${body.interval_ms / 1000} s · live only, not stored`;
  }

  // ---------------------------------------------------------------- capacity forecast (v2 Phase 6)
  const FORECAST_REFRESH_MS = 60000;

  function fmtDays(days) {
    if (days < 1) return `${Math.max(1, Math.round(days * 24))} h`;
    if (days < 60) return `${days.toFixed(1)} days`;
    return `${(days / 30.44).toFixed(1)} months`;
  }

  function renderForecast(r) {
    const used = $("#forecast-used");
    const detail = $("#forecast-used-detail");
    const stateEl = $("#forecast-state");
    const list = $("#forecast-list");
    if (!r || !r.ok || !r.body) {
      used.textContent = "\u2013";
      detail.textContent = "";
      stateEl.textContent = "unavailable: the server did not answer";
      list.hidden = true;
      return;
    }
    const f = r.body;
    const c = f.current;
    used.textContent = c ? fmtPct(c.used_percent) : "\u2013";
    detail.textContent = c ? `${fmtBytes(c.used_bytes)} of ${fmtBytes(c.total_bytes)}` : "no disk-space readings";
    const label = { rising: "Rising.", not_rising: "Not rising.", insufficient_data: "Not enough data." }[f.state] || f.state;
    const strong = document.createElement("strong");
    strong.textContent = label;
    stateEl.replaceChildren(strong, document.createTextNode(` ${f.message}`));

    const rows = [];
    const add = (term, text) => {
      const dt = document.createElement("dt");
      dt.textContent = term;
      const dd = document.createElement("dd");
      dd.textContent = text;
      rows.push(dt, dd);
    };
    if (f.trend_bytes_per_day != null && f.state !== "insufficient_data") {
      const t = f.trend_bytes_per_day;
      add("Trend", `${t < 0 ? "\u2212" : "+"}${fmtBytes(Math.abs(t))} per day`);
    }
    // ETAs only for a rising trend with enough data; never from a flat/falling or sparse series.
    if (f.state === "rising") {
      for (const target of f.targets) {
        const text = target.state === "estimated"
          ? `${new Date(target.eta_ms).toLocaleDateString(undefined, { year: "numeric", month: "short", day: "numeric" })} (in ${fmtDays(target.days)})`
          : target.message;
        add(`Reaches ${target.percent} %`, text);
      }
    }
    const span = f.span_hours == null ? "" : f.span_hours < 1 ? ` over ${Math.round(f.span_hours * 60)} min` : ` over ${f.span_hours.toFixed(1)} h`;
    add("Data used", `${f.samples} samples${span}`);
    list.replaceChildren(...rows);
    list.hidden = false;
    $("#forecast-meta").textContent = `last ${f.window === "7d" ? "7 days" : f.window} · monitored volume`;
    $("#forecast-method").textContent = f.method;
  }

  async function loadForecast() {
    state.forecastAt = Date.now();
    const r = await getJSON("forecast", "/forecast?window=7d");
    if (!r.skipped) renderForecast(r);
  }

  // ---------------------------------------------------------------- downloads (OE-02)
  function updateDownloads(from, to) {
    const base = `${API}/export?from=${from}&to=${to}`;
    $("#dl-samples").href = `${base}&format=csv&layout=long`;
    $("#dl-wide").href = `${base}&format=csv&layout=wide`;
    $("#dl-events").href = `${base}&format=csv&dataset=events`;
    $("#dl-json").href = `${base}&format=json`;
    $("#dl-report").href = `${API}/report?from=${from}&to=${to}`;
  }

  // ---------------------------------------------------------------- status and live indicator
  function setIndicator(el, cls, text) {
    el.classList.remove("state-live", "state-stale", "state-down");
    if (cls) el.classList.add(cls);
    $(".text", el) ? ($(".text", el).textContent = text) : null;
  }

  function renderStatus(disconnected) {
    const live = $("#live");
    const status = $("#status");
    const st = $("#status-text");
    if (disconnected) {
      const wait = BACKOFF_MS[Math.min(state.failures - 1, BACKOFF_MS.length - 1)] / 1000;
      setIndicator(live, "state-down", "disconnected");
      status.className = "status state-down";
      st.textContent = `disconnected — retrying in ${wait} s (charts keep the last data)`;
      return;
    }
    const h = state.health;
    if (!h) return;
    const c = h.collector;
    const age = c.last_sample_age_ms;
    const ageText = age == null ? "no samples yet" : age < 1500 ? "just now" : `${Math.round(age / 1000)} s old`;
    let cls = "state-live";
    let liveText = `live · ${ageText}`;
    if (c.state === "stopped") { cls = ""; liveText = "collector not running — showing stored history"; }
    else if (h.status === "stalled") { cls = "state-stale"; liveText = `stalled · no sample for ${Math.round(age / 1000)} s`; }
    else if (h.status === "degraded") { cls = "state-stale"; liveText = `degraded · ${ageText}`; }
    setIndicator(live, cls, liveText);

    const parts = [
      `collector ${c.state}`,
      `${c.interval_ms / 1000} s interval`,
      `${c.samples_written} samples this run`,
      `${h.storage.sample_rows ?? 0} stored`,
      `DB ${fmtBytes(h.storage.size_bytes + (h.storage.wal_bytes || 0))}`,
    ];
    if (c.overhead && c.overhead.cpu_share_pct_of_one_core != null) {
      parts.push(`collector CPU ${c.overhead.cpu_share_pct_of_one_core.toFixed(2)} % of a core`);
    }
    if (h.events) parts.push(`${h.events.total} events (${h.events.open} open)`);
    for (const w of h.warnings || []) parts.push(w);
    status.className = `status ${cls}`;
    st.textContent = parts.join(" · ");
  }

  // ---------------------------------------------------------------- polling
  function effectiveRefresh() {
    const interval = (state.health && state.health.collector.interval_ms)
      || (state.system && state.system.interval_ms) || 1000;
    return Math.max(state.refreshMs, interval, WINDOW_FLOOR_MS[state.window]);
  }

  function schedule(ms) {
    clearTimeout(state.timer);
    if (document.visibilityState === "hidden") return;
    state.timer = setTimeout(tick, ms);
  }

  async function tick() {
    const to = Date.now();
    const from = to - WINDOWS[state.window];
    const results = await Promise.allSettled([
      getJSON("health", "/health"),
      getJSON("latest", "/samples/latest"),
      getJSON("series", `/samples?from=${from}&to=${to}`),
      getJSON("events", `/events?from=${from}&to=${to}&limit=200`),
      getJSON("summary", `/summary?from=${from}&to=${to}`),
      state.system && state.system.processes_enabled ? getJSON("processes", "/processes") : Promise.resolve(null),
      getJSON("cores", `/cores?from=${from}&to=${to}&columns=${heatColumns()}`),
      getJSON("volumes", "/volumes"),
      getJSON("interfaces", "/interfaces"),
    ]);
    const [health, latest, series, events, summary, processes, cores, volumes, interfaces] = results.map((r) => (r.status === "fulfilled" ? r.value : null));
    const anyOk = results.some((r) => r.status === "fulfilled" && r.value && (r.value.ok || r.value.skipped || r.value.status === 404));

    if (!anyOk) {
      state.failures += 1;
      renderStatus(true);
      schedule(BACKOFF_MS[Math.min(state.failures - 1, BACKOFF_MS.length - 1)]);
      return;
    }
    state.failures = 0;

    if (health && health.ok) state.health = health.body;
    if (latest && latest.status === 404) { state.latest = null; state.collecting = true; }
    else if (latest && latest.ok) { state.latest = latest.body; state.collecting = false; }
    if (events && events.ok) state.events = events.body.events;
    if (series && series.ok) {
      state.series = series.body;
      const note = $("#retention-note");
      if (series.body.retention_limited && series.body.oldest_sample_ts_ms) {
        note.textContent = `History starts ${new Date(series.body.oldest_sample_ts_ms).toLocaleString()} (older samples removed by retention).`;
        note.hidden = false;
      } else {
        note.hidden = true;
      }
    }
    if (series && series.status === 503) {
      setPlaceholderAll(series.body && series.body.error ? series.body.error.message : "storage unavailable");
    } else {
      renderCharts();
    }
    renderTiles();
    renderBanner();
    if (events && events.ok) { renderEvents(events.body); notifyNewEvents(); }
    if (cores && cores.ok) { state.heat = cores.body; drawHeatmap(); }
    renderUptime();
    if (summary && summary.ok) renderSummary(summary.body);
    if (!processes || !processes.skipped) renderProcesses(processes);
    if (!volumes || !volumes.skipped) renderVolumes(volumes);
    if (!interfaces || !interfaces.skipped) renderAdapters(interfaces);
    if (!state.forecastAt || Date.now() - state.forecastAt > FORECAST_REFRESH_MS) loadForecast();
    updateDownloads(from, to);
    renderStatus(false);
    if (state.auth && state.auth.mode !== "demo" && state.auth.mode !== "locked"
        && Date.now() - state.alertsLoadedAt > 5000 && !state.alertsBusy) {
      loadAlerts();
    }
    schedule(effectiveRefresh());
  }

  function setPlaceholderAll(text) {
    for (const key of Object.keys(charts)) setPlaceholder(key, text);
  }

  async function loadSystem() {
    const r = await getJSON("system", "/system");
    if (!r.ok) return;
    const s = r.body;
    state.system = s;
    renderUptime();
    const sel = $("#refresh-select");
    const preferred = [1000, 2000, 5000].reduce((best, v) =>
      Math.abs(v - s.ui_refresh_ms) < Math.abs(best - s.ui_refresh_ms) ? v : best, 5000);
    sel.value = String(preferred);
    state.refreshMs = preferred;
  }

  function renderUptime() {
    const s = state.system;
    if (!s) return;
    $("#host-line").textContent =
      `${s.host} · ${s.platform} · ${s.cpu.logical} logical CPUs` +
      `${s.cpu.physical ? ` (${s.cpu.physical} physical)` : ""} · ${fmtBytes(s.mem_total_bytes)} RAM` +
      (s.boot_time_ms ? ` · up ${fmtUptime(Date.now() - s.boot_time_ms)}` : "");
    renderContainer(s.container);
  }

  // v2 Phase 9: CPU and memory are shown against the container limit when one applies.
  function renderContainer(c) {
    const line = $("#container-line");
    if (!c || !c.detected) {
      line.hidden = true;
      return;
    }
    const parts = [];
    if (c.cpu_source === "cgroup" && c.cpu_quota_cores) parts.push(`${c.cpu_quota_cores} CPU`);
    if (c.memory_source === "cgroup" && c.memory_limit_bytes) parts.push(fmtBytes(c.memory_limit_bytes));
    line.textContent = `Container limit: ${parts.join(" · ")} — CPU and memory are shown against this limit` +
      (c.cpu_source !== "cgroup" ? " (CPU: host view)" : "") +
      (c.memory_source !== "cgroup" ? " (memory: host view)" : "");
    line.hidden = false;
  }

  // ---------------------------------------------------------------- wiring
  $("#window-group").addEventListener("click", (ev) => {
    const btn = ev.target.closest("button[data-window]");
    if (!btn) return;
    state.window = btn.dataset.window;
    for (const b of $("#window-group").querySelectorAll("button")) {
      const active = b === btn;
      b.classList.toggle("active", active);
      b.setAttribute("aria-pressed", String(active));
    }
    state.series = null;
    setPlaceholderAll("loading…");
    tick();
  });
  $("#refresh-select").addEventListener("change", (ev) => {
    state.refreshMs = Number(ev.target.value);
    schedule(effectiveRefresh());
  });
  $("#banner-dismiss").addEventListener("click", () => {
    const id = Number($("#banner").dataset.eventId);
    if (id) state.dismissed.add(id);
    renderBanner();
  });
  const eventsBody = $("#events-table tbody");
  eventsBody.addEventListener("click", (ev) => {
    const tr = ev.target.closest("tr[data-id]");
    if (tr) showEventDetail(Number(tr.dataset.id));
  });
  eventsBody.addEventListener("keydown", (ev) => {
    const tr = ev.target.closest("tr[data-id]");
    if (tr && (ev.key === "Enter" || ev.key === " ")) { ev.preventDefault(); showEventDetail(Number(tr.dataset.id)); }
  });
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible") tick(); else clearTimeout(state.timer);
  });

  $("#theme-btn").addEventListener("click", () => {
    state.theme = { auto: "light", light: "dark", dark: "auto" }[state.theme];
    localStorage.setItem("resmon.theme", state.theme);
    applyTheme();
  });
  $("#auth-btn").addEventListener("click", async () => {
    const mode = state.auth && state.auth.mode;
    if (mode !== "owner") {
      window.location.assign("/login?next=/dashboard");
      return;
    }
    try {
      const res = await fetch(`${API}/auth/logout`, {
        method: "POST",
        credentials: "same-origin",
        headers: { "X-Resmon-CSRF": state.csrfToken },
      });
      if (res.ok) {
        window.location.assign(state.auth && state.auth.demo_enabled ? "/dashboard" : "/login");
      } else {
        window.location.reload();
      }
    } catch (_) {
      window.location.reload();
    }
  });
  window.matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => {
    if (state.theme === "auto") applyTheme();
  });
  $("#notify-btn").addEventListener("click", async () => {
    if (state.notify && Notification.permission === "granted") {
      state.notify = false;
    } else {
      const permission = await Notification.requestPermission();
      state.notify = permission === "granted";
    }
    localStorage.setItem("resmon.notify", state.notify ? "1" : "0");
    renderNotifyButton();
  });
  $("#alert-mute-btn").addEventListener("click", muteAlertsForHour);
  $("#alert-unmute-btn").addEventListener("click", clearAlertMute);
  $("#thresholds-form").addEventListener("submit", saveThresholds);
  $("#threshold-preview-btn").addEventListener("click", previewThresholds);
  $("#threshold-reset-btn").addEventListener("click", resetThresholds);
  $("#threshold-preview-window").addEventListener("change", (ev) => {
    $("#threshold-preview-btn").textContent = `Preview last ${ev.target.value}`;
  });
  $("#print-btn").addEventListener("click", () => {
    const s = state.system;
    $("#print-meta").textContent =
      `${s ? `${s.host} · ` : ""}last ${state.window} · generated ${new Date().toLocaleString()}`;
    window.print();
  });
  const resizeAll = () => { for (const c of Object.values(charts)) c.resize(); drawHeatmap(); };
  window.addEventListener("beforeprint", resizeAll);
  window.addEventListener("afterprint", resizeAll);
  window.addEventListener("resize", drawHeatmap);
  $("#heatmap-box").addEventListener("mousemove", heatTip);
  $("#heatmap-box").addEventListener("mouseleave", () => { $("#heatmap-tip").hidden = true; });

  applyTheme();
  renderAuth();
  setPlaceholderAll("loading…");
  loadAuth().finally(() => {
    loadAlerts();
    loadThresholds();
    loadSystem().finally(tick);
  });
})();
