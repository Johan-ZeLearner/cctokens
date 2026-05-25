// cctokens — dashboard logic
const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => document.querySelectorAll(sel);

const STACK = [
  { key: "input",            label: "Input",            color: "#6ea8fe" },
  { key: "output",           label: "Output",           color: "#4ade80" },
  { key: "cache_create_5m",  label: "Cache write (5m)", color: "#facc15" },
  { key: "cache_create_1h",  label: "Cache write (1h)", color: "#fb923c" },
  { key: "cache_read",       label: "Cache read",       color: "#a78bfa" },
];

const state = {
  tab: "window",
  filters: { project: "", model: "", session: "" },
  rangeHours: 24,
  charts: {},
  livePoints: new Map(), // minute(unix s) -> totals
  liveEventsBuf: [],
  liveES: null,
};

function fmt(n) {
  if (n == null) return "—";
  if (Math.abs(n) >= 1e9) return (n / 1e9).toFixed(2) + "B";
  if (Math.abs(n) >= 1e6) return (n / 1e6).toFixed(2) + "M";
  if (Math.abs(n) >= 1e3) return (n / 1e3).toFixed(2) + "k";
  return n.toLocaleString();
}

function totalsOf(buckets) {
  const t = { input: 0, output: 0, cache_create_5m: 0, cache_create_1h: 0, cache_read: 0, events: 0 };
  for (const b of buckets) {
    t.input += b.input; t.output += b.output;
    t.cache_create_5m += b.cache_create_5m;
    t.cache_create_1h += b.cache_create_1h;
    t.cache_read += b.cache_read;
    t.events += b.events;
  }
  t.all = t.input + t.output + t.cache_create_5m + t.cache_create_1h + t.cache_read;
  return t;
}

function renderKpis(target, totals, extra = {}) {
  const items = [
    { label: "Total tokens", value: fmt(totals.all) },
    { label: "Input",            value: fmt(totals.input), sub: pctOf(totals.input, totals.all) },
    { label: "Output",           value: fmt(totals.output), sub: pctOf(totals.output, totals.all) },
    { label: "Cache write (5m+1h)", value: fmt(totals.cache_create_5m + totals.cache_create_1h), sub: pctOf(totals.cache_create_5m + totals.cache_create_1h, totals.all) },
    { label: "Cache read",       value: fmt(totals.cache_read), sub: pctOf(totals.cache_read, totals.all) },
    { label: "API calls",        value: fmt(totals.events) },
    ...Object.entries(extra).map(([label, value]) => ({ label, value })),
  ];
  target.innerHTML = items
    .map(i => `<div class="kpi"><div class="label">${i.label}</div><div class="value">${i.value}</div>${i.sub ? `<div class="sub">${i.sub}</div>` : ""}</div>`)
    .join("");
}

function pctOf(n, d) {
  if (!d) return "";
  return (n / d * 100).toFixed(1) + "%";
}

function makeStackedDatasets(buckets, unit) {
  const labels = buckets.map(b => new Date(b.minute * 1000));
  const datasets = STACK.map(s => ({
    label: s.label,
    data: buckets.map(b => b[s.key]),
    backgroundColor: s.color + "cc",
    borderColor: s.color,
    borderWidth: 0,
    fill: true,
    pointRadius: 0,
    tension: 0.15,
    stack: "tokens",
  }));
  return { labels, datasets };
}

function buildChart(canvasId, buckets, unit = "minute") {
  const ctx = document.getElementById(canvasId).getContext("2d");
  if (state.charts[canvasId]) state.charts[canvasId].destroy();
  const { labels, datasets } = makeStackedDatasets(buckets, unit);
  state.charts[canvasId] = new Chart(ctx, {
    type: "line",
    data: { labels, datasets },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      animation: false,
      interaction: { mode: "index", intersect: false },
      scales: {
        x: {
          type: "time",
          time: { unit: unit, tooltipFormat: unit === "day" ? "DD" : "DD t" },
          ticks: { color: "#8a90a3", maxRotation: 0 },
          grid: { color: "#262b3a" },
        },
        y: {
          stacked: true,
          ticks: { color: "#8a90a3", callback: (v) => fmt(v) },
          grid: { color: "#262b3a" },
        },
      },
      plugins: {
        legend: { labels: { color: "#e6e7eb", boxWidth: 12 } },
        tooltip: {
          callbacks: {
            label: (ctx) => `${ctx.dataset.label}: ${fmt(ctx.parsed.y)}`,
            footer: (items) => {
              let s = 0;
              for (const it of items) s += it.parsed.y;
              return "Total: " + fmt(s);
            },
          },
        },
      },
    },
  });
}

// Re-bucket minute-resolution data into wider buckets so bar widths stay readable.
function rebucket(buckets, secondsPerBucket) {
  if (secondsPerBucket <= 60) return buckets;
  const m = new Map();
  for (const b of buckets) {
    const ts = Math.floor(b.minute / secondsPerBucket) * secondsPerBucket;
    let cur = m.get(ts);
    if (!cur) {
      cur = { minute: ts, input: 0, output: 0, cache_create_5m: 0, cache_create_1h: 0, cache_read: 0, events: 0 };
      m.set(ts, cur);
    }
    cur.input += b.input; cur.output += b.output;
    cur.cache_create_5m += b.cache_create_5m;
    cur.cache_create_1h += b.cache_create_1h;
    cur.cache_read += b.cache_read;
    cur.events += b.events;
  }
  return [...m.values()].sort((a, b) => a.minute - b.minute);
}

// Pick a bucket size that yields ~60–300 bars over the chosen range.
function pickBucket(hours) {
  if (hours <= 4)   return { sec: 60,    unit: "minute" }; // ≤240 bars
  if (hours <= 24)  return { sec: 300,   unit: "hour"   }; // ≤288 bars
  if (hours <= 72)  return { sec: 900,   unit: "hour"   }; // ≤288 bars
  if (hours <= 168) return { sec: 3600,  unit: "hour"   }; // ≤168 bars
  return              { sec: 86400, unit: "day"    };
}

function buildBarChart(canvasId, buckets, opts = {}) {
  const { unit = "minute", min = null, max = null, bucketSec = 60 } = opts;
  const ctx = document.getElementById(canvasId).getContext("2d");
  if (state.charts[canvasId]) state.charts[canvasId].destroy();
  // Place each bar at the centre of its bucket so it sits within [start, start+bucketSec).
  const labels = buckets.map(b => new Date((b.minute + bucketSec / 2) * 1000));
  const datasets = STACK.map(s => ({
    label: s.label,
    data: buckets.map(b => b[s.key]),
    backgroundColor: s.color + "cc",
    borderColor: s.color,
    borderWidth: 0,
    stack: "tokens",
  }));
  const xScale = {
    type: "time",
    offset: false,
    time: { unit, tooltipFormat: unit === "day" ? "DD" : "DD t" },
    ticks: { color: "#8a90a3", maxRotation: 0 },
    grid: { color: "#262b3a" },
    stacked: true,
  };
  if (min != null) xScale.min = min;
  if (max != null) xScale.max = max;
  state.charts[canvasId] = new Chart(ctx, {
    type: "bar",
    data: { labels, datasets },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      animation: false,
      interaction: { mode: "index", intersect: false },
      // Bars represent a fixed time bucket; size them to fill that bucket so empty
      // gaps remain visibly empty.
      datasets: { bar: { barPercentage: 1.0, categoryPercentage: 1.0 } },
      scales: {
        x: xScale,
        y: {
          stacked: true,
          ticks: { color: "#8a90a3", callback: (v) => fmt(v) },
          grid: { color: "#262b3a" },
        },
      },
      plugins: {
        legend: { labels: { color: "#e6e7eb", boxWidth: 12 } },
        tooltip: {
          callbacks: {
            title: (items) => {
              if (!items.length) return "";
              const start = new Date(items[0].parsed.x - bucketSec * 500); // centre − half bucket (ms)
              const end = new Date(items[0].parsed.x + bucketSec * 500);
              return bucketSec >= 86400
                ? start.toLocaleDateString()
                : `${start.toLocaleString()} – ${end.toLocaleTimeString()}`;
            },
            label: (ctx) => `${ctx.dataset.label}: ${fmt(ctx.parsed.y)}`,
            footer: (items) => "Total: " + fmt(items.reduce((a, b) => a + b.parsed.y, 0)),
          },
        },
      },
    },
  });
}

function buildDailyChart(canvasId, dailyBuckets) {
  // dailyBuckets: [{ day: unix s of midnight UTC, ...totals }]
  const ctx = document.getElementById(canvasId).getContext("2d");
  if (state.charts[canvasId]) state.charts[canvasId].destroy();
  const labels = dailyBuckets.map(b => new Date(b.day * 1000));
  const datasets = STACK.map(s => ({
    label: s.label,
    data: dailyBuckets.map(b => b[s.key]),
    backgroundColor: s.color + "cc",
    borderColor: s.color,
    stack: "tokens",
  }));
  state.charts[canvasId] = new Chart(ctx, {
    type: "bar",
    data: { labels, datasets },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      animation: false,
      scales: {
        x: { type: "time", time: { unit: "day", tooltipFormat: "DD" }, ticks: { color: "#8a90a3" }, grid: { color: "#262b3a" }, stacked: true },
        y: { stacked: true, ticks: { color: "#8a90a3", callback: (v) => fmt(v) }, grid: { color: "#262b3a" } },
      },
      plugins: {
        legend: { labels: { color: "#e6e7eb", boxWidth: 12 } },
        tooltip: { callbacks: { footer: (items) => "Total: " + fmt(items.reduce((a, b) => a + b.parsed.y, 0)) } },
      },
    },
  });
}

async function fetchJSON(url) {
  const r = await fetch(url);
  if (!r.ok) throw new Error(`${url} → ${r.status}`);
  return r.json();
}

function qs(params) {
  const u = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) if (v != null && v !== "") u.set(k, v);
  const s = u.toString();
  return s ? "?" + s : "";
}

async function loadFilters() {
  const [projects, models, sessions] = await Promise.all([
    fetchJSON("/api/projects"),
    fetchJSON("/api/models"),
    fetchJSON("/api/sessions?limit=200"),
  ]);
  const pSel = $("#filter-project");
  const mSel = $("#filter-model");
  const sSel = $("#filter-session");
  pSel.innerHTML = `<option value="">all (${projects.length})</option>` +
    projects.map(p => `<option value="${escapeAttr(p.project)}">${escapeHtml(shortPath(p.project))} — ${fmt(p.tokens)}</option>`).join("");
  mSel.innerHTML = `<option value="">all (${models.length})</option>` +
    models.map(m => `<option value="${escapeAttr(m.model)}">${escapeHtml(m.model)} — ${fmt(m.tokens)}</option>`).join("");
  sSel.innerHTML = `<option value="">all</option>` +
    sessions.map(s => `<option value="${escapeAttr(s.session_id)}">${shortSession(s)}</option>`).join("");
}

function shortPath(p) {
  if (!p) return "(unknown)";
  return p.replace(/^\/Users\/[^/]+\//, "~/");
}

function shortSession(s) {
  const dt = new Date(s.last_ts);
  return `${dt.toLocaleString()} — ${shortPath(s.project)} — ${fmt(s.tokens)}`;
}

function escapeHtml(s) { return String(s ?? "").replace(/[&<>]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;" }[c])); }
function escapeAttr(s) { return String(s ?? "").replace(/"/g, "&quot;"); }

async function loadSummary() {
  const s = await fetchJSON("/api/summary");
  const first = s.first_minute ? new Date(s.first_minute * 1000).toLocaleDateString() : "—";
  const last = s.last_minute ? new Date(s.last_minute * 1000).toLocaleString() : "—";
  $("#summary").textContent = `${fmt(s.total_events)} API calls  ·  ${first} → ${last}  ·  ${fmt(Object.values(s.totals || {}).reduce((a, b) => a + b, 0))} tokens lifetime`;
}

async function loadWindow() {
  const hours = Number($("#filter-range").value) || 24;
  state.rangeHours = hours;
  const end = Math.floor(Date.now() / 1000);
  const start = end - hours * 3600;
  const data = await fetchJSON("/api/timeseries" + qs({ ...state.filters, start, end }));
  const totals = totalsOf(data.buckets);
  const peak = data.buckets.reduce((m, b) => Math.max(m, b.input + b.output + b.cache_create_5m + b.cache_create_1h + b.cache_read), 0);
  renderKpis($("#kpis-window"), totals, { "Peak minute": fmt(peak), "Range": `${hours} h` });
  const { sec, unit } = pickBucket(hours);
  const rebucketed = rebucket(data.buckets, sec);
  buildBarChart("chart-window", rebucketed, {
    unit,
    bucketSec: sec,
    min: start * 1000,
    max: end * 1000,
  });
}

async function loadHistorical() {
  const data = await fetchJSON("/api/timeseries" + qs(state.filters));
  const totals = totalsOf(data.buckets);
  const peak = data.buckets.reduce((m, b) => Math.max(m, b.input + b.output + b.cache_create_5m + b.cache_create_1h + b.cache_read), 0);
  const days = bucketByDay(data.buckets);
  const peakDay = days.reduce((m, b) => Math.max(m, b.input + b.output + b.cache_create_5m + b.cache_create_1h + b.cache_read), 0);
  renderKpis($("#kpis-historical"), totals, { "Peak minute": fmt(peak), "Peak day": fmt(peakDay), "Days active": days.length });
  buildChart("chart-historical", data.buckets, "day");
  buildDailyChart("chart-daily", days);
}

function bucketByDay(buckets) {
  const m = new Map();
  for (const b of buckets) {
    const day = Math.floor(b.minute / 86400) * 86400;
    let cur = m.get(day);
    if (!cur) { cur = { day, input: 0, output: 0, cache_create_5m: 0, cache_create_1h: 0, cache_read: 0, events: 0 }; m.set(day, cur); }
    cur.input += b.input; cur.output += b.output;
    cur.cache_create_5m += b.cache_create_5m;
    cur.cache_create_1h += b.cache_create_1h;
    cur.cache_read += b.cache_read;
    cur.events += b.events;
  }
  return [...m.values()].sort((a, b) => a.day - b.day);
}

async function loadLiveInitial() {
  const end = Math.floor(Date.now() / 1000);
  const start = end - 3600;
  const data = await fetchJSON("/api/timeseries" + qs({ ...state.filters, start, end }));
  state.livePoints = new Map(data.buckets.map(b => [b.minute, b]));
  renderLive();
}

function renderLive() {
  const buckets = [...state.livePoints.values()].sort((a, b) => a.minute - b.minute);
  const totals = totalsOf(buckets);
  const lastMin = Math.floor(Date.now() / 60000) * 60;
  const current = state.livePoints.get(lastMin);
  const currentTotal = current ? current.input + current.output + current.cache_create_5m + current.cache_create_1h + current.cache_read : 0;
  renderKpis($("#kpis-live"), totals, { "This minute": fmt(currentTotal), "Window": "60 min" });
  const end = Math.floor(Date.now() / 1000);
  buildBarChart("chart-live", buckets, {
    unit: "minute",
    bucketSec: 60,
    min: (end - 3600) * 1000,
    max: end * 1000,
  });
  renderLiveEvents();
}

function renderLiveEvents() {
  const tb = $("#live-events tbody");
  tb.innerHTML = state.liveEventsBuf
    .slice(-30)
    .reverse()
    .map(e => `<tr>
      <td>${new Date(e.ts).toLocaleTimeString()}</td>
      <td>${escapeHtml(shortPath(e.project))}</td>
      <td>${escapeHtml(e.model || "")}</td>
      <td>${fmt(e.input)}</td>
      <td>${fmt(e.output)}</td>
      <td>${fmt(e.cache_create_5m)}</td>
      <td>${fmt(e.cache_create_1h)}</td>
      <td>${fmt(e.cache_read)}</td>
    </tr>`).join("");
}

function startLive() {
  if (state.liveES) return;
  const es = new EventSource("/api/live");
  state.liveES = es;
  es.addEventListener("hello", () => {
    $("#live-indicator").classList.add("on");
  });
  es.addEventListener("usage", (ev) => {
    const e = JSON.parse(ev.data);
    state.liveEventsBuf.push(e);
    if (state.liveEventsBuf.length > 200) state.liveEventsBuf = state.liveEventsBuf.slice(-200);
    const minute = e.minute;
    let cur = state.livePoints.get(minute);
    if (!cur) { cur = { minute, input: 0, output: 0, cache_create_5m: 0, cache_create_1h: 0, cache_read: 0, events: 0 }; state.livePoints.set(minute, cur); }
    cur.input += e.input; cur.output += e.output;
    cur.cache_create_5m += e.cache_create_5m;
    cur.cache_create_1h += e.cache_create_1h;
    cur.cache_read += e.cache_read;
    cur.events += 1;
    // Drop minutes older than 90 minutes to keep the live chart bounded.
    const cutoff = Math.floor(Date.now() / 60000) * 60 - 90 * 60;
    for (const k of state.livePoints.keys()) if (k < cutoff) state.livePoints.delete(k);
    if (state.tab === "live") renderLive();
  });
  es.onerror = () => {
    $("#live-indicator").classList.remove("on");
  };
}

function setTab(name) {
  state.tab = name;
  $$(".tabs button").forEach(b => b.classList.toggle("active", b.dataset.tab === name));
  $$(".view").forEach(v => v.classList.toggle("active", v.id === "view-" + name));
  $$(".window-only").forEach(el => el.style.display = name === "window" ? "" : "none");
  refresh();
}

async function refresh() {
  state.filters = {
    project: $("#filter-project").value,
    model: $("#filter-model").value,
    session: $("#filter-session").value,
  };
  if (state.tab === "window") await loadWindow();
  else if (state.tab === "historical") await loadHistorical();
  else if (state.tab === "live") await loadLiveInitial();
}

let autoRefreshTimer = null;
function setupAutoRefresh() {
  if (autoRefreshTimer) { clearInterval(autoRefreshTimer); autoRefreshTimer = null; }
  const secs = Number($("#filter-autorefresh").value) || 0;
  if (secs > 0) {
    autoRefreshTimer = setInterval(() => {
      // Live tab updates itself via SSE; other tabs need polling.
      if (state.tab !== "live") refresh();
    }, secs * 1000);
  }
}

async function init() {
  await loadSummary();
  await loadFilters();
  await refresh();
  startLive();

  $$(".tabs button").forEach(b => b.addEventListener("click", () => setTab(b.dataset.tab)));
  $("#filter-project").addEventListener("change", refresh);
  $("#filter-model").addEventListener("change", refresh);
  $("#filter-session").addEventListener("change", refresh);
  $("#filter-range").addEventListener("change", refresh);
  $("#filter-autorefresh").addEventListener("change", setupAutoRefresh);
  $("#refresh").addEventListener("click", () => { loadSummary(); loadFilters(); refresh(); });

  setupAutoRefresh();
}

init().catch(err => {
  console.error(err);
  $("#summary").textContent = "error: " + err.message;
});
