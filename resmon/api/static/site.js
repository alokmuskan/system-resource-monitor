/* resmon overview + documentation site helpers.
 * Plain ES2020, no build step and no external requests. The live card reads only the local API.
 */
(() => {
  "use strict";

  const root = document.documentElement;
  const THEME_LABEL = { auto: "◐ Auto", light: "☀ Light", dark: "☾ Dark" };
  const THEMES = ["auto", "light", "dark"];
  let theme = "auto";
  try {
    const stored = localStorage.getItem("resmon.theme");
    if (THEMES.includes(stored)) theme = stored;
  } catch (_) { /* storage can be blocked; keep auto */ }

  function applyTheme() {
    root.dataset.theme = theme;
    document.querySelectorAll("[data-theme-toggle]").forEach((btn) => {
      btn.textContent = THEME_LABEL[theme];
      btn.setAttribute("aria-label", `Theme: ${theme}. Click to change.`);
      btn.title = `Theme: ${theme === "auto" ? "follows the system" : theme} (click to change)`;
    });
  }
  applyTheme();

  function toggleTheme() {
    theme = { auto: "light", light: "dark", dark: "auto" }[theme];
    try { localStorage.setItem("resmon.theme", theme); } catch (_) { /* ignore */ }
    applyTheme();
  }

  async function copyText(text) {
    if (navigator.clipboard && window.isSecureContext) {
      try { await navigator.clipboard.writeText(text); return true; } catch (_) { /* fallback */ }
    }
    const area = document.createElement("textarea");
    area.value = text;
    area.setAttribute("readonly", "");
    area.style.position = "fixed";
    area.style.top = "-1000px";
    area.style.opacity = "0";
    document.body.appendChild(area);
    area.select();
    let ok = false;
    try { ok = document.execCommand("copy"); } catch (_) { ok = false; }
    area.remove();
    return ok;
  }

  document.addEventListener("click", async (event) => {
    const themeBtn = event.target.closest("[data-theme-toggle]");
    if (themeBtn) { toggleTheme(); return; }

    const copyBtn = event.target.closest(".copy-btn");
    if (!copyBtn) return;
    const pre = copyBtn.closest(".code-wrap") && copyBtn.closest(".code-wrap").querySelector("pre");
    if (!pre) return;
    const ok = await copyText(pre.innerText.replace(/\s+$/, ""));
    const old = copyBtn.dataset.label || copyBtn.textContent;
    copyBtn.dataset.label = old;
    copyBtn.textContent = ok ? "Copied" : "Press Ctrl+C";
    copyBtn.classList.toggle("done", ok);
    setTimeout(() => {
      copyBtn.textContent = old;
      copyBtn.classList.remove("done");
    }, 1600);
  });

  // ------------------------------------------------------------------ docs table of contents
  const tocLinks = Array.from(document.querySelectorAll(".docs-nav a[href^='#']"));
  if (tocLinks.length) {
    const sections = tocLinks
      .map((link) => document.getElementById(link.getAttribute("href").slice(1)))
      .filter(Boolean);
    let scheduled = false;
    function updateToc() {
      scheduled = false;
      if (!sections.length) return;
      const atBottom = window.innerHeight + window.scrollY >= document.documentElement.scrollHeight - 4;
      let active = sections[0];
      if (atBottom) {
        active = sections[sections.length - 1];
      } else {
        const line = window.scrollY + 130;
        for (const section of sections) {
          if (section.offsetTop <= line) active = section;
        }
      }
      tocLinks.forEach((link) => {
        const on = link.getAttribute("href") === `#${active.id}`;
        link.classList.toggle("active", on);
        if (on) link.setAttribute("aria-current", "location"); else link.removeAttribute("aria-current");
      });
    }
    function requestTocUpdate() {
      if (scheduled) return;
      scheduled = true;
      requestAnimationFrame(updateToc);
    }
    window.addEventListener("scroll", requestTocUpdate, { passive: true });
    window.addEventListener("resize", requestTocUpdate);
    updateToc();
  }

  // ------------------------------------------------------------------ live readings on the landing page
  const liveCard = document.getElementById("live-card");
  if (!liveCard) return;

  const byId = (id) => document.getElementById(id);

  function setTile(valueId, value, subId, sub) {
    const valueEl = byId(valueId);
    const subEl = subId ? byId(subId) : null;
    if (valueEl) valueEl.textContent = value;
    if (subEl) subEl.textContent = sub;
  }

  function fmtBytes(value) {
    if (value == null) return "—";
    const units = ["B", "KiB", "MiB", "GiB", "TiB"];
    let n = Number(value);
    let i = 0;
    while (Math.abs(n) >= 1024 && i < units.length - 1) { n /= 1024; i += 1; }
    return i === 0 ? `${Math.round(n)} B` : `${n.toFixed(1)} ${units[i]}`;
  }

  const fmtRate = (value) => (value == null ? "—" : `${fmtBytes(value)}/s`);
  const fmtPct = (value) => (value == null ? "—" : `${Number(value).toFixed(1)} %`);

  function setLiveLabel(text, state) {
    const label = byId("live-label-text");
    const dot = byId("live-dot");
    if (label) label.textContent = text;
    if (dot) dot.className = `live-dot${state ? ` ${state}` : ""}`;
  }

  function clearReadings(sub) {
    setTile("m-cpu", "—", "m-cpu-sub", sub);
    setTile("m-mem", "—", "m-mem-sub", sub);
    setTile("m-disk", "—", "m-disk-sub", sub);
    setTile("m-net", "—", "m-net-sub", sub);
    setTile("live-cost", "—");
    setTile("live-samples", "—");
  }

  const COPY = {
    server: {
      hero: "Readings on this site come from the hosting machine, or from fixed sample data in demo mode. A website cannot read your computer's CPU or memory.",
      sub: "Readings from the machine hosting this demo, or sample data in demo mode. Not your computer.",
      local: "This site shows its host's readings, or fixed sample data when public demo mode is on. To watch your own machine, run resmon on it with Python 3.11+. Everything stays on your computer: the database, the collector and the browser UI.",
    },
    demo: {
      hero: "This public demo uses fixed sample data. It does not show a real machine and cannot read your computer's CPU or memory.",
      sub: "Fixed sample data for the public demo. Not a real machine and not your computer.",
      local: "This demo uses fixed sample data. To watch your own machine, run resmon on it with Python 3.11+. Everything stays on your computer: the database, the collector and the browser UI.",
    },
    locked: {
      hero: "This dashboard is private. Sign in as owner to view readings. A website cannot read your computer's CPU or memory.",
      sub: "Owner sign in required. This card fills after sign in.",
      local: "This site is private. To watch your own machine, run resmon locally with Python 3.11+. Everything stays on your computer: the database, the collector and the browser UI.",
    },
  };
  let appliedCopy = "";

  function applyCopy(mode) {
    if (mode === appliedCopy) return;
    appliedCopy = mode;
    const copy = COPY[mode] || COPY.server;
    const hero = byId("hero-demo-note");
    if (hero) hero.textContent = copy.hero;
    const sub = byId("live-sub");
    if (sub) sub.textContent = copy.sub;
    const local = byId("local-demo-note");
    if (local) local.textContent = copy.local;
    const card = byId("live-card");
    if (card) {
      card.setAttribute("aria-label", mode === "demo" ? "Sample demo readings"
        : mode === "locked" ? "Private dashboard readings" : "Readings from the server that hosts this site");
    }
  }

  async function refreshLive() {
    if (document.hidden) return;
    let session = null;
    let health = null;
    let latest = null;
    let system = null;
    try {
      const [aRes, hRes, lRes, sRes] = await Promise.all([
        fetch("/api/v1/auth/session", { cache: "no-store", credentials: "same-origin" }),
        fetch("/api/v1/health", { cache: "no-store", credentials: "same-origin" }),
        fetch("/api/v1/samples/latest", { cache: "no-store", credentials: "same-origin" }),
        fetch("/api/v1/system", { cache: "no-store", credentials: "same-origin" }),
      ]);
      if (aRes.ok) session = await aRes.json().catch(() => null);
      if (hRes.ok) health = await hRes.json().catch(() => null);
      if (lRes.ok) latest = await lRes.json().catch(() => null);
      if (sRes.ok) system = await sRes.json().catch(() => null);
    } catch (_) {
      setLiveLabel("Demo API unavailable", "down");
      byId("live-host").textContent = "Run resmon locally to see your own machine";
      clearReadings("no connection to /api/v1");
      return;
    }

    const mode = session && session.mode ? session.mode : "open";
    applyCopy(mode === "owner" ? "server" : mode);
    if (mode === "locked") {
      setLiveLabel("Owner sign in required", "idle");
      byId("live-host").textContent = "Private dashboard";
      clearReadings("sign in to view readings");
      return;
    }

    if (!health && !latest) {
      setLiveLabel("Demo API unavailable", "down");
      byId("live-host").textContent = "Run resmon locally to see your own machine";
      clearReadings("no connection to /api/v1");
      return;
    }

    const isDemo = mode === "demo";
    if (system) {
      if (isDemo) {
        byId("live-host").textContent = "Sample data · demo-node";
      } else {
        const cpuText = system.cpu && system.cpu.logical ? `${system.cpu.logical} logical CPUs` : "";
        byId("live-host").textContent = [system.host, system.platform, cpuText].filter(Boolean).join(" · ");
      }
    }

    const collector = health && health.collector ? health.collector : null;
    const running = Boolean(collector && collector.state === "running");

    if (!latest) {
      setLiveLabel(isDemo ? "Sample demo data" : "No samples recorded yet", "idle");
      clearReadings(collector && collector.state === "stopped"
        ? "collector stopped — start 'resmon run'"
        : "waiting for the first sample…");
      if (health && health.storage) {
        setTile("live-samples", String(health.storage.sample_rows ?? 0));
      }
      if (collector && collector.overhead && collector.overhead.cpu_share_pct_of_one_core != null) {
        setTile("live-cost", `${collector.overhead.cpu_share_pct_of_one_core.toFixed(2)} % of one core`);
      }
      return;
    }

    setLiveLabel(isDemo ? "Sample demo data" : running ? "Live from this server" : "Stored readings from this server",
      isDemo || !running ? "idle" : "");

    const cores = latest.cpu_per_core;
    setTile("m-cpu", fmtPct(latest.cpu_percent), "m-cpu-sub",
      cores && cores.length ? `${cores.length} logical CPUs` : "all logical cores");
    setTile("m-mem", fmtPct(latest.mem_percent), "m-mem-sub",
      `${fmtBytes(latest.mem_used_bytes)} / ${fmtBytes(latest.mem_total_bytes)}`);

    if (latest.disk_read_bps == null && latest.disk_write_bps == null) {
      setTile("m-disk", "Unavailable", "m-disk-sub", "not reported by this OS");
    } else {
      setTile("m-disk", `R ${fmtRate(latest.disk_read_bps)}`, "m-disk-sub", `W ${fmtRate(latest.disk_write_bps)}`);
    }

    if (latest.net_recv_bps == null && latest.net_sent_bps == null) {
      setTile("m-net", "Unavailable", "m-net-sub", "not reported by this OS");
    } else {
      setTile("m-net", `↓ ${fmtRate(latest.net_recv_bps)}`, "m-net-sub", `↑ ${fmtRate(latest.net_sent_bps)}`);
    }

    const overhead = collector && collector.overhead && collector.overhead.cpu_share_pct_of_one_core;
    setTile("live-cost", overhead == null ? "not measured yet" : `${overhead.toFixed(2)} % of one core`);
    setTile("live-samples", health && health.storage ? String(health.storage.sample_rows ?? 0) : "—");
  }

  refreshLive();
  setInterval(refreshLive, 5000);
})();
