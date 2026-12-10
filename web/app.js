"use strict";

const $ = (id) => document.getElementById(id);
const POLL_MS = 250;
const MAX_LEVELS = 10;

let running = false;
let busy = false;
let lastUpdate = null;
let lastState = null;
let bannerUntil = 0;
let layer2Min = 0.5;
let controlTouched = 0;

/* ---------- formatting ---------- */
const isNum = (v) => typeof v === "number" && Number.isFinite(v);
const price = (v) => (isNum(v) ? v.toFixed(2) : "—");
// Book sizes run from thousands of ounces down to 0.001: rounding to 2dp turned
// real levels into "0.00" and made a populated ladder look empty.
const size = (v) => {
  if (!isNum(v)) return "—";
  if (v >= 100) return v.toFixed(1);
  if (v >= 1) return v.toFixed(2);
  return v.toFixed(3);
};
const money = (v) =>
  isNum(v) ? v.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 }) : "—";
const signed = (v, digits = 2) => (isNum(v) ? `${v >= 0 ? "+" : ""}${v.toFixed(digits)}` : "—");
const pct = (v) => (isNum(v) ? `${v.toFixed(0)}%` : "—");

function tone(el, value) {
  if (!el) return;
  el.classList.remove("pos", "neg", "flat");
  if (!isNum(value) || Math.abs(value) < 0.005) el.classList.add("flat");
  else el.classList.add(value > 0 ? "pos" : "neg");
}

function timeAgo(iso) {
  if (!iso) return "—";
  const then = new Date(iso).getTime();
  if (!Number.isFinite(then)) return "—";
  const seconds = Math.max(0, (Date.now() - then) / 1000);
  if (seconds < 2) return "just now";
  if (seconds < 60) return `${seconds.toFixed(0)}s ago`;
  if (seconds < 3600) return `${(seconds / 60).toFixed(0)}m ago`;
  return `${(seconds / 3600).toFixed(1)}h ago`;
}

/* ---------- regime ---------- */
const REGIME_LABELS = {
  up: "Uptrend",
  down: "Downtrend",
  flat: "Flat",
  warmup: "Warming up",
  off: "Off",
};

function renderRegime(state) {
  const regime = state.regime || {};
  const value = $("regime");
  const detail = $("regimeDetail");

  if (!Object.keys(regime).length) {
    value.textContent = "—";
    value.className = "flat";
    detail.textContent = "—";
    detail.title = "";
    return;
  }

  const status = regime.enabled === false ? "off" : regime.state || "warmup";
  value.textContent = REGIME_LABELS[status] || "—";
  value.className = `regime-${status}`;

  if (status === "off") {
    detail.textContent = "trend filter disabled";
  } else if (status === "warmup") {
    const lookback = isNum(regime.lookback_s) ? `${regime.lookback_s.toFixed(0)}s` : "—";
    detail.textContent = `need ${lookback} of mid history`;
  } else if (isNum(regime.move_ticks)) {
    const lookback = isNum(regime.lookback_s) ? `${regime.lookback_s.toFixed(0)}s` : "—";
    const parts = [
      `${regime.move_ticks >= 0 ? "+" : ""}${regime.move_ticks.toFixed(1)}t / ${lookback}`,
    ];
    if (isNum(regime.t_stat)) parts.push(`t ${regime.t_stat.toFixed(1)}`);
    if (isNum(regime.flow_bias)) {
      parts.push(`flow ${regime.flow_bias >= 0 ? "+" : ""}${(regime.flow_bias * 100).toFixed(0)}%`);
    }
    if (regime.tape_state && regime.tape_state !== "unknown") {
      parts.push(`tape ${regime.tape_state}`);
    }
    detail.textContent = parts.join(" · ");
  } else {
    detail.textContent = "—";
  }

  detail.title =
    "Trend = least-squares slope of the microprice over the lookback, in ticks. " +
    "It must beat its own noise (t) and clear the minimum move; the fast window " +
    "and taker flow (CVD) must not oppose it. Buys need up, sells need down, " +
    "flat is a veto. \"tape\" is the same slope measured on executed prices " +
    "(1s VWAP of taker prints) and may veto a book trend it contradicts.";
}

/* ---------- book ladder ---------- */
function renderLadder(state) {
  const book = state.book;
  const asksEl = $("asks");
  const bidsEl = $("bids");
  if (!book || !book.bids?.length || !book.asks?.length) {
    asksEl.innerHTML = "";
    bidsEl.innerHTML = "";
    $("bookMeta").textContent = "no depth";
    $("spreadText").innerHTML = `<b class="mid-px">—</b><span class="spread-val">spread —</span>`;
    return;
  }

  const bids = book.bids.slice(0, MAX_LEVELS);
  const asks = book.asks.slice(0, MAX_LEVELS);
  const maxSize = Math.max(
    1e-9,
    ...bids.map((l) => l[1]),
    ...asks.map((l) => l[1])
  );

  const row = (level, cls, touch) => {
    const [p, s] = level;
    const width = Math.max(3, Math.min(100, (s / maxSize) * 100));
    return `<div class="lvl ${cls}${touch ? " touch" : ""}">
      <span class="bar" style="--w:${width.toFixed(1)}%"></span>
      <span class="px">${price(p)}</span>
      <span class="sz">${size(s)}</span>
    </div>`;
  };

  // Asks are drawn highest-first so the touch sits against the spread band.
  asksEl.innerHTML = asks.map((l, i) => row(l, "ask", i === 0)).reverse().join("");
  bidsEl.innerHTML = bids.map((l, i) => row(l, "bid", i === 0)).join("");

  const totalLevels = Math.max(book.bids.length, book.asks.length);
  $("bookMeta").textContent =
    totalLevels > bids.length
      ? `${bids.length} of ${totalLevels} levels`
      : `${bids.length} × ${asks.length} levels`;
  const spread = (book.asks[0][0] - book.bids[0][0]).toFixed(2);
  const mid = isNum(state.mid) ? state.mid : (book.asks[0][0] + book.bids[0][0]) / 2;
  $("spreadText").innerHTML = `<b class="mid-px">${price(mid)}</b><span class="spread-val">spread ${spread}</span>`;
}

/* ---------- signal ---------- */
function renderSignal(state) {
  const score = isNum(state.score) ? state.score : 0;
  $("needle").style.setProperty("--s", Math.max(-1, Math.min(1, score)));
  $("scoreValue").textContent = signed(score, 3);
  $("scoreValue").className = "";

  const verdict = !state.book
    ? "waiting for depth"
    : score > 0.35
    ? "bid-heavy · long bias"
    : score < -0.35
    ? "ask-heavy · short bias"
    : "balanced";
  $("scoreVerdict").textContent = verdict;

  const badge = $("signalState");
  badge.className = "pill";
  if (score > 0.35) {
    badge.classList.add("buy");
    badge.textContent = "buy";
  } else if (score < -0.35) {
    badge.classList.add("sell");
    badge.textContent = "sell";
  } else {
    badge.textContent = "neutral";
  }

  const metrics = state.metrics || {};
  const setBar = (barId, valId, value, digits) => {
    const el = $(barId);
    const v = isNum(value) ? Math.max(-1, Math.min(1, value)) : 0;
    const width = Math.abs(v) * 50;
    el.style.left = v >= 0 ? "50%" : `${50 - width}%`;
    el.style.width = `${width}%`;
    el.style.opacity = Math.abs(v) < 0.02 ? "0.25" : "1";
    $(valId).textContent = signed(v, digits);
  };
  setBar("barImb", "valImb", metrics.imbalance, 2);
  setBar("barOfi", "valOfi", metrics.ofi, 2);
  setBar("barMic", "valMic", metrics.microprice, 2);
}

function renderLayer2(state) {
  const metrics = state.metrics || {};
  const vacuum = Number(metrics.vacuum);
  const sweep = Number(metrics.sweep);
  const score = Number(metrics.layer2);
  const vacEl = $("barVac");
  const swEl = $("barSweep");
  if (vacEl) {
    vacEl.style.left = "0%";
    vacEl.style.width = Number.isFinite(vacuum) && vacuum > 0 ? "100%" : "0%";
    vacEl.style.opacity = "1";
  }
  if (swEl) {
    swEl.style.left = "0%";
    swEl.style.width = Number.isFinite(sweep) && sweep > 0 ? "100%" : "0%";
    swEl.style.opacity = "1";
  }
  const vacVal = $("valVac");
  if (vacVal) vacVal.textContent = Number.isFinite(vacuum) ? (vacuum > 0 ? "yes" : "no") : "—";
  const swVal = $("valSweep");
  if (swVal) swVal.textContent = Number.isFinite(sweep) ? (sweep > 0 ? "yes" : "no") : "—";
  const scoreEl = $("layer2Score");
  if (scoreEl) scoreEl.textContent = Number.isFinite(score) ? score.toFixed(2) : "—";
  const minEl = $("layer2Min");
  if (minEl) minEl.textContent = Number.isFinite(layer2Min) ? layer2Min.toFixed(2) : "—";
  const badge = $("layer2State");
  if (badge) {
    badge.className = "pill";
    if (!Number.isFinite(score)) {
      badge.textContent = "idle";
    } else if (score >= layer2Min) {
      badge.classList.add("buy");
      badge.textContent = "confirmed";
    } else {
      badge.textContent = "blocked";
    }
  }
  const hint = $("layer2Hint");
  if (hint) {
    if (!Number.isFinite(score)) hint.textContent = "Waiting for depth.";
    else if (score >= layer2Min) hint.textContent = "Vacuum and sweep agree with the book.";
    else hint.textContent = "Need a vacuum and/or a sweep to confirm.";
  }
}

/* ---------- position ---------- */
function renderPosition(state) {
  const body = $("posBody");
  const badge = $("posState");
  const pos = state.position;

  if (!pos) {
    badge.className = "pill";
    badge.textContent = "flat";
    body.innerHTML = `<p class="empty">Flat — waiting for an edge.</p>`;
    return;
  }

  const long = pos.side === "BUY";
  badge.className = `pill ${long ? "buy" : "sell"}`;
  badge.textContent = long ? "long" : "short";

  body.innerHTML = `
    <div class="pos-side ${long ? "pos" : "neg"}">${pos.side}</div>
    <div class="pos-lots">${Number(pos.lots).toFixed(2)} lots</div>
    <dl class="kv">
      <div><dt>Entry</dt><dd>${price(pos.entry)}</dd></div>
      <div><dt>Stop</dt><dd>${pos.sl > 0 ? price(pos.sl) : "off"}</dd></div>
      <div><dt>Target</dt><dd>${pos.tp > 0 ? price(pos.tp) : "off"}</dd></div>
      <div><dt>Floating</dt><dd id="floatPnl">${signed(pos.profit)}</dd></div>
      <div><dt>Trail</dt><dd id="trailPnl">${pos.trail != null ? signed(pos.trail) : "off"}</dd></div>
    </dl>`;
  const floating = $("floatPnl");
  if (floating) tone(floating, pos.profit);
  const trail = $("trailPnl");
  if (trail && pos.trail != null) tone(trail, pos.trail);
}

/* ---------- risk ---------- */
function renderRisk(state) {
  const risk = state.risk || {};
  const dayStart = isNum(state.day_start_equity) ? state.day_start_equity : 0;
  const equity = isNum(state.equity) ? state.equity : 0;
  const maxLossPct = isNum(risk.max_daily_loss_pct) ? risk.max_daily_loss_pct : 2;
  const budget = dayStart > 0 ? (dayStart * maxLossPct) / 100 : 0;
  const used = budget > 0 ? Math.max(0, dayStart - equity) : 0;
  const usedPct = budget > 0 ? Math.min(100, (used / budget) * 100) : 0;

  const fill = $("budgetFill");
  fill.style.width = `${usedPct.toFixed(1)}%`;
  fill.classList.toggle("hot", usedPct >= 70);
  $("budgetText").textContent =
    maxLossPct <= 0
      ? "off — no daily loss cap"
      : budget > 0
      ? `${pct(usedPct)} of ${money(budget)}`
      : "—";

  const fixedLots = isNum(risk.fixed_lots) ? risk.fixed_lots : 0;
  $("riskPerTrade").textContent = fixedLots > 0
    ? `${fixedLots} lots`
    : isNum(risk.risk_per_trade_pct) ? `${risk.risk_per_trade_pct}%` : "—";
  $("riskMaxLoss").textContent = maxLossPct > 0 ? `${maxLossPct}%` : "off";
  const maxTrades = isNum(risk.max_daily_trades) ? risk.max_daily_trades : 0;
  $("riskTrades").textContent = `${state.trades_today ?? 0} / ${maxTrades > 0 ? maxTrades : "∞"}`;
  $("riskSpread").textContent = isNum(risk.max_spread_ticks) ? `${risk.max_spread_ticks} ticks` : "—";

  const badge = $("riskState");
  badge.className = "pill";
  if (state.halted) {
    badge.classList.add("sell");
    badge.textContent = "halted";
    $("riskNote").textContent = state.halted;
  } else if (maxTrades > 0 && (state.trades_today ?? 0) >= maxTrades) {
    badge.classList.add("warn");
    badge.textContent = "capped";
    $("riskNote").textContent = "Daily trade cap reached — no more entries today.";
  } else if (usedPct >= 70) {
    badge.classList.add("warn");
    badge.textContent = "tight";
    $("riskNote").textContent = "Most of today's loss budget is used — entries will stop at the cap.";
  } else {
    badge.textContent = "ok";
    $("riskNote").textContent = "All limits clear.";
  }
}

/* ---------- equity curve ---------- */
function renderCurve(points) {
  const line = $("curveLine");
  const fill = $("curveFill");
  const meta = $("curveMeta");

  if (!Array.isArray(points) || points.length < 2) {
    line.setAttribute("d", "");
    fill.setAttribute("d", "");
    meta.textContent = "—";
    return;
  }

  const w = 600;
  const h = 170;
  const pad = 10;
  const values = points.map((p) => p[1]);
  let min = Math.min(...values);
  let max = Math.max(...values);
  if (max - min < 1e-6) {
    max += 0.5;
    min -= 0.5;
  }
  const x = (i) => pad + (i / (points.length - 1)) * (w - 2 * pad);
  const y = (v) => h - pad - ((v - min) / (max - min)) * (h - 2 * pad);

  const d = points.map((p, i) => `${i ? "L" : "M"}${x(i).toFixed(1)},${y(p[1]).toFixed(1)}`).join(" ");
  line.setAttribute("d", d);
  fill.setAttribute("d", `${d} L${x(points.length - 1).toFixed(1)},${h - pad} L${x(0).toFixed(1)},${h - pad} Z`);

  const low = Math.min(...values).toFixed(2);
  const high = Math.max(...values).toFixed(2);
  meta.textContent = `${low} → ${high}`;
}

/* ---------- activity ---------- */
function renderEvents(events) {
  const list = $("events");
  if (!Array.isArray(events) || events.length === 0) {
    list.innerHTML = `<li class="empty">No events yet.</li>`;
    return;
  }
  list.innerHTML = events
    .slice(0, 16)
    .map((ev) => {
      const time = new Date(ev.ts).toLocaleTimeString([], { hour12: false });
      return `<li>
        <span class="ev-kind ${ev.kind}">${ev.kind}</span>
        <span class="ev-text">${escapeHtml(ev.text)}<span class="ev-detail"> ${escapeHtml(ev.detail || "")}</span></span>
        <span class="ev-time">${time}</span>
      </li>`;
    })
    .join("");
}

function escapeHtml(value) {
  return String(value ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

/* ---------- shell ---------- */
function render(state) {
  running = Boolean(state.running);

  const dot = $("statusDot");
  dot.dataset.state = state.error ? "error" : running ? "running" : "idle";
  $("statusText").textContent = state.error
    ? "engine error"
    : running
    ? `engine live · ${timeAgo(state.last_update)}`
    : state.books > 0
    ? "engine stopped"
    : "idle";

  const modeChip = $("modeChip");
  modeChip.textContent = state.mode || "paper";
  modeChip.classList.toggle("live", state.mode === "live");
  $("feedChip").textContent = `feed ${state.feed || "—"}`;

  const brokerPriceEl = $("brokerPrice");
  const brokerBasisEl = $("brokerBasis");
  if (brokerPriceEl) {
    const brokerPrice = isNum(state.broker_price) ? state.broker_price : null;
    const signalMid = isNum(state.mid) ? state.mid : null;
    if (brokerPrice !== null) {
      const basis = signalMid !== null ? brokerPrice - signalMid : null;
      brokerPriceEl.textContent = price(brokerPrice);
      if (brokerBasisEl) {
        brokerBasisEl.textContent =
          basis !== null
            ? `vs signal ${basis >= 0 ? "+" : ""}${basis.toFixed(2)}`
            : "MT5 fill";
        tone(brokerBasisEl, basis);
      }
      brokerPriceEl.title =
        basis !== null
          ? `Broker / MT5 price ${price(brokerPrice)} vs signal (Binance) mid ${price(signalMid)}: ${basis >= 0 ? "+" : ""}${basis.toFixed(2)}`
          : "Broker / MT5 price";
    } else {
      brokerPriceEl.textContent = "—";
      if (brokerBasisEl) {
        brokerBasisEl.textContent = "no broker price";
        brokerBasisEl.classList.remove("pos", "neg");
        brokerBasisEl.classList.add("flat");
      }
    }
  }

  const banner = $("banner");
  if (state.error) {
    banner.hidden = false;
    banner.textContent = state.error;
  } else if (Date.now() < bannerUntil) {
    banner.hidden = false;
  } else {
    banner.hidden = true;
  }

  const hasData = Boolean(state.book) && isNum(state.equity);
  $("equity").textContent = hasData ? money(state.equity) : "—";
  const delta = hasData && isNum(state.day_start_equity) ? state.equity - state.day_start_equity : NaN;
  $("equityDelta").textContent = isNum(delta) ? `${signed(delta)} today` : "—";
  tone($("equityDelta"), delta);

  const pnl = isNum(state.realised_pnl) ? state.realised_pnl : NaN;
  $("pnl").textContent = isNum(pnl) ? signed(pnl) : "—";
  tone($("pnl"), pnl);
  $("tradesToday").textContent = `${state.trades_today ?? 0} closed`;

  renderRegime(state);
  renderLadder(state);
  renderSignal(state);
  renderLayer2(state);
  renderPosition(state);
  renderRisk(state);
  renderCurve(state.equity_curve);
  renderEvents(state.events);

  $("engineMeta").textContent = `${state.books ?? 0} books · ${state.orders ?? 0} orders`;

  const btn = $("toggleBtn");
  btn.textContent = running ? "Stop engine" : "Start engine";
  btn.classList.toggle("stop", running);
  if (!state.book && running) {
    $("reason").textContent = "Connected — waiting for the first book snapshot.";
  } else if (state.halted) {
    $("reason").textContent = state.halted;
  } else {
    $("reason").textContent = running
      ? "Score blends depth imbalance, order flow at the touch and microprice edge."
      : "Engine stopped. Press start to stream depth.";
  }

  renderControls(state);
  lastState = state;
  lastUpdate = state.last_update;
}

async function poll() {
  try {
    const response = await fetch("/api/state", { cache: "no-store" });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    render(await response.json());
    // Keep the history tab live while it is on screen: a close should appear
    // without a reload, but re-reading the log 4× a second would be pointless.
    if (activeView === "history" && Date.now() - historyLoadedAt > 3000) loadHistory();
  } catch (error) {
    $("statusDot").dataset.state = "error";
    $("statusText").textContent = "dashboard offline";
  }
}

async function toggle() {
  if (busy) return;
  busy = true;
  const btn = $("toggleBtn");
  btn.disabled = true;
  try {
    await fetch("/api/engine", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ action: running ? "stop" : "start" }),
    });
    await poll();
  } catch (error) {
    /* the next poll surfaces the state */
  } finally {
    busy = false;
    btn.disabled = false;
  }
}

/* ---------- venue, lot size, manual close ---------- */
function showTransient(message) {
  const banner = $("banner");
  banner.textContent = message;
  banner.hidden = false;
  bannerUntil = Date.now() + 7000;
}

function renderControls(state) {
  const mode = state.mode || "paper";
  const fixed = isNum(state.risk?.fixed_lots) && state.risk.fixed_lots > 0 ? state.risk.fixed_lots : 0;

  // Venue and lot size are start-up settings, so they lock while the engine runs.
  // The lock is derived from the polled state only: every poll recomputes it, so a
  // failed request can never leave a control disabled.
  const modeSelect = $("modeSelect");
  const lotsInput = $("lotsInput");
  modeSelect.disabled = running;
  lotsInput.disabled = running;

  // Do not fight the user for 1.5 s after they change a control.
  if (Date.now() - controlTouched > 1500) {
    if (modeSelect.value !== mode) modeSelect.value = mode;

    const lots = fixed > 0 ? fixed.toFixed(2) : "";
    if (lotsInput.value !== lots) lotsInput.value = lots;
  }

  $("toolbar").classList.toggle("live", mode === "live");

  const size = fixed > 0 ? `${fixed.toFixed(2)} lots` : "auto lots";
  const venue = mode === "live" ? `live · ${size} · orders go to MT5` : `paper · ${size} · simulated fills`;
  $("controlNote").textContent = running ? `${venue} · stop the engine to change` : venue;

  const closeBtn = $("closeBtn");
  closeBtn.disabled = !(Boolean(state.position) && running);
  closeBtn.title = state.position
    ? `Close ${state.position.side} ${Number(state.position.lots).toFixed(2)} lots at market`
    : running
    ? "No open position"
    : "Start the engine to close positions";
}

async function sendControl(payload) {
  const response = await fetch("/api/engine", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  const data = await response.json().catch(() => ({}));
  if (!response.ok || data.ok === false) {
    throw new Error(data.error || `HTTP ${response.status}`);
  }
  return data;
}

$("modeSelect").addEventListener("change", async (event) => {
  const select = event.target;
  const mode = select.value;
  controlTouched = Date.now();
  if (mode === "live") {
    const ok = window.confirm(
      "Switch to LIVE trading?\n\nOrders will go to MetaTrader 5 with real money. " +
        "The engine restarts on the new venue."
    );
    if (!ok) {
      select.value = lastState?.mode || "paper";
      controlTouched = 0;
      return;
    }
  }
  try {
    const data = await sendControl({ action: "mode", mode });
    if (data.changed && data.restarted === false) {
      showTransient(`Mode set to ${mode} — press Start engine to run it.`);
    }
    await poll();
  } catch (error) {
    select.value = lastState?.mode || "paper";
    showTransient(error.message || "could not switch mode");
  } finally {
    controlTouched = 0;
  }
});

$("lotsInput").addEventListener("change", async (event) => {
  const input = event.target;
  controlTouched = Date.now();
  const raw = input.value.trim();
  const parsed = raw === "" ? 0 : Number(raw);
  if (!Number.isFinite(parsed) || parsed < 0) {
    input.value = lastState?.risk?.fixed_lots > 0 ? Number(lastState.risk.fixed_lots).toFixed(2) : "";
    showTransient("Lot size must be a number like 0.05 — leave it empty for auto.");
    return;
  }
  // 0.01 is the smallest step this desk trades; round anything finer away.
  const lots = Math.round(parsed * 100) / 100;
  input.value = lots > 0 ? lots.toFixed(2) : "";
  try {
    await sendControl({ action: "lots", lots });
    await poll();
  } catch (error) {
    showTransient(error.message || "could not change the lot size");
  } finally {
    controlTouched = 0;
  }
});

$("closeBtn").addEventListener("click", async () => {
  const button = $("closeBtn");
  button.disabled = true;
  controlTouched = Date.now();
  try {
    await sendControl({ action: "close" });
    showTransient("Close requested — it executes on the next book update.");
    await poll();
  } catch (error) {
    showTransient(error.message || "could not close the position");
  } finally {
    controlTouched = 0;
  }
});

/* ---------- tabs + settings ---------- */
// Always open on the desk; the other tabs are one click away.
let activeView = "live";
let settingsOriginal = {};
let historyLoadedAt = 0;

function setView(view) {
  activeView = view === "settings" || view === "history" ? view : "live";
  $("viewLive").hidden = activeView !== "live";
  $("viewHistory").hidden = activeView !== "history";
  $("viewSettings").hidden = activeView !== "settings";
  $("tabLive").classList.toggle("active", activeView === "live");
  $("tabHistory").classList.toggle("active", activeView === "history");
  $("tabSettings").classList.toggle("active", activeView === "settings");
  if (activeView === "settings") loadSettings();
  if (activeView === "history") loadHistory();
}

/* ---------- trade history ---------- */
const exitLabel = (reason) =>
  String(reason || "unknown").replace(/_/g, " ");

function stamp(iso) {
  if (!iso) return "—";
  const when = new Date(iso);
  if (!Number.isFinite(when.getTime())) return "—";
  const pad = (n) => String(n).padStart(2, "0");
  return `${pad(when.getUTCMonth() + 1)}-${pad(when.getUTCDate())} ${pad(
    when.getUTCHours()
  )}:${pad(when.getUTCMinutes())}:${pad(when.getUTCSeconds())}`;
}

// Entry clock in Indian Standard Time (UTC+05:30), the operator's trading day.
function istClock(iso) {
  if (!iso) return "—";
  const when = new Date(iso);
  if (!Number.isFinite(when.getTime())) return "—";
  const shifted = new Date(when.getTime() + 5.5 * 3600 * 1000);
  const pad = (n) => String(n).padStart(2, "0");
  return `${pad(shifted.getUTCHours())}:${pad(shifted.getUTCMinutes())}`;
}

function hold(seconds) {
  if (!isNum(seconds) || seconds <= 0) return "—";
  if (seconds < 90) return `${seconds.toFixed(0)}s`;
  if (seconds < 5400) return `${(seconds / 60).toFixed(0)}m`;
  return `${(seconds / 3600).toFixed(1)}h`;
}

function renderHistory(payload) {
  const summary = payload.summary || {};
  const trades = Array.isArray(payload.trades) ? payload.trades : [];
  const count = isNum(summary.trades) ? summary.trades : trades.length;

  $("historyMeta").textContent = count
    ? `${count} closed trade${count === 1 ? "" : "s"}${payload.path ? ` · ${payload.path.split(/[\\/]/).pop()}` : ""}`
    : "no trades yet";

  const cards = [
    {
      label: "Net PnL",
      value: signed(summary.net_pnl),
      tone: summary.net_pnl,
      note: `${signed(summary.expectancy)} per trade`,
    },
    {
      label: "Trades",
      value: String(count),
      note: `${summary.wins ?? 0}W · ${summary.losses ?? 0}L${summary.scratches ? ` · ${summary.scratches} flat` : ""}`,
    },
    {
      label: "Win rate",
      value: count ? pct(summary.win_rate) : "—",
      note: `avg win ${money(summary.avg_win)} · avg loss ${money(summary.avg_loss)}`,
    },
    {
      label: "Profit factor",
      value: isNum(summary.profit_factor) ? summary.profit_factor.toFixed(2) : "—",
      tone: isNum(summary.profit_factor) ? summary.profit_factor - 1 : undefined,
      note: `${money(summary.gross_profit)} won / ${money(summary.gross_loss)} lost`,
    },
    {
      label: "Avg R",
      value: count ? signed(summary.avg_r) : "—",
      tone: summary.avg_r,
      note: `best ${signed(summary.best)} · worst ${signed(summary.worst)}`,
    },
    {
      label: "Avg hold",
      value: count ? hold(summary.avg_hold_s) : "—",
      note: count ? `${summary.total_lots} lots traded` : "waiting for the first close",
    },
  ];

  $("historyStats").innerHTML = cards
    .map((card) => {
      const toneClass = isNum(card.tone) ? (card.tone > 0.005 ? "pos" : card.tone < -0.005 ? "neg" : "") : "";
      return `<div class="hstat">
        <span class="label">${escapeHtml(card.label)}</span>
        <strong class="${toneClass}">${card.value}</strong>
        ${card.note ? `<span class="delta">${escapeHtml(card.note)}</span>` : ""}
      </div>`;
    })
    .join("");

  $("historyNote").textContent = count
    ? "Every round trip the engine closed, newest first — read from the trade detail log, so it survives restarts."
    : "No closed trades yet — the log fills as the bot flattens.";

  const body = $("historyRows");
  if (!trades.length) {
    body.innerHTML = `<tr class="empty"><td colspan="11">Nothing logged yet. Trades appear here the moment a position closes.</td></tr>`;
    return;
  }

  body.innerHTML = trades
    .map((trade) => {
      const pnl = isNum(trade.pnl) ? trade.pnl : 0;
      const long = trade.side === "BUY";
      return `<tr>
        <td>${trade.trade_id ?? "—"}</td>
        <td>${stamp(trade.exit_ts || trade.entry_ts)}</td>
        <td class="num">${istClock(trade.entry_ts || trade.exit_ts)}</td>
        <td class="${long ? "side-buy" : "side-sell"}">${long ? "BUY" : "SELL"}</td>
        <td class="num">${isNum(trade.lots) ? trade.lots.toFixed(2) : "—"}</td>
        <td class="num col-entry">${price(trade.entry_price)}</td>
        <td class="num">${price(trade.exit_price)}</td>
        <td class="num">${hold(trade.hold_s)}</td>
        <td class="reason" title="${escapeHtml(exitLabel(trade.exit_reason))} · score ${signed(trade.entry_score, 2)}">${escapeHtml(exitLabel(trade.exit_reason))}</td>
        <td class="num ${pnl >= 0 ? "pnl-pos" : "pnl-neg"}">${isNum(trade.r_multiple) ? signed(trade.r_multiple) : "—"}</td>
        <td class="num ${pnl >= 0 ? "pnl-pos" : "pnl-neg"}">${signed(pnl)}</td>
      </tr>`;
    })
    .join("");
}

async function loadHistory() {
  try {
    const response = await fetch("/api/trades", { cache: "no-store" });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    renderHistory(await response.json());
    historyLoadedAt = Date.now();
  } catch (error) {
    $("historyMeta").textContent = "history unavailable";
    // Back off like a success, or every 250 ms poll would retry a dead server.
    historyLoadedAt = Date.now();
  }
}

function fieldControl(item) {
  const id = `set_${item.key.replace(/\./g, "_")}`;
  if (item.kind === "bool") {
    return `<label class="switch"><input type="checkbox" id="${id}" ${item.value ? "checked" : ""}><span></span></label>`;
  }
  if (item.kind === "text") {
    return `<input class="set-input" type="text" id="${id}" value="${escapeHtml(item.value ?? "")}" spellcheck="false">`;
  }
  const step = isNum(item.step) ? item.step : item.kind === "int" ? 1 : 0.01;
  const min = isNum(item.min) ? ` min="${item.min}"` : "";
  const max = isNum(item.max) ? ` max="${item.max}"` : "";
  // With the cap switched off, show the number the switch would restore.
  const value = item.unlimited && !(Number(item.value) > 0) ? item.fallback ?? 0 : item.value;
  return `<input class="set-input" type="number" id="${id}" value="${value}"${min}${max} step="${step}">`;
}

function renderSettings(payload) {
  const schema = Array.isArray(payload.schema) ? payload.schema : [];
  settingsOriginal = Object.fromEntries(schema.map((item) => [item.key, item.value]));
  const l2 = schema.find((item) => item.key === "signal.layer2_min_score");
  if (l2) layer2Min = Number(l2.value);
  const groups = [];
  for (const item of schema) if (!groups.includes(item.group)) groups.push(item.group);

  $("settingsBody").innerHTML = groups
    .map((group) => {
      const rows = schema
        .filter((item) => item.group === group)
        .map((item) => {
          const limitOn = Number(item.value) > 0;
          return `<div class="settings-row" data-key="${item.key}" data-kind="${item.kind}" data-unlimited="${Boolean(item.unlimited)}">
            <div class="settings-label">
              <span>${escapeHtml(item.label)}</span>
              ${item.help ? `<small>${escapeHtml(item.help)}</small>` : ""}
            </div>
            <div class="settings-control">
              ${
                item.unlimited
                  ? `<label class="switch" title="On = use this limit, off = no limit"><input type="checkbox" class="limit-toggle" ${limitOn ? "checked" : ""}><span></span></label>`
                  : ""
              }
              ${fieldControl(item)}
              ${item.live ? "" : `<em class="pill">restart</em>`}
            </div>
          </div>`;
        })
        .join("");
      return `<section class="settings-group"><h3>${escapeHtml(group)}</h3>${rows}</section>`;
    })
    .join("");

  for (const row of $("settingsBody").querySelectorAll(".settings-row")) {
    const toggle = row.querySelector(".limit-toggle");
    if (!toggle) continue;
    const number = row.querySelector("input:not(.limit-toggle)");
    const sync = () => {
      number.disabled = !toggle.checked;
    };
    toggle.addEventListener("change", sync);
    sync();
  }

  $("settingsMeta").textContent = payload.path ? `overrides → ${payload.path}` : "in memory only";
  $("settingsStatus").textContent = "";
}

async function loadSettings() {
  try {
    const response = await fetch("/api/settings", { cache: "no-store" });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    renderSettings(await response.json());
  } catch (error) {
    $("settingsMeta").textContent = "settings unavailable";
  }
}

function collectSettings() {
  const values = {};
  for (const row of $("settingsBody").querySelectorAll(".settings-row")) {
    const key = row.dataset.key;
    const kind = row.dataset.kind;
    const toggle = row.querySelector(".limit-toggle");
    const control = row.querySelector("input:not(.limit-toggle)");
    if (!control) continue;
    if (kind === "bool") values[key] = control.checked;
    else if (kind === "text") values[key] = control.value;
    else values[key] = toggle && !toggle.checked ? 0 : control.value === "" ? 0 : Number(control.value);
  }

  // Send only what actually moved, so the server reports real changes.
  const changed = {};
  for (const [key, value] of Object.entries(values)) {
    const before = settingsOriginal[key];
    const same =
      typeof value === "boolean" || typeof before === "boolean"
        ? Boolean(value) === Boolean(before)
        : typeof value === "string" || typeof before === "string"
        ? String(value) === String(before)
        : Number(value) === Number(before);
    if (!same) changed[key] = value;
  }
  return changed;
}

$("tabLive").addEventListener("click", () => setView("live"));
$("tabHistory").addEventListener("click", () => setView("history"));
$("tabSettings").addEventListener("click", () => setView("settings"));
$("settingsDiscard").addEventListener("click", loadSettings);
$("settingsSave").addEventListener("click", async () => {
  const values = collectSettings();
  if (Object.keys(values).length === 0) {
    $("settingsStatus").textContent = "nothing changed";
    return;
  }
  const button = $("settingsSave");
  button.disabled = true;
  $("settingsStatus").textContent = "saving…";
  try {
    const response = await fetch("/api/settings", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ values }),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok || data.ok === false) throw new Error(data.error || `HTTP ${response.status}`);
    const restart = Array.isArray(data.restart_to_apply) ? data.restart_to_apply : [];
    if (Array.isArray(data.applied_live) && data.applied_live.length) {
      showTransient(`Applied now: ${data.applied_live.join(", ")}`);
    }
    await loadSettings();
    await poll();
    $("settingsStatus").textContent = restart.length
      ? `saved · restart the engine for ${restart.length} setting(s)`
      : "saved · applied";
  } catch (error) {
    $("settingsStatus").textContent = "";
    showTransient(error.message || "could not save settings");
  } finally {
    button.disabled = false;
  }
});

$("toggleBtn").addEventListener("click", toggle);
setView(activeView);
poll();
setInterval(poll, POLL_MS);
