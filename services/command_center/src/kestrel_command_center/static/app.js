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
    ctx.fillText("n/a", w / 2, h / 2);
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

// ---- data
async function loadOverview() {
  const res = await fetch("/api/demo/overview");
  if (!res.ok) throw new Error("HTTP " + res.status);
  const data = await res.json();
  if (data.demo !== true) throw new Error("refusing to render: payload not marked demo");
  const k = data.kpis;
  setText("kpi-equity", fmtUsd.format(k.equity));
  const pnl = document.getElementById("kpi-pnl");
  pnl.textContent = (k.todays_pnl >= 0 ? "+" : "") + fmtUsd.format(k.todays_pnl);
  pnl.className = "kpi-value " + (k.todays_pnl >= 0 ? "up" : "down");
  setText("kpi-bp", fmtUsd.format(k.buying_power));
  setText("kpi-pos", String(k.open_positions));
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
  window.addEventListener("resize", drawEquity);
  loadOverview().catch((e) => setText("status", "Failed to load demo data: " + e.message));
  watchForReload();
});
