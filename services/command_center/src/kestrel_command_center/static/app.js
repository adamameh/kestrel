// Kestrel Command Center prototype. DEMO DATA ONLY. Display only: no actions.
// All text is set with textContent only; no HTML-string sinks.
"use strict";

const fmtUsd = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD" });

function setText(id, text) {
  document.getElementById(id).textContent = text;
}

// ---- tabs
function showTab(name) {
  for (const btn of document.querySelectorAll(".tab")) {
    const active = btn.dataset.tab === name;
    btn.classList.toggle("active", active);
    btn.setAttribute("aria-selected", String(active));
  }
  for (const panel of document.querySelectorAll(".tab-panel")) {
    panel.hidden = panel.id !== "tab-" + name;
  }
  if (name === "overview") drawEquity();
  if (name === "stocks") loadCandles().catch(showError);
  if (name === "agents") loadAgents().catch(showError);
}

// ---- KPIs: value is null/undefined when not computed -> "n/a"
function setKpi(id, kpi, fmt) {
  const has = kpi && kpi.value !== null && kpi.value !== undefined;
  setText("kpi-" + id, has ? fmt(kpi.value) : "n/a");
  setText("kpi-" + id + "-note", (kpi && kpi.note) || "");
}

// ---- tables
function fillEmptyTable(bodyId, cols, message) {
  const body = document.getElementById(bodyId);
  body.replaceChildren();
  const tr = document.createElement("tr");
  const td = document.createElement("td");
  td.colSpan = cols;
  td.className = "empty";
  td.textContent = message;
  tr.appendChild(td);
  body.appendChild(tr);
}

// ---- equity chart (canvas, no external libraries)
let equityCurve = [];

function drawEquity() {
  const canvas = document.getElementById("equity-chart");
  if (!canvas || canvas.offsetParent === null) return;
  const dpr = window.devicePixelRatio || 1;
  const w = canvas.clientWidth, h = canvas.clientHeight;
  canvas.width = w * dpr;
  canvas.height = h * dpr;
  const ctx = canvas.getContext("2d");
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, w, h);
  const css = getComputedStyle(document.documentElement);
  const muted = css.getPropertyValue("--muted").trim();
  const border = css.getPropertyValue("--border").trim();
  const accent = css.getPropertyValue("--accent").trim();

  if (equityCurve.length < 2) {
    ctx.fillStyle = muted;
    ctx.font = "14px system-ui, sans-serif";
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    ctx.fillText("No history yet", w / 2, h / 2);
    return;
  }
  const pad = { l: 70, r: 12, t: 10, b: 24 };
  const ys = equityCurve.map((p) => p.equity);
  const min = Math.min(...ys), max = Math.max(...ys);
  const x = (i) => pad.l + (i / (equityCurve.length - 1)) * (w - pad.l - pad.r);
  const y = (v) => pad.t + (1 - (v - min) / (max - min || 1)) * (h - pad.t - pad.b);

  ctx.font = "11px system-ui, sans-serif";
  ctx.fillStyle = muted;
  ctx.strokeStyle = border;
  ctx.lineWidth = 1;
  for (let k = 0; k <= 4; k++) {
    const v = min + ((max - min) * k) / 4;
    const yy = Math.round(y(v)) + 0.5;
    ctx.beginPath(); ctx.moveTo(pad.l, yy); ctx.lineTo(w - pad.r, yy); ctx.stroke();
    ctx.textAlign = "right"; ctx.textBaseline = "middle";
    ctx.fillText(fmtUsd.format(Math.round(v)).replace(".00", ""), pad.l - 8, yy);
  }
  ctx.textAlign = "left"; ctx.textBaseline = "top";
  ctx.fillText(equityCurve[0].t, pad.l, h - pad.b + 6);
  ctx.textAlign = "right";
  ctx.fillText(equityCurve[equityCurve.length - 1].t, w - pad.r, h - pad.b + 6);

  ctx.strokeStyle = accent;
  ctx.lineWidth = 1.5;
  ctx.beginPath();
  equityCurve.forEach((p, i) => (i ? ctx.lineTo(x(i), y(p.equity)) : ctx.moveTo(x(i), y(p.equity))));
  ctx.stroke();
}

// ---- candlestick chart (sample candles)
let candleData = [];
const stocksState = { symbol: "QQQ", timeframe: "1D" };

function chartContext(canvas) {
  const dpr = window.devicePixelRatio || 1;
  const w = canvas.clientWidth, h = canvas.clientHeight;
  canvas.width = w * dpr;
  canvas.height = h * dpr;
  const ctx = canvas.getContext("2d");
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, w, h);
  return { ctx, w, h };
}

function cssVar(name) {
  return getComputedStyle(document.documentElement).getPropertyValue(name).trim();
}

function drawCandles() {
  const canvas = document.getElementById("candle-chart");
  if (!canvas || canvas.offsetParent === null) return;
  const { ctx, w, h } = chartContext(canvas);
  const muted = cssVar("--muted"), border = cssVar("--border");
  ctx.font = "11px system-ui, sans-serif";
  if (candleData.length === 0) {
    ctx.fillStyle = muted; ctx.textAlign = "center"; ctx.textBaseline = "middle";
    ctx.fillText("n/a", w / 2, h / 2);
    return;
  }
  const pad = { l: 56, r: 12, t: 10, b: 24 };
  const min = Math.min(...candleData.map((c) => c.l));
  const max = Math.max(...candleData.map((c) => c.h));
  const slot = (w - pad.l - pad.r) / candleData.length;
  const y = (v) => pad.t + (1 - (v - min) / (max - min || 1)) * (h - pad.t - pad.b);

  ctx.strokeStyle = border; ctx.fillStyle = muted; ctx.lineWidth = 1;
  for (let k = 0; k <= 4; k++) {
    const v = min + ((max - min) * k) / 4;
    const yy = Math.round(y(v)) + 0.5;
    ctx.beginPath(); ctx.moveTo(pad.l, yy); ctx.lineTo(w - pad.r, yy); ctx.stroke();
    ctx.textAlign = "right"; ctx.textBaseline = "middle";
    ctx.fillText(v.toFixed(2), pad.l - 8, yy);
  }
  ctx.textBaseline = "top";
  ctx.textAlign = "left"; ctx.fillText(candleData[0].t, pad.l, h - pad.b + 6);
  ctx.textAlign = "right"; ctx.fillText(candleData[candleData.length - 1].t, w - pad.r, h - pad.b + 6);

  const up = cssVar("--up"), down = cssVar("--down");
  const bodyW = Math.max(1, slot * 0.6);
  candleData.forEach((c, i) => {
    const cx = pad.l + slot * (i + 0.5);
    const color = c.c >= c.o ? up : down;
    ctx.strokeStyle = color; ctx.fillStyle = color;
    ctx.beginPath(); ctx.moveTo(Math.round(cx) + 0.5, y(c.h)); ctx.lineTo(Math.round(cx) + 0.5, y(c.l)); ctx.stroke();
    const top = y(Math.max(c.o, c.c)), bot = y(Math.min(c.o, c.c));
    ctx.fillRect(cx - bodyW / 2, top, bodyW, Math.max(1, bot - top));
  });
}

async function loadCandles() {
  const q = new URLSearchParams(stocksState);
  const res = await fetch("/api/demo/candles?" + q.toString());
  if (!res.ok) throw new Error("HTTP " + res.status);
  const data = await res.json();
  if (data.demo !== true || data.sample !== true) throw new Error("refusing to render: payload not marked sample");
  setText("sample-banner", data.banner);
  candleData = data.candles;
  drawCandles();
}

// ---- agents (display only)
async function loadAgents() {
  const res = await fetch("/api/demo/agents");
  if (!res.ok) throw new Error("HTTP " + res.status);
  const data = await res.json();
  if (data.demo !== true) throw new Error("refusing to render: payload not marked demo");
  const ks = data.kill_switch;
  setText("killswitch-value", ks.global === null ? ks.note : String(ks.global));
  const wrap = document.getElementById("teams");
  const tpl = document.getElementById("team-card");
  wrap.replaceChildren();
  for (const t of data.teams) {
    const node = tpl.content.cloneNode(true);
    node.querySelector(".team-name").textContent = t.name;
    node.querySelector(".team-status").textContent = t.status;
    node.querySelector(".team-phase").textContent = "Phase " + t.phase;
    node.querySelector(".team-budget").textContent = t.budget_used === null ? "n/a" : String(t.budget_used);
    node.querySelector(".team-last").textContent = t.last_action;
    wrap.appendChild(node);
  }
}

function showError(e) {
  setText("status", "Failed to load demo data: " + e.message);
}

// ---- data
async function loadOverview() {
  const res = await fetch("/api/demo/overview");
  if (!res.ok) throw new Error("HTTP " + res.status);
  const data = await res.json();
  if (data.demo !== true) throw new Error("refusing to render: payload not marked demo");
  const k = data.kpis;
  setKpi("equity", k.equity, fmtUsd.format);
  setKpi("pnl", k.todays_pnl, (v) => (v > 0 ? "+" : "") + fmtUsd.format(v));
  setKpi("bp", k.buying_power, fmtUsd.format);
  setKpi("pos", k.open_positions, String);
  fillEmptyTable("positions-body", 5, "No open positions");
  fillEmptyTable("orders-body", 5, "No orders");
  equityCurve = data.equity_curve;
  drawEquity();
}

// ---- live reload (dev only): reload the page when the server restarts
async function watchForReload() {
  let bootId = null;
  for (;;) {
    try {
      const res = await fetch("/api/dev/boot-id", { cache: "no-store" });
      const id = (await res.json()).boot_id;
      if (bootId === null) bootId = id;
      else if (id !== bootId) return location.reload();
    } catch (_) { /* server restarting */ }
    await new Promise((r) => setTimeout(r, 1000));
  }
}

document.addEventListener("DOMContentLoaded", () => {
  for (const btn of document.querySelectorAll(".tab")) {
    btn.addEventListener("click", () => showTab(btn.dataset.tab));
  }
  window.addEventListener("resize", () => { drawEquity(); drawCandles(); });
  document.getElementById("symbol-select").addEventListener("change", (ev) => {
    stocksState.symbol = ev.target.value;
    loadCandles().catch(showError);
  });
  for (const btn of document.querySelectorAll(".seg-btn")) {
    btn.addEventListener("click", () => {
      for (const b of document.querySelectorAll(".seg-btn")) b.classList.toggle("active", b === btn);
      stocksState.timeframe = btn.dataset.tf;
      loadCandles().catch(showError);
    });
  }
  loadOverview().catch((e) => setText("status", "Failed to load demo data: " + e.message));
  watchForReload();
});
