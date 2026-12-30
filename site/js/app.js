import { DEFAULT_CONFIG, expandUnderlying, legPrice, portfolioMargin, SCENARIOS, skipDelivery, underlyingPrice } from "./margin.js";
import { isLongOption, isOtmShort, planDelta, planReduction, unhedgedUnits } from "./shortfall.js";
import { candidatesFromCSV, candidatesFromText, resolveExpiry } from "./importer.js";
import { banCheck } from "./banrules.js";
import { checkLimits, circularDelta, counts, EXPIRY_MIN, LIMITS, minutesToExpiry, NO_CURE_MIN, planLimit } from "./positionlimit.js";

// Exchange: ?ex=mcx in the address, else the last one picked (NSE by default). MCX data is in api/v1/mcx/.
const EX = (() => {
  let e = new URLSearchParams(location.search).get("ex");
  try {
    if (e) localStorage.setItem("span-exchange", e);
    else e = localStorage.getItem("span-exchange");
  } catch {}
  return e === "mcx" ? "mcx" : "nse";
})();
const MCX = EX === "mcx";
const API = MCX ? "api/v1/mcx/" : "api/v1/";
let selectedExpiry = "";
let calculatorSymbol = "";
const matchesExpiry = (date) => !selectedExpiry || date === selectedExpiry;
function setExpiry(date) {
  selectedExpiry = date;
  $("#expiryFilter").value = date;
  try { localStorage.setItem(`span-expiry-${EX}`, date); } catch {}
  route();
}
const XN = MCX ? "MCX" : "NSE";                    // short exchange name for text
const EXPO = MCX ? "ELM" : "Exposure";             // the margin charged on top of SPAN
const POS_KEY = MCX ? "span-positions-mcx" : "span-positions";
const $ = (s, el = document) => el.querySelector(s);
const app = $("#app");
const S = { meta: null, lots: {}, contracts: {}, changes: null, positions: loadPositions() };

// ------------------------------------------------------------------ helpers
const MONTHS = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"];
const inr = (x, d = 0) => "₹" + Number(x || 0).toLocaleString("en-IN", { maximumFractionDigits: d, minimumFractionDigits: d });
const num = (x, d = 2) => (x == null ? "–" : Number(x).toLocaleString("en-IN", { maximumFractionDigits: d, minimumFractionDigits: d }));
const pe2date = (pe) => `${+pe.slice(6, 8)} ${MONTHS[+pe.slice(4, 6) - 1][0]}${MONTHS[+pe.slice(4, 6) - 1].slice(1).toLowerCase()} ${pe.slice(0, 4)}`;
const iso2date = (d) => pe2date(d.replaceAll("-", ""));
// option strikes are shown without thousands separators (25900, not 25,900), like the exchanges write them
const strk = (k) => (k % 1 ? String(+Number(k).toFixed(2)) : String(k));
const SNAP = { ...Object.fromEntries(Array.from({ length: 98 }, (_, i) => [`i${i + 2}`, `Intraday ${i + 1}`])),
  i1: "Begin day", i10: "End of day", s: "End of day" };
const esc = (s) => String(s).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
const signed = (x, d = 2, unit = "") => {
  if (x == null) return '<span class="muted">–</span>';
  x = Math.round(x * 10 ** d) / 10 ** d || 0; // a change that rounds to 0.00 shows as plain 0.00, not "+0.00" in colour
  return `<span class="${x > 0 ? "up" : x < 0 ? "down" : "muted"}">${x > 0 ? "+" : ""}${num(x, d)}${unit}</span>`;
};
// corporate action (bonus, split...) between two files: the price and margin per lot jump without a real change in risk
const caTag = (ca) => (ca ? ` <span class="ca" title="Corporate action (ex-date in this period): ${esc(ca)}">CA · ${esc(ca)}</span>` : "");
// percentage change of a price: green when it rises
const priceChg = (cur, prev) => {
  if (cur == null || !prev) return '<span class="muted">–</span>';
  const p = ((cur - prev) / prev) * 100;
  return `<span class="${p > 0 ? "gain" : p < 0 ? "loss" : "muted"}">${p > 0 ? "+" : ""}${num(p)}%</span>`;
};

async function getJSON(path) {
  // no-cache: ask whether the file changed (a short "not modified" if not), so a page never mixes a new file's
  // header with the previous file's figures from the browser's cache
  const r = await fetch(API + path, { cache: "no-cache" });
  if (!r.ok) throw new Error(`${path}: HTTP ${r.status}`);
  return r.json();
}
// Calculator and shortfall: the day's begin-of-day (BOD) SPAN file or the latest one, as the user picks.
const BASIS_KEY = `span-basis-${EX}`;
const useBod = () => S.basis === "bod" && !!S.meta?.bod;
const spanFile = () => (useBod() ? S.meta.bod : S.meta.latest);
// Contracts per SPAN file, kept for both so switching back and forth needs no new download.
// S.contracts is the cache of the file in use.
const contractCache = { latest: S.contracts, bod: {} };
async function loadContracts(cache, bod, sym) {
  // an underlying missing from the BOD file (rare: listed during the day) comes from the latest file
  const dir = bod && S.meta.bod.underlyings?.includes(sym) ? "contracts_bod" : "contracts";
  if (!cache[sym]) cache[sym] = nseOnly(sym, expandUnderlying(await getJSON(`${dir}/${encodeURIComponent(sym)}.json`)));
  return cache[sym];
}
const contracts = (sym) => loadContracts(S.contracts, useBod(), sym);
// NSE's SPAN file also lists BSE (BFO) expiries of the same stocks and indices (e.g. Thursday 31 Dec next to
// NSE's Tuesday 29 Dec). Positions here are NFO ones, so those are left out; BSE-only underlyings (SENSEX,
// BANKEX, ...) keep all theirs. With no NSE lot file to tell them apart, nothing is dropped.
function nseOnly(sym, u) {
  if (MCX || S.meta.bse?.includes(sym)) return u;
  // NSE's lot file lists NSE's exact expiry dates; without it, NSE's expiry weekday (Tuesday, or Monday after
  // a holiday) tells them apart, as the Python side does
  const nseDates = Object.keys(S.lots[sym] || {}).filter((k) => /^\d{8}$/.test(k));
  const wd = (pe) => new Date(Date.UTC(+pe.slice(0, 4), +pe.slice(4, 6) - 1, +pe.slice(6, 8))).getUTCDay();
  const keep = nseDates.length ? (pe) => nseDates.includes(pe) : (pe) => wd(pe) === 1 || wd(pe) === 2;
  const futures = u.futures.filter((f) => keep(f.pe)), options = u.options.filter((o) => keep(o.pe));
  return futures.length || options.length ? { ...u, futures, options } : u;
}
function basisToggle() {
  const b = S.meta.bod, L = S.meta.latest;
  const t = (f) => `${iso2date(f.date)} · ${esc(f.label || SNAP[f.snap] || f.snap)}${f.created ? ` · created ${esc(f.created)}` : ""} · ${esc(f.source || "")}`;
  return `<div class="basis"><span class="muted">SPAN file</span>
    <div class="chips" id="basisSw" role="group" aria-label="SPAN file">
      <button data-b="bod"${b ? ` title="${t(b)}"` : ' disabled title="The latest file is the day\'s first file: no separate begin-of-day file"'}${useBod() ? ' class="on"' : ""}>BOD${b ? ` · ${esc(b.label)}` : ""}</button>
      <button data-b="latest" title="${t(L)}"${useBod() ? "" : ' class="on"'}>Latest · ${esc(L.label)}</button>
    </div>
    <span class="muted">${useBod() ? `<code>${esc(b.source)}</code>` : `<code>${esc(L.source)}</code>`}</span></div>`;
}
function wireBasis() {
  document.querySelectorAll("#basisSw button").forEach((btn) => {
    btn.onclick = async () => {
      const next = btn.dataset.b;
      if (btn.disabled || (next === "bod") === useBod() || S.switching) return;
      // Load the other file's contracts for every position (and the form's underlying) first, then
      // switch in one go: the page never shows empty while they download, and keeps its scroll.
      S.switching = true;
      document.querySelectorAll("#basisSw button").forEach((b) => b.classList.toggle("on", b === btn));
      document.body.classList.add("busy");
      const cache = contractCache[next];
      const syms = new Set([...S.positions.map((p) => p.u), calculatorSymbol].filter(Boolean));
      try {
        await Promise.all([...syms].map((sym) => loadContracts(cache, next === "bod" && !!S.meta.bod, sym).catch(() => null)));
      } finally {
        S.switching = false;
        document.body.classList.remove("busy");
      }
      S.basis = next;
      S.contracts = cache; // prices and risk arrays differ between the two files
      try { localStorage.setItem(BASIS_KEY, S.basis); } catch {}
      const y = window.scrollY;
      await route();
      window.scrollTo(0, y);
    };
  });
}
// Lot size for one expiry: exact date (NSE contract file) > same month (fo_mktlots.csv or another
// expiry that month) > null, which makes the calculator work in units.
function lotFor(sym, pe) {
  const m = S.lots[sym];
  if (!m) return null;
  if (m[pe]) return m[pe];
  const month = `${MONTHS[+pe.slice(4, 6) - 1]}-${pe.slice(2, 4)}`;
  if (m[month]) return m[month];
  const same = Object.keys(m).find((k) => /^\d{8}$/.test(k) && k.slice(0, 6) === pe.slice(0, 6));
  return same ? m[same] : null;
}
// NSE Clearing's SPAN file also carries BSE contracts. With NSE's contract file loaded, an expiry it
// doesn't list is a BSE one (BSE index contracts like SENSEX aren't in it at all).
function isBse(sym, pe) {
  const m = S.lots[sym];
  const nseDates = m ? Object.keys(m).filter((k) => /^\d{8}$/.test(k)) : [];
  if (!nseDates.length) return S.meta.bse?.includes(sym) ?? false;
  return !nseDates.includes(pe);
}
// One row per contract: quantities of the same contract are added up (a sell nets against a buy);
// a contract that nets to zero is dropped. The first row's settings (ticked, kept) stay.
function mergePositions(list) {
  const out = [], at = new Map();
  for (const p of list) {
    const key = `${p.u}|${p.kind}|${p.pe}|${p.kind === "F" ? "" : Number(p.k)}`;
    const q = at.get(key);
    if (q) q.qty += p.qty;
    else { const c = { ...p }; at.set(key, c); out.push(c); }
  }
  return out.filter((p) => p.qty).map((p) => (p.lot > 1 ? { ...p, lots: Math.abs(p.qty) / p.lot } : p));
}
function loadPositions() {
  try { return mergePositions(JSON.parse(localStorage.getItem(POS_KEY) || "[]")); } catch { return []; }
}
function savePositions() {
  try { localStorage.setItem(POS_KEY, JSON.stringify(S.positions)); } catch {}
}
// margin the broker blocks: premium on bought options is paid already, so it's shown apart, not in this
const need = (r) => r.total - r.premiumPaid;
const posLabel = (p) => `${esc(p.u)} ${pe2date(p.pe)}${isBse(p.u, p.pe) ? " (BSE)" : ""} ${p.kind === "F" ? "FUT" : strk(p.k) + (p.kind === "C" ? " CE" : " PE")}`;
// NSE nets long option value across underlyings (also before the data's meta carries the setting)
const marginCfg = () => ({ portfolio_option_value: !MCX, ...S.meta.config });
const posContract = (p, cache = S.contracts) => {
  const c = cache[p.u];
  return c && (p.kind === "F" ? c.futures.find((f) => f.pe === p.pe) : c.options.find((o) => o.pe === p.pe && o.o === p.kind && o.k === p.k));
};
// ---- F&O ban (NSE): api ban.json has each banned stock's SPAN deltas before the ban and at the previous close
const banOf = (sym) => S.ban?.scrips.find((b) => b.sym === sym);
// delta per unit: 4 decimals, or all 6 of the SPAN file when 4 would show a small delta as zero
const dTxt = (d) => num(d, d && Math.abs(d) < 0.00095 ? 6 : 4);
// the delta the F&O ban check goes by: the 2 PM file's once it's out, else the latest's; a future's is always 1.
// Stocks not in the ban: the SPAN file in use.
const checkDelta = (p) => {
  const b = banOf(p.u);
  if (!b || !posContract(p)) return posContract(p)?.d;
  return p.kind === "F" ? 1 : (b.pm2 ? b.deltas[banKey(p.kind, p.pe, p.k)]?.[2] : null) ?? (posContract(p, contractCache.latest) ?? posContract(p)).d;
};
const checkNet = (list) => list.reduce((t, p) => t + p.qty * (checkDelta(p) ?? 0), 0);
const banKey = (kind, pe, k) => (kind === "F" ? `F|${pe}` : `${kind}|${pe}|${Number(k)}`); // same text as contract_key() in span/ban.py
const banSince = (b) => `${b.sinceKnown ? "since" : "since before"} ${iso2date(b.since)}`;
const banTag = (sym) => {
  const b = banOf(sym);
  return b ? ` <a class="ban" href="#/ban/${encodeURIComponent(sym)}" title="In NSE's F&amp;O ban list for ${iso2date(S.ban.tradeDate)} (${banSince(b)}). Click for its delta changes.">F&amp;O BAN</a>` : "";
};
// a change in delta: green ▲ if it rose, red ▼ if it fell (stronger from 0.05)
const deltaChg = (now, then) => {
  if (now == null || then == null) return '<span class="muted">–</span>';
  const x = Math.round((now - then) * 1e4) / 1e4 || 0;
  return x ? `<span class="dchg ${x > 0 ? "gain" : "loss"}${Math.abs(x) >= 0.05 ? " big" : ""}">${x > 0 ? "▲ +" : "▼ "}${num(x, 4)}</span>` : `<span class="muted">${num(0, 4)}</span>`;
};
// net delta of positions in one stock: now, and with the deltas from before the ban (null if a contract wasn't listed then)
const netDelta = (list, b) => ({
  now: list.reduce((t, p) => t + p.qty * (posContract(p)?.d ?? 0), 0),
  base: b?.base ? list.filter((p) => posContract(p)).reduce((t, p) => {
    const d = b.deltas[banKey(p.kind, p.pe, p.k)]?.[0];
    return t == null || d == null ? null : t + p.qty * d;
  }, 0) : null,
});
const units = (x) => {
  // under one unit: decimals, so a small delta on the other side of zero doesn't read as 0
  if (Math.abs(x) >= 0.005 && Math.abs(x) < 0.5) return `${x > 0 ? "+" : ""}${num(x, 2)}`;
  const r = Math.round(x) || 0; return `${r > 0 ? "+" : ""}${num(r, 0)}`; };
// a stock in the F&O ban: its positions' net delta before the ban and now, highlighted if it moved
function banBox(sym, list) {
  const b = banOf(sym);
  if (!b) return "";
  const n = netDelta(list, b), now = Math.round(n.now), was = n.base == null ? null : Math.round(n.base);
  const c = was == null ? 0 : Math.abs(now) - Math.abs(was), flip = was != null && now * was < 0;
  return `<div class="banbox${c || flip ? " on" : ""}"><b>In F&amp;O ban</b> ${banSince(b)}. ${was == null
    ? "Some of these contracts have no delta from before the ban, so there's nothing to compare with."
    : `Net delta of these same positions: <b>${units(was)}</b> before the ban (${iso2date(b.base.date)}), <b>${units(now)}</b> now. ${
      flip ? "<b>It has changed sign</b> because the contracts' deltas moved." : c ? `<b>${c > 0 ? "▲ Larger" : "▼ Smaller"} by ${num(Math.abs(c), 0)}</b> because the contracts' deltas moved.` : "No change."}`}
    <div class="muted">During the ban, trades must bring the net delta closer to zero by the end of the day. <a href="#/ban/${encodeURIComponent(sym)}">Delta by contract →</a></div></div>`;
}
// Shortfall planner settings shared by its page and the calculator's card: "margin" (rupees) or "delta" (net delta units)
const sfKey = (k) => `span-shortfall-${k}-${EX}`;
const sfGet = (k) => { try { return localStorage.getItem(sfKey(k)) || ""; } catch { return ""; } };
const sfSet = (k, v) => { try { localStorage.setItem(sfKey(k), v); } catch {} };
const sfModes = (id, limit = false) => `<div class="chips" id="${id}" role="group" aria-label="Plan cuts by"><button data-m="margin">Margin ₹</button><button data-m="delta">Delta</button>${limit ? '<button data-m="limit" title="Client position limits in index options (NSE/SURV/70553)">Position limit</button>' : ""}</div>`;
// the underlyings of the ticked positions with their net delta; picks the saved one, else one in the F&O ban, else the first
function fillDeltaSyms(sel) {
  const active = S.positions.filter((p) => !p.off), syms = [...new Set(active.map((p) => p.u))], saved = sfGet("dsym");
  const pick = syms.includes(saved) ? saved : syms.find(banOf) || syms[0];
  sel.innerHTML = syms.map((u) => `<option value="${esc(u)}"${u === pick ? " selected" : ""}>${esc(u)} · net delta ${units(checkNet(active.filter((p) => p.u === u)))}${banOf(u) ? " · F&amp;O ban" : ""}</option>`).join("")
    || '<option value="">No positions ticked</option>';
}
const cssVar = (n) => getComputedStyle(document.documentElement).getPropertyValue(n).trim();

// ------------------------------------------------------------------ router
const routes = { calculator: calculatorPage, shortfall: shortfallPage, changes: changesPage, bod: bodPage, ban: banPage, history: historyPage, data: dataPage };
async function route() {
  const [name, arg] = location.hash.replace(/^#\/?/, "").split("/");
  const page = routes[name] ? name : "calculator";
  document.querySelectorAll("nav a").forEach((a) => a.classList.toggle("on", a.dataset.route === page));
  try {
    await routes[page](arg && decodeURIComponent(arg));
  } catch (e) {
    app.innerHTML = `<div class="card empty">Couldn't load data: ${esc(e.message)}.<br>Run <code>python build.py</code> first.</div>`;
  }
}

// ------------------------------------------------------------------ calculator
async function calculatorPage() {
  const unders = S.meta.underlyings.filter((u) => !selectedExpiry || u.expiries?.includes(selectedExpiry));
  const defaultSymbol = [calculatorSymbol, MCX ? "GOLD" : "NIFTY"].find((sym) => unders.some((u) => u.sym === sym))
    || unders[0]?.sym || "";
  app.innerHTML = `
    <h1>${MCX ? "MCX commodity margin calculator" : "F&amp;O margin calculator"}</h1>
    <p class="lede">SPAN and ${MCX ? "extreme loss margin (ELM), plus MCX's tender, additional, special and delivery margins," : "exposure margin"} for any mix of ${XN} futures and options, calculated in your browser from
      ${XN} Clearing's ${esc(SNAP[spanFile().snap] || spanFile().snap)} SPAN file of ${iso2date(spanFile().date)}.
      Hedged positions get the same offset ${XN} gives.</p>
    ${basisToggle()}
    <div id="glance" class="glance" hidden aria-live="polite"></div>
    <div class="grid2">
      <div>
        <div class="card" id="impCard">
          <h2>Add a position</h2>
          ${selectedExpiry ? '<p class="hint">The expiry filter applies to contract selection. The margin total includes all positions you have added.</p>' : ""}
          <div class="form">
            <div><label>Underlying</label>
              <input id="fU" list="uList" value="${esc(defaultSymbol)}" autocomplete="off">
              <datalist id="uList">${unders.map((u) => `<option value="${esc(u.sym)}">`).join("")}</datalist></div>
            <div><label id="fKindL">Type</label>
              <select id="fKind" hidden><option value="F">Futures</option><option value="C">Call (CE)</option><option value="P">Put (PE)</option></select>
              <div class="seg pill" role="group" aria-labelledby="fKindL" id="fKindSeg"><button data-k="F" class="on">FUT</button><button data-k="C">CE</button><button data-k="P">PE</button></div></div>
            <div><label>Expiry</label><select id="fPe"></select></div>
            <div><label>Strike</label><select id="fK"></select></div>
            <div><label id="fQtyL">Lots</label><input id="fQty" type="number" min="1" value="1"></div>
            <div><label>Side</label>
              <div class="seg"><button id="fBuy" class="on buy">Buy</button><button id="fSell">Sell</button></div></div>
            <div><label>&nbsp;</label><button class="primary" id="fAdd" style="width:100%">Add</button></div>
          </div>
          <div class="formfoot"><div class="hint" id="fInfo"></div>
            <label class="drop" id="impDrop" title="A positions CSV or screenshot from your broker. It's read in your browser: nothing is uploaded. You check what was read before it's added.">
              <input type="file" id="impFile" accept=".csv,.txt,text/csv,text/plain,image/*">
              <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><path d="M12 16V4M6 10l6-6 6 6M4 20h16"/></svg>
              <b>Import CSV or screenshot</b><span class="muted"> · drop or paste</span></label>
            <a class="hint" href="positions_template.csv" download style="margin:0">template</a></div>
          <div id="impStatus" class="hint"></div>
          <div id="impReview"></div>
        </div>
        <div class="card">
          <div class="toolbar" style="justify-content:space-between;margin:0 0 6px"><h2 style="margin:0">Positions <span class="muted" id="posCount" style="font-weight:400"></span></h2>
            <button id="clearAll" class="ghost" style="font-size:13px">Clear all</button></div>
          <div class="scroll"><table id="posTable"></table></div>
        </div>
      </div>
      <div>
        <div class="card" id="sfQuick">
          <div class="toolbar" style="justify-content:space-between;margin:0 0 10px"><h2 style="margin:0" id="qTitle"></h2>${sfModes("qMode")}</div>
          <select id="qSym" aria-label="Underlying" style="width:100%;margin-bottom:8px"></select>
          <div class="toolbar" style="margin:0;gap:8px;flex-wrap:nowrap">
            <input id="qAmt" inputmode="decimal" autocomplete="off" style="flex:1;min-width:0">
            <button class="primary" id="qGo">Plan cuts →</button>
          </div>
          <div class="hint" style="margin-bottom:0" id="qHint"></div>
        </div>
        <div class="card" id="bodImpCard" hidden>
          <h2 style="margin:0 0 6px">BOD positions</h2>
          <div class="formfoot" style="margin-top:0">
            <div class="hint" style="margin:0"><b>1.</b> Set the start-of-day positions once: import the broker's CSV or screenshot, or take the positions now. They stay fixed for the day and are also added to <b>Positions</b>.<br><b>2.</b> Then make every change in <b>Positions</b> (add, change lots, remove): the delta change is worked out from there.</div>
            <label class="drop" id="bodImpDrop" title="A positions CSV or screenshot from the start of the day. It's read in your browser: nothing is uploaded. You check what was read before it's used.">
              <input type="file" id="bodImpFile" accept=".csv,.txt,text/csv,text/plain,image/*">
              <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><path d="M12 16V4M6 10l6-6 6 6M4 20h16"/></svg>
              <b>Import BOD CSV or screenshot</b></label></div>
          <div class="toolbar" style="margin:8px 0 0;gap:8px"><button class="ghost" id="bodFromPos" style="font-size:13px" title="The positions switched on now become the BOD positions of their underlyings">BOD = positions now</button><button class="ghost" id="bodClear" style="font-size:13px" title="Forget today's BOD positions">Clear BOD</button></div>
          <div id="bodImpStatus" class="hint"></div>
          <div id="bodImpReview"></div>
        </div>
        <div class="card" id="result"></div>
      </div>
    </div>`;

  wireBasis();
  let qMode = sfGet("mode") === "delta" ? "delta" : "margin";
  const qSave = () => {
    if (qMode === "delta") sfSet("damt", $("#qAmt").value);
    else try { localStorage.setItem(`span-shortfall-${EX}`, $("#qAmt").value); } catch {}
  };
  const drawQuick = () => {
    const d = qMode === "delta";
    document.querySelectorAll("#qMode button").forEach((x) => { x.classList.toggle("on", x.dataset.m === qMode); x.setAttribute("aria-pressed", x.dataset.m === qMode); });
    $("#qTitle").textContent = d ? "Reduce delta?" : "Margin shortfall?";
    $("#qSym").hidden = !d;
    $("#bodImpCard").hidden = !d;
    if (!d && $("#glance")) $("#glance").hidden = true;
    $("#bodFromPos").onclick = () => {
      const v = bodPositions(), on = S.positions.filter((p) => !p.off);
      for (const u of new Set(on.map((p) => p.u))) v.syms[u] = Object.fromEntries(on.filter((p) => p.u === u).map((p) => [posKey(p), p.qty]));
      saveBodPositions(v);
      $("#bodImpStatus").innerHTML = on.length ? `BOD positions set from Positions: ${[...new Set(on.map((p) => esc(p.u)))].join(", ")}.` : "No positions switched on.";
      renderPositions();
    };
    $("#bodClear").onclick = () => { saveBodPositions({ ...bodPositions(), syms: {} }); $("#bodImpStatus").innerHTML = "BOD positions cleared."; renderPositions(); };
    $("#qAmt").placeholder = d ? "Net delta to reduce, e.g. 500" : "Paste or type the shortfall, e.g. 2,50,000";
    $("#qAmt").setAttribute("aria-label", d ? "Net delta to reduce, in units" : "Margin shortfall in rupees");
    $("#qHint").textContent = d ? "Finds which positions in that underlying to cut to bring its net delta back to its BOD delta, or to zero, nearest expiry and OTM shorts first."
      : "Finds which positions to cut to free that amount, nearest expiry and OTM shorts first.";
    try { $("#qAmt").value = d ? sfGet("damt") : localStorage.getItem(`span-shortfall-${EX}`) || ""; } catch {}
  };
  document.querySelectorAll("#qMode button").forEach((x) => (x.onclick = () => { qSave(); qMode = x.dataset.m; sfSet("mode", qMode); drawQuick(); renderPositions(); }));
  $("#qSym").onchange = (e) => { sfSet("dsym", e.target.value); if (deltaView()) renderPositions(); };
  drawQuick();
  const goShortfall = () => {
    qSave();
    if (qMode === "delta") sfSet("dsym", $("#qSym").value);
    location.hash = "#/shortfall";
  };
  $("#qGo").onclick = goShortfall;
  $("#qAmt").addEventListener("keydown", (e) => { if (e.key === "Enter") goShortfall(); });

  let side = 1;
  const fU = $("#fU"), fKind = $("#fKind"), fPe = $("#fPe"), fK = $("#fK"), fQty = $("#fQty");

  async function refreshForm(keepPe) {
    const sym = fU.value.trim().toUpperCase();
    $("#fAdd").disabled = true;
    if (!unders.some((u) => u.sym === sym)) {
      fPe.replaceChildren();
      fK.replaceChildren();
      $("#fInfo").textContent = unders.length ? "Pick an underlying from the list." : "No current contracts for this expiry.";
      return;
    }
    calculatorSymbol = sym;
    const c = await contracts(sym);
    const kind = fKind.value;
    // options on futures (MCX) expire days before their future: the expiry filter also matches them by that future
    const opts = c.options.filter((o) => o.o === kind);
    const exps = [...new Set(kind === "F" ? c.futures.map((f) => f.pe).filter(matchesExpiry)
      : opts.filter((o) => matchesExpiry(o.pe) || (o.upe && matchesExpiry(o.upe))).map((o) => o.pe))].sort();
    $("#fAdd").disabled = !exps.length;
    const prevPe = keepPe ? fPe.value : null;
    fPe.innerHTML = exps.map((pe) => `<option value="${pe}">${pe2date(pe)}${isBse(sym, pe) ? " · BSE" : ""}</option>`).join("");
    if (prevPe && exps.includes(prevPe)) fPe.value = prevPe;
    fK.disabled = kind === "F";
    if (kind === "F") fK.innerHTML = "<option>–</option>";
    else {
      const os = c.options.filter((o) => o.pe === fPe.value && o.o === kind), ks = [...new Set(os.map((o) => o.k))].sort((a, b) => a - b);
      // at the money against the option's own underlying: MCX options are on a future (not the physical spot)
      const ref = os.length ? underlyingPrice(c, os[0]) : c.spot;
      const atm = ks.reduce((b, k) => (Math.abs(k - ref) < Math.abs(b - ref) ? k : b), ks[0]);
      fK.innerHTML = ks.map((k) => `<option value="${k}" ${k === atm ? "selected" : ""}>${strk(k)}</option>`).join("");
    }
    if (exps.length) updateInfo();
    else if (kind !== "F" && opts.length) {
      const all = [...new Set(opts.map((o) => o.pe))].sort();
      $("#fInfo").textContent = `No ${sym} options expire on ${pe2date(selectedExpiry)}. Its options expire on ${all.slice(0, 4).map(pe2date).join(", ")}${all.length > 4 ? "…" : ""}: set the Expiry filter to All expiries to see them.`;
    } else $("#fInfo").textContent = "No contracts of this type for the selected expiry.";
  }
  function updateInfo() {
    const sym = fU.value.trim().toUpperCase();
    const c = S.contracts[sym];
    if (!c || !fPe.value) return;
    const lot = lotFor(sym, fPe.value);
    $("#fQtyL").textContent = lot ? `Lots (${lot}/lot)` : "Quantity (units)";
    const pos = { kind: fKind.value, pe: fPe.value, k: fK.value };
    const ct = pos.kind === "F" ? c.futures.find((f) => f.pe === pos.pe)
      : c.options.find((o) => o.pe === pos.pe && o.o === pos.kind && o.k === Number(pos.k));
    // MCX: options are on a future of a given expiry; show that future's price rather than the physical spot
    const und = MCX ? (pos.kind === "F" ? "" : ct?.upe ? ` · ${pe2date(ct.upe)} future ${num(underlyingPrice(c, ct))}` : "") : ` · spot ${num(c.spot)}`;
    $("#fInfo").innerHTML = ct ? `Price <b>${num(ct.p)}</b> · delta ${num(ct.d, 2)}${ct.v ? ` · IV ${num(ct.v * 100, 1)}%` : ""}${und}${banInfo(sym, pos, ct)}` : "";
  }

  function banInfo(sym, pos, ct) {
    const b = banOf(sym), was = b?.deltas[banKey(pos.kind, pos.pe, pos.k)]?.[0];
    return b ? `<br>${banTag(sym)} ${banSince(b)}${was != null && pos.kind !== "F" ? ` · delta ${dTxt(was)} before the ban, ${dTxt(ct.d)} now ${deltaChg(ct.d, was)}` : ""}` : "";
  }

  let curSym = fU.value.trim().toUpperCase();
  fU.addEventListener("change", () => {
    const sym = fU.value.trim().toUpperCase();
    if (sym === curSym) return; // same underlying: keep the chosen expiry and strike
    curSym = sym;
    refreshForm(false);
  });
  fKind.addEventListener("change", () => refreshForm(true));
  document.querySelectorAll("#fKindSeg button").forEach((b) => (b.onclick = () => {
    document.querySelectorAll("#fKindSeg button").forEach((x) => x.classList.toggle("on", x === b));
    fKind.value = b.dataset.k;
    fKind.dispatchEvent(new Event("change"));
  }));
  fPe.addEventListener("change", () => refreshForm(true));
  fK.addEventListener("change", updateInfo);
  $("#fBuy").onclick = () => { side = 1; $("#fBuy").className = "on buy"; $("#fSell").className = ""; };
  $("#fSell").onclick = () => { side = -1; $("#fSell").className = "on sell"; $("#fBuy").className = ""; };
  $("#fAdd").onclick = () => {
    const sym = fU.value.trim().toUpperCase();
    if (!S.contracts[sym] || !fPe.value) return;
    const n = Math.max(1, Math.round(Number(fQty.value) || 1));
    const lot = lotFor(sym, fPe.value) || 1;
    S.positions = mergePositions([...S.positions, { u: sym, kind: fKind.value, pe: fPe.value,
      k: fKind.value === "F" ? null : Number(fK.value), qty: side * n * lot, lots: n, lot }]);
    savePositions();
    renderPositions();
  };
  $("#clearAll").onclick = () => { S.positions = []; savePositions(); renderPositions(); };
  setupImport();
  await refreshForm(false);
  await renderPositions();
}

// ------------------------------------------------------------------ upload positions (CSV / screenshot)
function setupImport() {
  for (const [file, dropId, bod] of [["#impFile", "#impDrop", false], ["#bodImpFile", "#bodImpDrop", true]]) {
    const input = $(file), drop = $(dropId);
    if (!input) continue;
    input.onchange = () => input.files[0] && importFile(input.files[0], bod).finally(() => (input.value = ""));
    drop.ondragover = (e) => { e.preventDefault(); drop.classList.add("over"); };
    drop.ondragleave = () => drop.classList.remove("over");
    drop.ondrop = (e) => { e.preventDefault(); drop.classList.remove("over"); const f = e.dataTransfer.files[0]; if (f) importFile(f, bod); };
  }
  document.onpaste = (e) => {
    if (!$("#impCard")) return; // only on the calculator page
    const f = [...(e.clipboardData?.files || [])].find((x) => x.type.startsWith("image/"));
    if (f) { e.preventDefault(); importFile(f); }
  };
}

// a fade at a scrolling table's right edge while more columns are off-screen
function edgeFade(box) {
  if (!box) return;
  const upd = () => box.classList.toggle("more", box.scrollLeft + box.clientWidth < box.scrollWidth - 2);
  box.onscroll = upd;
  addEventListener("resize", upd);
  upd();
}

// where the import being read shows its progress and review, and what it fills: positions or BOD positions
let IMP = { bod: false, status: "#impStatus", review: "#impReview" };
function impStatus(html) { const el = $(IMP.status); if (el) el.innerHTML = html; }

async function importFile(file, bod = false) {
  // one review at a time: its table and buttons have fixed ids
  for (const id of ["#impReview", "#bodImpReview", "#impStatus", "#bodImpStatus"]) { const el = $(id); if (el) el.innerHTML = ""; }
  IMP = bod ? { bod: true, status: "#bodImpStatus", review: "#bodImpReview" } : { bod: false, status: "#impStatus", review: "#impReview" };
  const syms = S.meta.underlyings.map((u) => u.sym);
  try {
    let res;
    if (file.type.startsWith("image/") || /\.(png|jpe?g|webp|gif|bmp)$/i.test(file.name)) {
      const lines = await ocrImage(file);
      res = { candidates: candidatesFromText(lines, syms) };
      if (!res.candidates.length) {
        impStatus(`Couldn't find any F&amp;O contracts in the screenshot. A sharper crop of just the positions list
          usually helps, or use your broker's CSV export.`);
        return;
      }
    } else {
      if (file.size > 2e6) { impStatus("That file is too large for a positions list (over 2 MB)."); return; }
      const text = await file.text();
      res = candidatesFromCSV(text, syms);
      if (res.error) { // not a table we know: try it as plain lines of contracts
        const alt = candidatesFromText(text.split(/\r?\n/), syms);
        if (!alt.length) { impStatus(esc(res.error)); return; }
        res = { candidates: alt };
      }
    }
    await showReview(res.candidates, file.name);
  } catch (e) {
    impStatus(`Couldn't read that file: ${esc(e.message || e)}`);
  }
}

// Tesseract.js is served from this site (vendor/tesseract), loaded only when a screenshot is uploaded.
function loadScript(src) {
  return new Promise((ok, fail) => {
    if ([...document.scripts].some((s) => s.src.endsWith(src))) return ok();
    const s = document.createElement("script");
    s.src = src; s.onload = ok; s.onerror = () => fail(new Error("couldn't load the text-recognition engine"));
    document.head.appendChild(s);
  });
}

// Upscale small screenshots, make them grey, and turn dark-mode screenshots into dark-on-light text.
async function prepImage(file) {
  const img = await createImageBitmap(file);
  const scale = img.width < 1400 ? Math.min(3, 2000 / img.width) : 1;
  const cv = document.createElement("canvas");
  cv.width = Math.round(img.width * scale); cv.height = Math.round(img.height * scale);
  const g = cv.getContext("2d", { willReadFrequently: true });
  g.imageSmoothingQuality = "high";
  g.drawImage(img, 0, 0, cv.width, cv.height);
  const d = g.getImageData(0, 0, cv.width, cv.height), px = d.data;
  let sum = 0;
  for (let i = 0; i < px.length; i += 4) sum += (px[i] * 0.299 + px[i + 1] * 0.587 + px[i + 2] * 0.114);
  const dark = sum / (px.length / 4) < 120;
  const grey = new Uint8ClampedArray(px.length / 4), hist = new Array(256).fill(0);
  for (let i = 0, j = 0; i < px.length; i += 4, j++) {
    // max of the channels (not plain luminance) keeps coloured text, like red "-500", strong against the background
    let y = dark ? Math.max(px[i], px[i + 1], px[i + 2]) : Math.min(px[i], px[i + 1], px[i + 2]);
    if (dark) y = 255 - y;
    grey[j] = y; hist[y]++;
  }
  // Otsu's threshold: pure black text on white makes thin marks like minus signs much easier to read
  const n = grey.length;
  let sumAll = 0; for (let t = 0; t < 256; t++) sumAll += t * hist[t];
  let wB = 0, sumB = 0, best = 0, thr = 128;
  for (let t = 0; t < 256; t++) {
    wB += hist[t]; if (!wB) continue;
    const wF = n - wB; if (!wF) break;
    sumB += t * hist[t];
    const between = wB * wF * (sumB / wB - (sumAll - sumB) / wF) ** 2;
    if (between > best) { best = between; thr = t; }
  }
  for (let i = 0, j = 0; i < px.length; i += 4, j++) px[i] = px[i + 1] = px[i + 2] = grey[j] > thr ? 255 : 0;
  g.putImageData(d, 0, 0);
  return cv;
}

async function ocrImage(file) {
  impStatus("Loading the text-recognition engine (about 7 MB, first time only)…");
  await loadScript("vendor/tesseract/tesseract.min.js");
  const base = new URL("vendor/tesseract/", location.href).href;
  const worker = await window.Tesseract.createWorker("eng", 1, {
    workerPath: base + "worker.min.js", corePath: base + "core", langPath: base + "lang",
    workerBlobURL: false, // no blob: workers, so the security policy can stay strict
    logger: (m) => m.status === "recognizing text" && impStatus(`Reading the screenshot… ${Math.round(m.progress * 100)}%`),
  });
  try {
    await worker.setParameters({ tessedit_pageseg_mode: "6", preserve_interword_spaces: "1" });
    impStatus("Reading the screenshot…");
    const { data } = await worker.recognize(await prepImage(file));
    return data.text.split("\n");
  } finally {
    await worker.terminate();
  }
}

// Match what was read to contracts in today's SPAN file, then let the user check it.
async function showReview(cands, fileName) {
  const known = new Set(S.meta.underlyings.map((u) => u.sym));
  await Promise.all([...new Set(cands.filter((c) => known.has(c.u)).map((c) => c.u))].map(contracts));
  const today = S.meta.latest.date.replaceAll("-", "");
  const rows = cands.map((c) => {
    if (c.error || !known.has(c.u)) return { ...c, ok: false, why: c.error || "Underlying not in the SPAN file" };
    const ct = S.contracts[c.u];
    const all = c.kind === "F" ? ct.futures.map((f) => f.pe) : [...new Set(ct.options.map((o) => o.pe))].sort();
    // the SPAN file has BSE contracts too: brokers' NFO positions are NSE ones, so prefer those
    const nse = all.filter((pe) => !isBse(c.u, pe));
    const pe = resolveExpiry(c, nse.length ? nse : all, today);
    if (!pe) return { ...c, ok: false, why: "Expiry not in today's SPAN file (expired?)" };
    if (c.kind !== "F" && !ct.options.some((o) => o.pe === pe && o.o === c.kind && o.k === c.k)) {
      return { ...c, pe, ok: false, why: `Strike ${strk(c.k)} not in the SPAN file` };
    }
    return { ...c, pe, lot: lotFor(c.u, pe) || 1, ok: true };
  });
  const good = rows.filter((r) => r.ok);
  // a file with a start-of-day (overnight) quantity as well as the current one sets both: positions and BOD lots
  const two = good.some((r) => r.bodQty !== undefined);
  for (const r of good) { // editable state: two = signed quantities (minus = sold), else size + side
    if (two) { r.q = r.qty ?? 0; r.b = r.bodQty ?? 0; r.on = !!(r.q || r.b); }
    else { r.n = r.qty ? Math.abs(r.qty) : 0; r.side = r.qty < 0 ? -1 : 1; r.on = !!r.qty; }
  }
  // quantities from brokers are usually in units; if they don't fit whole lots, they're probably lots
  const qs = good.flatMap((r) => [[r, r.qty], [r, r.bodQty]]).filter(([, q]) => q);
  let inLots = rows.some((r) => r.qtyIsLots) ||
    (qs.length > 0 && qs.every(([r, q]) => r.lot > 1 && q % r.lot !== 0 && Math.abs(q) < r.lot));
  const label = (r) => `${esc(r.u)} ${pe2date(r.pe)} ${r.kind === "F" ? "FUT" : strk(r.k) + (r.kind === "C" ? " CE" : " PE")}`;
  const bod = IMP.bod, review = $(IMP.review);
  impStatus(`Read <b>${rows.length}</b> row${rows.length === 1 ? "" : "s"} from ${esc(fileName)}: ${good.length} matched${
    two ? `, with <b>${bod ? "overnight" : "overnight (BOD) and open (now)"}</b> quantities` : ""}.
    Check the quantities, especially from screenshots, then ${bod ? "use them as BOD positions" : "add them"}.`);
  review.innerHTML = `
    <div class="toolbar" style="margin:10px 0 6px;font-size:13px">
      <span class="muted">Quantities are in</span>
      <div class="chips"><button id="impUnits">units</button><button id="impLots">lots</button></div>
      ${two ? '<span class="muted">· minus = sold</span>' : ""}
    </div>
    <div class="scroll"><table id="impT"></table></div>
    <div class="toolbar" style="margin-top:10px">
      ${bod ? '<button class="primary" id="impBod" title="For each underlying in the file, its BOD lots become these (other contracts of it: 0). Underlyings not in the file keep theirs.">Use as BOD positions</button>'
        : two ? '<button class="primary" id="impAdd" title="Open quantities are added to Positions; overnight quantities become the BOD lots of each underlying in the file">Add to positions + set BOD</button><button id="impReplace">Replace positions + set BOD</button>'
        : '<button class="primary" id="impAdd">Add to positions</button><button id="impReplace">Replace my positions</button>'}
      <button class="ghost" id="impCancel" style="font-size:14px">Cancel</button>
    </div>`;

  // a quantity must be a whole number of lots: in units a multiple of the lot size, in lots a whole number
  const whole = (r, v) => !v || (inLots ? Number.isInteger(v) : r.lot <= 1 || v % r.lot === 0);
  const check = (r) => {
    if (two) {
      if (!r.q && !r.b) return '<span class="up">both quantities 0</span>';
      return whole(r, r.b) && whole(r, r.q) ? "ok" : `<span class="up">not a whole number of lots (lot ${r.lot})</span>`;
    }
    return !r.n ? '<span class="up">quantity not found: enter it</span>'
      : !whole(r, r.n) ? `<span class="up">not a whole number of lots (lot ${r.lot})</span>` : "ok";
  };
  const draw = () => {
    $("#impUnits").className = inLots ? "" : "on";
    $("#impLots").className = inLots ? "on" : "";
    const u = inLots ? "lots" : "units", step = inLots ? 1 : "any";
    $("#impT").innerHTML = (two
      ? `<tr><th></th><th>Contract</th><th class="num">BOD (overnight)<br>${u}</th><th class="num">Now (open)<br>${u}</th><th>Check</th></tr>`
      : `<tr><th></th><th>Contract</th><th>Side</th><th class="num">Qty (${u})</th><th>Check</th></tr>`) +
      rows.map((r, i) => r.ok ? `<tr>
          <td><input type="checkbox" data-i="${i}" class="impOn" ${r.on ? "checked" : ""}></td>
          <td>${label(r)} <span class="muted" style="font-size:12px">lot ${r.lot}</span></td>
          ${two ? `<td class="num"><input type="number" data-i="${i}" class="impB" step="${step}" style="width:90px" value="${r.b}"></td>
          <td class="num"><input type="number" data-i="${i}" class="impQ" step="${step}" style="width:90px" value="${r.q}"></td>`
          : `<td><select data-i="${i}" class="impSide"><option value="1" ${r.side > 0 ? "selected" : ""}>Buy</option>
            <option value="-1" ${r.side < 0 ? "selected" : ""}>Sell</option></select></td>
          <td class="num"><input type="number" min="1" step="${step}" data-i="${i}" class="impQty" style="width:90px" value="${r.n || ""}"></td>`}
          <td class="muted" style="font-size:12px">${check(r)}</td></tr>`
        : `<tr><td></td><td colspan="3"><span class="muted">${esc(String(r.raw).slice(0, 90))}</span></td>
          <td style="font-size:12px"><span class="up">${esc(r.why)}</span></td></tr>`).join("");
  };
  // says what the numbers are in (the file's own unit); they aren't converted
  const convert = (toLots) => { sync(); inLots = toLots; draw(); };
  draw();
  // typing a quantity ticks the row and refreshes its check
  $("#impT").oninput = (e) => {
    if (!/\bimp(Qty|Q|B)\b/.test(e.target.className)) return;
    sync();
    const r = rows[+e.target.dataset.i], tr = e.target.closest("tr");
    r.on = two ? !!(r.q || r.b) : r.n > 0;
    tr.querySelector(".impOn").checked = r.on;
    tr.lastElementChild.innerHTML = check(r);
  };
  const sync = () => $("#impT").querySelectorAll("[data-i]").forEach((el) => {
    const r = rows[+el.dataset.i];
    if (el.classList.contains("impQty")) r.n = Number(el.value) || 0;
    if (el.classList.contains("impQ")) r.q = Number(el.value) || 0;
    if (el.classList.contains("impB")) r.b = Number(el.value) || 0;
    if (el.classList.contains("impSide")) r.side = +el.value;
    if (el.classList.contains("impOn")) r.on = el.checked;
  });
  const ticked = () => { sync(); return rows.filter((r) => r.ok && r.on); };
  // refuses (with a message) when a ticked row isn't a whole number of lots
  const lotsOk = (list) => {
    const bad = list.filter((r) => check(r) !== "ok" && !(two ? false : !r.n));
    if (!bad.length) return true;
    impStatus(`<span class="up">Not a whole number of lots:</span> ${bad.map((r) => `${label(r)} (lot ${r.lot})`).join(", ")}.
      ${inLots ? "Lots must be whole numbers." : "Units must be a multiple of the lot size."} Fix ${bad.length === 1 ? "it" : "them"} or untick ${bad.length === 1 ? "it" : "them"}.`);
    return false;
  };
  const pos = (r, signed) => {
    const units = Math.round(inLots ? signed * r.lot : signed);
    return { u: r.u, kind: r.kind, pe: r.pe, k: r.kind === "F" ? null : r.k, qty: units, lots: Math.abs(units) / r.lot, lot: r.lot };
  };
  const toPositions = (list) => list.filter((r) => (two ? r.q : r.n > 0)).map((r) => pos(r, two ? r.q : r.side * r.n));
  // BOD lots of every underlying in the list: its rows' BOD (overnight) quantity, or the quantity in single mode
  const setBod = (list) => {
    const v = bodPositions(), syms = [...new Set(list.map((r) => r.u))];
    for (const sym of syms) v.syms[sym] = {};
    for (const r of list) {
      const p = pos(r, two ? r.b : r.side * r.n);
      if (p.qty) v.syms[p.u][posKey(p)] = (v.syms[p.u][posKey(p)] || 0) + p.qty;
    }
    saveBodPositions(v);
    if (!syms.includes(sfGet("dsym"))) sfSet("dsym", syms[0]);
    return syms;
  };
  const commit = (replace) => {
    const list = ticked();
    if (!lotsOk(list)) return;
    const add = toPositions(list);
    if (!add.length && !two) { impStatus("Nothing selected to add. Tick the rows and fill in any missing quantities."); return; }
    S.positions = mergePositions(replace ? add : S.positions.concat(add));
    savePositions();
    const syms = two ? setBod(list) : [];
    review.innerHTML = "";
    impStatus(`Added ${add.length} position${add.length === 1 ? "" : "s"}${replace ? ", replacing the previous ones" : ""}${
      syms.length ? `, and set the BOD lots of ${syms.map(esc).join(", ")} from the overnight quantities` : ""}.`);
    renderPositions();
  };
  const commitBod = () => {
    const list = ticked().filter((r) => (two ? true : r.n > 0));
    if (!list.length) { impStatus("Nothing selected. Tick the rows and fill in any missing quantities."); return; }
    if (!lotsOk(list)) return;
    const syms = setBod(list);
    // the day starts from these: any of them not in Positions yet is added there, so changes are made in one place
    const have = new Set(S.positions.map(posKey));
    const add = toPositions(list.map((r) => (two ? { ...r, q: r.b } : r))).filter((p) => p.qty && !have.has(posKey(p)));
    if (add.length) { S.positions = mergePositions(S.positions.concat(add)); savePositions(); }
    review.innerHTML = "";
    impStatus(`BOD positions set for ${syms.map(esc).join(", ")}: ${list.length} contract${list.length === 1 ? "" : "s"}${add.length ? `. ${add.length} added to Positions: change them there` : ""}.`);
    renderPositions();
  };
  $("#impUnits").onclick = () => convert(false);
  $("#impLots").onclick = () => convert(true);
  if (bod) $("#impBod").onclick = commitBod;
  else { $("#impAdd").onclick = () => commit(false); $("#impReplace").onclick = () => commit(true); }
  $("#impCancel").onclick = () => { review.innerHTML = ""; impStatus(""); };
}

async function renderPositions() {
  const t = $("#posTable");
  if (!t) return;
  if (!S.positions.length) {
    t.innerHTML = `<tr><td class="empty">No positions yet. Add one above. ${MCX ? "Try a short GOLD future, then add a long GOLD call and watch the margin drop." : "Try a short NIFTY straddle, then add a long put and watch the margin drop."}</td></tr>`;
    fillDeltaSyms($("#qSym"));
    if (deltaView() && Object.keys(bodPositions().syms).length) return renderDeltaView(); // only BOD positions so far
    $("#result").innerHTML = `<div class="muted">${deltaView() ? "Net delta" : "Margin"} appears here.</div>`;
    return;
  }
  await Promise.all([...new Set(S.positions.map((p) => p.u))].map(contracts));
  if ($("#qSym")) fillDeltaSyms($("#qSym"));
  const label = posLabel;
  const cfg = marginCfg();
  // Ticked positions count towards the margin; unticked ones (p.off) stay in the list for what-if checks.
  const active = S.positions.filter((p) => !p.off);
  const marginOf = (list) => (list.length ? need(portfolioMargin(S.contracts, list, cfg)) : 0);
  const r = portfolioMargin(S.contracts, active, cfg);
  // what ticking or unticking each row would do to the total: removing a hedge leg can raise it
  const req = need(r);
  const delta = S.positions.map((p) => (p.off ? marginOf([...active, p]) : marginOf(active.filter((x) => x !== p))) - req);
  const change = (d, verb) => `<span title="Margin required ${Math.abs(d) < 0.5 ? "doesn't change" : `${d > 0 ? "rises" : "falls"} by ${inr(Math.abs(d))}`} if this position is ${verb}">${
    Math.abs(d) < 0.5 ? '<span class="muted">no change</span>' : `<span class="${d > 0 ? "up" : "down"}">${d > 0 ? "▲ +" : "▼ −"}${inr(Math.abs(d))}</span>`}</span>`;
  $("#posCount").textContent = `· ${S.positions.length}`;
  t.innerHTML = `<tr><th title="Positions switched on count towards the margin"><input type="checkbox" class="switch" role="switch" id="posAll" aria-label="Include all positions"${active.length === S.positions.length ? " checked" : ""}></th>
      <th>Contract</th><th class="num">Lots</th><th class="num">Price</th><th class="num" title="Delta per unit, from the SPAN file (a future is 1). Below it: quantity × delta">Delta</th><th class="num" title="How the margin required changes if you switch that position on or off">${active.length < S.positions.length ? "Change" : "If removed"}</th><th></th></tr>` +
    S.positions.map((p, i) => {
      const ct = posContract(p);
      const q = Math.abs(p.qty);
      const was = banOf(p.u)?.deltas[banKey(p.kind, p.pe, p.k)]?.[0];
      return `<tr class="${p.off ? "off" : ""}"><td><input type="checkbox" class="switch inc" role="switch" data-i="${i}" aria-label="Include in margin"${p.off ? "" : " checked"}></td>
        <td class="ct"><span class="side ${p.qty > 0 ? "b" : "s"}" title="${p.qty > 0 ? "Buy" : "Sell"}">${p.qty > 0 ? "B" : "S"}</span>${label(p)}${banTag(p.u)}${ct ? "" : ' <span class="up">(expired / not in file)</span>'}</td>
        <td class="num nowrap"><input type="number" class="lotin" data-i="${i}" min="1" step="1" value="${p.lot > 1 ? p.lots : q}" aria-label="${p.lot > 1 ? "Lots" : "Quantity"}" title="${p.lot > 1 ? "Lots: type a new number" : "Quantity: type a new number"}">${p.lot > 1 ? `<span class="lotsz"> ×${p.lot}</span>` : ""}</td>
        <td class="num">${ct ? num(ct.p) : "–"}</td>
        <td class="num">${ct ? `${num(ct.d, 2)}${was != null && p.kind !== "F" ? `<div title="Delta per unit: ${dTxt(was)} before the F&amp;O ban, ${dTxt(ct.d)} now">${deltaChg(ct.d, was)}</div>` : ""}<div class="posd" title="Quantity × delta">${units(p.qty * ct.d)}</div>` : "–"}</td>
        <td class="num eff">${change(delta[i], p.off ? "switched on" : "switched off")}</td>
        <td><button class="x" data-i="${i}" title="Remove" aria-label="Remove"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><path d="M6 6l12 12M18 6L6 18"/></svg></button></td></tr>`;
    }).join("");
  const redraw = () => { S.prevTotal = req; savePositions(); renderPositions(); };
  t.querySelectorAll(".x").forEach((b) => (b.onclick = () => { S.positions.splice(+b.dataset.i, 1); redraw(); }));
  t.querySelectorAll(".inc").forEach((b) => (b.onchange = () => { S.positions[+b.dataset.i].off = !b.checked; redraw(); }));
  t.querySelectorAll(".lotin").forEach((b) => (b.onchange = () => {
    const p = S.positions[+b.dataset.i], n = Math.max(1, Math.round(Number(b.value) || 1));
    if (p.lot > 1) p.lots = n;
    p.qty = Math.sign(p.qty) * n * (p.lot > 1 ? p.lot : 1);
    redraw();
  }));
  $("#posAll").onchange = (e) => { S.positions.forEach((p) => (p.off = !e.target.checked)); redraw(); };
  // the total's change from the last tick, untick or removal
  const moved = S.prevTotal != null ? req - S.prevTotal : 0;
  S.prevTotal = null;

  if (deltaView()) return renderDeltaView();
  if (!active.length) {
    $("#result").innerHTML = `<div class="muted" style="font-size:13px">Margin required</div><div class="total">${inr(0)}</div>
      <p class="muted">No positions ticked. Tick a position to include it in the margin.</p>`;
    return;
  }
  // a spread's charge as a share of its far leg's price, for the label (NSE: 1.75% index, 2.2% stock)
  const legPriceOf = (u, x) => legPrice(S.contracts[u.underlying], [...x.legs].sort().at(-1));
  const solo = active.reduce((s, p) => s + need(portfolioMargin(S.contracts, [p], cfg)), 0);
  const benefit = solo - req;
  // MCX: margins MCX adds on top of SPAN and ELM (from its daily margin file), shown only when non-zero
  const OTHER = [["tender", "Tender margin"], ["additional", "Additional margin"], ["special", "Special margin"], ["delivery", "Delivery margin"]];
  const otherLines = (x, cls = "") => OTHER.filter(([k]) => x[k] > 0.005)
    .map(([k, label]) => `<div class="${cls}">${label}</div><div class="v ${cls}">${inr(x[k])}</div>`).join("");
  // net delta per underlying; for a stock in the F&O ban, its change since the ban began, highlighted
  const deltaLines = (sym) => {
    const list = active.filter((p) => p.u === sym);
    return `<div class="sub" title="Quantity × delta, added over all positions switched on in ${esc(sym)} (a future's delta is 1)">Net delta (units)</div><div class="v sub">${units(netDelta(list).now)}</div>${banBox(sym, list)}`;
  };
  const shown = new Set(); // an underlying expiring today has two blocks: show its delta once
  const rows = r.byUnderlying.map((u) => `
    <div class="kv" style="margin-top:18px"><div><b>${esc(u.underlying)}</b>${banTag(u.underlying)}${u.expiringToday ? ` <span class="muted" title="SEBI: on expiry day, contracts expiring that day get no margin benefit from positions in other expiries">· expiring today, no benefit from other expiries</span>` : ""}</div><div class="v"><b>${inr(u.total - u.premiumPaid)}</b></div>
      <div class="sub">Scan risk (worst of 16 scenarios)</div><div class="v sub">${inr(u.scan)}</div>
      <div class="sub" colspan="2" style="grid-column:span 2;padding-left:24px;font-size:12px">Worst case: ${SCENARIOS[u.worstScenario - 1]}</div>
      ${u.spread ? `<div class="sub">Calendar spread charge${MCX ? "" : ` (${u.spreadsUsed.map((x) => `${num(x.rate / legPriceOf(u, x) * 100, 2)}% of far month`).filter((v, i, a) => a.indexOf(v) === i).join(", ")})`}</div><div class="v sub">${inr(u.spread)}</div>` : ""}
      ${u.calendarFutures && u.calendarFutures.length ? `<div class="sub" style="grid-column:span 2;padding-left:24px;font-size:12px">Futures calendar spread: ${EXPO.toLowerCase()} on ⅓ of the far month (${u.calendarFutures.map((x) => `${pe2date(x.near).replace(/ \d{4}$/, "")} / ${pe2date(x.far).replace(/ \d{4}$/, "")}`).join(", ")}), none on the near month</div>` : ""}
      ${u.floorApplied ? `<div class="sub" title="MCX: an outright future pays at least the daily margin file's Initial Margin % of its value (bhavcopy close); here that is more than the SPAN scan">Initial margin % floor (above SPAN scan)</div><div class="v sub">${inr(u.initialMarginFloor)}</div>` : ""}
      ${u.premiumReceived ? `<div class="sub">Add short option value (SPAN)</div><div class="v sub">+${inr(u.premiumReceived)}</div>` : ""}
      ${u.longOptionValue ? `<div class="sub">Less long option value</div><div class="v sub">−${inr(u.longOptionValue)}</div>` : ""}
      <div class="sub">${EXPO} @ ${num(u.exposureRatePct, 2)}%</div><div class="v sub">${inr(u.exposure)}</div>
      ${otherLines(u, "sub")}
      ${u.premiumPaid ? `<div class="sub muted">Premium on buys (paid, not in margin)</div><div class="v sub muted">${inr(u.premiumPaid)}</div>` : ""}
      ${shown.has(u.underlying) ? "" : (shown.add(u.underlying), deltaLines(u.underlying))}
    </div>`).join("");
  $("#result").innerHTML = `
    <div class="muted" style="font-size:13px">Margin required${active.length < S.positions.length ? ` · ${active.length} of ${S.positions.length} positions ticked` : ""}</div>
    <div class="total">${inr(req)}</div>
    ${req > 0.5 ? `<div class="split" aria-hidden="true"><span style="flex:${Math.max(r.span, 0)};background:var(--ink)"></span><span style="flex:${r.exposure};background:var(--exp-soft)"></span>${r.otherMargins > 0.5 ? `<span style="flex:${r.otherMargins};background:var(--dim)"></span>` : ""}</div>` : ""}
    ${Math.abs(moved) >= 0.5 ? `<div class="moved"><span class="${moved > 0 ? "up" : "down"}">${moved > 0 ? "▲ Up" : "▼ Down"} ${inr(Math.abs(moved))}</span> <span class="muted">from ${inr(req - moved)} before your last change</span></div>` : ""}
    <div class="kv">
      <div><i class="sw" style="background:var(--ink)"></i>${MCX ? "Initial margin (SPAN)" : "SPAN margin"}</div><div class="v">${inr(r.span)}</div>
      ${r.optionValueOffset > 0.5 ? `<div class="sub" title="NSE: total SPAN margin is the SPAN risk requirement less the net option value of the whole portfolio, so spare long option value in one underlying (its SPAN below zero) cuts the SPAN margin of the others, down to zero at most">Long option value used across underlyings</div><div class="v sub">−${inr(r.optionValueOffset)}</div>` : ""}
      <div><i class="sw" style="background:var(--exp-soft)"></i>${MCX ? "Extreme loss margin" : "Exposure margin"}</div><div class="v">${inr(r.exposure)}</div>
      ${MCX ? OTHER.map(([key, label]) => `<div>${label}</div><div class="v">${inr(r[key])}</div>`).join("") : otherLines(r)}
      <div class="muted" title="Bought options are paid for in full when bought, so their premium isn't blocked as margin">Premium on buys (paid already, not in margin)</div><div class="v muted">${inr(r.premiumPaid)}</div>
      <div class="muted">Premium receivable (sells, cash flow)</div><div class="v muted">${inr(r.premiumReceived)}</div>
    </div>
    ${benefit > 1 ? `<div class="benefit">Hedge benefit: <b>${inr(benefit)}</b> less than placing each leg on its own (${inr(solo)}).</div>` : ""}
    ${rows}
    <p class="hint" style="margin-top:18px">${MCX
      ? (S.meta.marginFile
        ? `Estimate from MCX's SPAN file, with ELM, tender, additional, special${S.meta.includeDelivery ? " and delivery" : ""} margins from MCX's daily margin file (<code>${esc(S.meta.marginFile)}</code>), at least its Initial Margin % on outright futures. These % margins are charged on ${(useBod() ? S.meta.bodBhavFile : S.meta.bhavFile) ? `closing prices in MCX's bhavcopy (<code>${esc(useBod() ? S.meta.bodBhavFile : S.meta.bhavFile)}</code>)` : "the SPAN file's prices (no bhavcopy loaded)"}. Not included: credits between related commodities (e.g. GOLD vs GOLDM). Brokers may add their own buffers.`
        : "Estimate from MCX's SPAN file. MCX's daily margin file wasn't loaded, so ELM is a flat rate and tender, additional, special and delivery margins are missing. Brokers may add their own buffers.")
      : `Estimate from NSE's SPAN file${S.meta.contractElmFile ? ", with each contract's ELM from NSE's contract-wise ELM file (higher for far out-of-the-money options and on expiry day)" : ""}. Brokers may add extra margin (peak-margin buffers, their own risk add-ons).`}</p>`;
}

// ------------------------------------------------------------------ calculator: delta view
// The Delta chip of the "Reduce delta?" card swaps the margin card for this. For each underlying it compares
// the start of the day (BOD positions × deltas in the day's begin-of-day SPAN file) with now (current
// positions × deltas in the latest file), and splits the change into what the deltas' moves did and what
// the day's trades did. BOD positions are the current ones until the user enters them (per underlying,
// kept for the day in this browser): useful for a stock in the F&O ban.
const deltaView = () => sfGet("mode") === "delta";
const BODPOS_KEY = `span-bod-positions-${EX}`;
const posKey = (p) => `${p.u}|${p.kind}|${p.pe}|${p.kind === "F" ? "" : Number(p.k)}`;
// {date, syms: {SYM: {contract key: quantity}}}; entries from an earlier day are dropped
function bodPositions() {
  let v = null;
  try { v = JSON.parse(localStorage.getItem(BODPOS_KEY) || "null"); } catch {}
  return v && v.date === S.meta.latest.date && v.syms ? v : { date: S.meta.latest.date, syms: {} };
}
const saveBodPositions = (v) => { try { localStorage.setItem(BODPOS_KEY, JSON.stringify(v)); } catch {} };

let deltaOthersOpen = false; // the folded "other underlyings" stay as the user left them across redraws
async function renderDeltaView() {
  const B = S.meta.bod, L = S.meta.latest, bp = bodPositions();
  // a contract held at BOD but since removed from the list still counts: rebuild it from its key
  const fromKey = (key) => { const [u, kind, pe, k] = key.split("|"); return { u, kind, pe, k: kind === "F" ? null : Number(k), qty: 0, off: true, lot: lotFor(u, pe) || 1 }; };
  const rowsOf = (sym) => {
    const list = S.positions.filter((p) => p.u === sym), have = new Set(list.map(posKey));
    return [...list, ...Object.keys(bp.syms[sym] || {}).filter((k) => !have.has(k)).map(fromKey)];
  };
  const syms = [...new Set([...S.positions.map((p) => p.u), ...Object.keys(bp.syms)])];
  // both files, whichever one the SPAN file switch shows. No BOD file: the latest is the day's first file.
  await Promise.all(syms.flatMap((sym) => [loadContracts(contractCache.latest, false, sym),
    B && loadContracts(contractCache.bod, true, sym)].filter(Boolean).map((x) => x.catch(() => null))));
  if (!deltaView() || !$("#result")) return; // switched back to Margin ₹ while loading
  const bodC = B ? contractCache.bod : contractCache.latest, latC = contractCache.latest;
  const lbl = (f) => `${esc(f.label || SNAP[f.snap] || f.snap)}${f.date !== L.date ? ` · ${iso2date(f.date)}` : ""}`;
  const pill = (x) => {
    if (x == null) return '<span class="muted">–</span>';
    x = Math.round(x) || 0;
    return x ? `<span class="dchg ${x > 0 ? "gain" : "loss"}">${x > 0 ? "▲ " : "▼ "}${units(x)}</span>` : `<span class="muted">0</span>`;
  };
  // one underlying's numbers: BOD and latest quantity and delta per row, the two net deltas and the split
  const calc = (sym) => {
    const set = bp.syms[sym];
    const rows = rowsOf(sym).map((p) => {
      const lq = p.off ? 0 : p.qty, bq = set ? (set[posKey(p)] ?? 0) : lq;
      return { p, bq, lq, db: posContract(p, bodC)?.d, dl: posContract(p, latC)?.d };
    });
    const sum = (f) => rows.reduce((t, r) => { const v = f(r); return t == null || v == null ? null : t + v; }, 0);
    const times = (q, d) => (q ? (d == null ? null : q * d) : 0);
    // whole units, so the change is exactly the difference of the two totals shown, and its parts add up to it
    const R = (x) => (x == null ? null : Math.round(x) || 0);
    const bod = R(sum((r) => times(r.bq, r.db))), lat = R(sum((r) => times(r.lq, r.dl)));
    const change = bod == null || lat == null ? null : lat - bod;
    // no trades gives exactly 0 here, so all of the change shows as the deltas' moves
    const trades = R(sum((r) => times(r.lq - r.bq, r.dl)));
    return { set, rows, bod, lat, change, trades, moves: change == null || trades == null ? null : change - trades };
  };
  const lotsOf = (r, q) => { const lot = r.p.lot || lotFor(r.p.u, r.p.pe) || 1; return { n: q / lot, lot }; };
  const rowChange = (r) => {
    const u = (q, d) => (q ? (d == null ? null : Math.round(q * d)) : 0), a = u(r.lq, r.dl), b = u(r.bq, r.db);
    return a == null || b == null ? null : a - b;
  };
  const fmtLots = (x) => `${x > 0 ? "+" : ""}${num(x, x % 1 ? 2 : 0)}`;
  const saved = sfGet("dsym"), pick = syms.includes(saved) ? saved : syms.find(banOf) || syms[0];
  // NSE's F&O ban penalty: FutEq open interest (quantity × delta) of the base position (BOD lots: the previous
  // day's end) and of the position now, both with the deltas of the day's 2 PM SPAN file. If it grew, or changed
  // sign, the violated quantity × the underlying's price is the violation value: 1% of it, at least ₹5,000 and at
  // most ₹1,00,000 per stock per day, plus 18% GST. Before the 2 PM file is out, the latest deltas stand in.
  const penaltyOf = (sym) => {
    const b = banOf(sym);
    if (!b) return null;
    const c = calc(sym), pm = b.pm2;
    // a contract missing from the 2 PM file (e.g. listed later) takes its latest delta; a future's is always 1
    const d2 = (p) => (p.kind === "F" ? 1 : (pm ? b.deltas[banKey(p.kind, p.pe, p.k)]?.[2] : null) ?? posContract(p, latC)?.d);
    const R = banCheck(c.rows.map((r) => ({ bq: r.bq, lq: r.lq, d: d2(r.p) })), (pm && pm.spot) || latC[sym]?.spot || 0);
    // the additions carry their row, for the box that lists them
    const row = (a) => ({ ...c.rows[a.i], ad: a.ad });
    const adds = R.adds.map(row), fresh = adds.filter((r, j) => R.fresh.includes(R.adds[j]));
    return { sym, c, pm, ...R, adds, fresh };
  };
  const penBox = (P) => {
    if (!P) return "";
    const src = P.pm ? `2 PM file (${esc(SNAP[P.pm.snap] || P.pm.snap)}${P.pm.created ? `, created ${P.pm.created.slice(8, 10)}:${P.pm.created.slice(10, 12)}` : ""})`
      : `<b>latest file</b>: today's 2 PM file isn't out yet, so this is an estimate`;
    if (P.missing) return `<div class="banbox"><b>F&amp;O ban penalty</b>: some contracts have no delta in the ${src}, so it can't be worked out.</div>`;
    const lotsTxt = (r, q) => { const lot = r.p.lot || lotFor(r.p.u, r.p.pe) || 1, n = q / lot; return `${n > 0 ? "+" : ""}${num(n, n % 1 ? 2 : 0)}`; };
    const freshTxt = P.fresh?.length ? `<div class="banbox on" style="margin:0 0 8px"><b>Contract added that increases delta</b> ${CRY}<div style="margin-top:4px">${P.adds.map((r) => `${posLabel(r.p).slice(esc(r.p.u).length + 1)}: ${lotsTxt(r, r.bq)} → <b>${lotsTxt(r, r.lq)}</b> lots, ${P.fresh.includes(r) ? "<b>" : ""}${units(Math.round(r.ad))}${P.fresh.includes(r) ? "</b>" : ""} delta`).join("<br>")}${P.adds.length > 1 ? `<br>Added today, together: <b>${units(P.addSum)}</b> delta` : ""}</div>
      <div class="muted" style="margin-top:4px">During the F&amp;O ban, contracts may be added only if together they reduce the delta (net ${units(P.base)} at BOD): e.g. with long calls, short calls can be added until the net delta reaches 0. Today's additions add delta the same way instead, so it's a ban violation even though other contracts were cut.${P.qty ? "" : " NSE's penalty below is worked out on the net FutEq, which didn't grow here."}</div></div>` : "";
    return `${freshTxt}<div class="banbox${P.qty ? " on" : ""}"><b>F&amp;O ban penalty</b> ${P.qty ? CRY : ""}
      <div class="kv" style="margin-top:6px">
        <div class="sub" title="BOD lots (the previous day's end-of-day position) × the deltas below">FutEq, base position</div><div class="v sub">${units(P.base)}</div>
        <div class="sub" title="Lots now × the same deltas">FutEq, position now</div><div class="v sub">${units(P.now)}</div>
        <div class="sub">Violated quantity${P.flip ? " (sign changed: all of it)" : P.qty ? " (increase)" : ""}</div><div class="v sub">${num(P.qty, 0)}</div>
        ${P.qty ? `<div class="sub">× ${esc(P.sym)} price</div><div class="v sub">${num(P.price)}</div>
        <div class="sub">Violation value</div><div class="v sub">${inr(P.value)}</div>
        <div class="sub" title="1% of the violation value, at least ₹5,000 and at most ₹1,00,000 per stock per day">Penalty: 1%, min ₹5,000, max ₹1,00,000</div><div class="v sub">${inr(P.pen)}</div>
        <div class="sub">GST 18%</div><div class="v sub">${inr(P.gst)}</div>` : ""}
        <div><b>Penalty + GST</b></div><div class="v"><b>${inr(P.total)}</b></div>
      </div>
      <div class="muted" style="margin-top:4px">${P.qty ? "" : P.traded ? "No violation: FutEq didn't grow or change sign. " : "No violation: positions haven't changed since the base position. "}Both positions use the deltas of the ${src}.${bp.syms[P.sym] ? "" : " <b>Enter the BOD lots</b> (yesterday's end-of-day position) for this to mean anything."}</div></div>`;
  };
  // delta breach: positions changed and a penalty is due (FutEq grew or changed sign since the base position,
  // at the 2 PM deltas). No change in positions: no breach, whatever the deltas did.
  const hit = (P) => !!P?.breach;
  const breach = (c, sym) => hit(penaltyOf(sym));
  const CRY = `<span class="warnfx" role="img" aria-label="Delta breach" title="Delta breach: F&amp;O ban penalty due (FutEq grew or changed sign since the base position)"><svg viewBox="0 0 24 22" aria-hidden="true"><path class="tri" d="M12 2.2 22.4 20H1.6Z"/><path class="bang" d="M12 8.3v5.6"/><circle class="dot" cx="12" cy="16.9" r="1.15"/></svg><b>WARNING</b></span>`;
  const closerBox = (c, sym) => {
    const closer = c.change == null ? null : Math.abs(c.lat) - Math.abs(c.bod);
    return closer == null ? "" : `<div class="banbox${closer > 0 ? " on" : ""}">${closer < 0 ? `<b>▼ Closer to zero by ${num(-closer, 0)}</b> than at BOD.` : closer > 0 ? `<b>▲ Further from zero by ${num(closer, 0)}</b> than at BOD.${banOf(sym) ? " In the F&amp;O ban, trades must bring the net delta closer to zero." : ""}` : "Same distance from zero as at BOD."}</div>`;
  };
  const splitKv = (c) => `
      <div><b>Change since BOD</b></div><div class="v">${pill(c.change)}</div>
      <div class="sub" title="BOD lots × (latest delta − BOD delta): what the market did to the delta you started with">from deltas moving</div><div class="v sub">${pill(c.moves)}</div>
      <div class="sub" title="(lots now − BOD lots) × latest delta: what today's trades added or took away">from today's trades</div><div class="v sub">${pill(c.trades)}</div>`;
  const many = syms.length > 1;
  const block = (sym) => {
    const c = calc(sym);
    return `<div class="kv" id="dsym-${esc(sym)}" style="margin-top:18px"><div><b>${esc(sym)}</b>${banTag(sym)}${breach(c, sym) ? ` ${CRY}` : ""}</div><div class="v"></div></div>
    <div class="scroll"><table class="compact dtab" style="font-size:13px"><tr><th>Contract</th>
      <th class="num" title="Lots held at the start of the day (minus = sold) and quantity × BOD delta">BOD lots</th><th class="num" title="Lots now, from Positions (minus = sold; a position switched off counts as 0) and quantity × latest delta">Now lots</th><th class="num" title="Now less BOD: position delta (units), and below it delta per unit">Change</th></tr>
    ${c.rows.map((r) => {
      const b = lotsOf(r, r.bq), l = lotsOf(r, r.lq), unit = (q, d) => (q ? (d == null ? "–" : units(q * d)) : "0");
      return `<tr><td class="ct" style="white-space:normal">${posLabel(r.p).slice(esc(r.p.u).length + 1)}<div class="posd">${b.lot > 1 ? `lot ${b.lot}` : "units"}${r.db != null && r.dl != null ? ` · Δ ${dTxt(r.db)} → ${dTxt(r.dl)}` : ""}</div></td>
        <td class="num">${fmtLots(Math.round(b.n))}<div class="posd">${unit(r.bq, r.db)}</div></td>
        <td class="num">${fmtLots(l.n)}<div class="posd">${unit(r.lq, r.dl)}</div></td>
        <td class="num">${pill(rowChange(r))}<div class="posd" title="Change in delta per unit">${r.dl == null || r.db == null ? "" : signed(r.dl - r.db, 4)}</div></td></tr>`;
    }).join("")}
    <tr><td><b>Net delta</b> <span class="muted">(units)</span></td><td class="num"><b>${c.bod == null ? "–" : units(c.bod)}</b></td><td class="num"><b>${c.lat == null ? "–" : units(c.lat)}</b></td><td class="num">${pill(c.change)}</td></tr></table></div>
    ${c.set ? "" : `<div class="hint" style="margin:6px 0 0">No BOD positions for ${esc(sym)}: BOD is taken as the positions now. Set them in <b>BOD positions</b> above.</div>`}
    ${many ? `<div class="kv" style="margin-top:8px">${splitKv(c)}${closerBox(c, sym)}</div>` : ""}
    ${penBox(penaltyOf(sym))}
    ${banBox(sym, S.positions.filter((p) => p.u === sym && !p.off))}`;
  };
  const penLine = (P) => (P && !P.missing ? `<b class="${P.qty ? "up" : "muted"}">${inr(P.total)}</b>` : '<span class="muted">–</span>');
  const fileLines = `
      <div title="${B ? esc(B.source) : "No separate begin-of-day file yet: the latest file is the day's first"}" class="sub">BOD · positions at start × ${B ? lbl(B) : lbl(L)} delta</div><div class="v sub"></div>
      <div title="${esc(L.source)}" class="sub">Now · positions now × ${lbl(L)} delta</div><div class="v sub"></div>`;
  let top;
  if (many) {
    // several underlyings: one line each, ban stocks first, and the day's total ban penalty
    // F&O ban stocks one line each; the rest as one line of their net deltas added up, so a long list stays short
    const order = [...syms].sort((a, b) => a.localeCompare(b)), banned = order.filter(banOf), rest = order.filter((u) => !banOf(u));
    const Ps = banned.map((u) => [u, calc(u), penaltyOf(u)]);
    const tot = Ps.reduce((t, [, , P]) => t + (P && !P.missing ? P.total : 0), 0), bans = Ps.length;
    const hits = Ps.filter(([, , P]) => hit(P)).length, est = Ps.some(([, , P]) => P && !P.pm);
    const add = (f) => rest.reduce((t, u) => { const v = f(calc(u)); return t == null || v == null ? null : t + v; }, 0);
    const oB = add((c) => c.bod), oN = add((c) => c.lat), oC = oB == null || oN == null ? null : oN - oB;
    top = `
    <div class="muted" style="font-size:13px">Net delta · ${syms.length} underlyings <span title="Quantity × delta, added over the positions switched on (a future's delta is 1)">(units)</span></div>
    ${bans ? `<div class="total">${inr(tot)}${hits ? ` ${CRY}` : ""}</div><div class="muted" style="font-size:13px;margin-top:-4px">Ban penalty + GST, ${bans} F&amp;O ban stock${bans > 1 ? "s" : ""}${hits ? ` · <b class="up">${hits} in breach</b>` : ""}${est ? ' · <span title="Today\'s 2 PM file isn\'t out yet: the latest deltas stand in">estimate</span>' : ""}</div>` : ""}
    <div class="scroll" style="margin-top:10px"><table class="compact dtab dsum" style="font-size:13px"><tr><th>Underlying</th><th class="num">BOD</th><th class="num">Now</th><th class="num">Change</th>${bans ? '<th class="num" title="F&amp;O ban penalty + 18% GST">Penalty</th>' : ""}</tr>
    ${Ps.map(([u, c, P]) => {
      const closer = c.change == null ? null : Math.abs(c.lat) - Math.abs(c.bod);
      return `<tr><td class="ct" style="white-space:normal"><a href="#dsym-${esc(u)}" class="dsymjump">${esc(u)}</a>${banTag(u)}<div class="posd">${P?.fresh?.length ? '<span class="up">contract adds delta</span> · ' : ""}${closer == null || !closer ? "same distance from zero" : closer < 0 ? `closer to zero by ${num(-closer, 0)}` : `<span class="${hit(P) ? "up" : ""}">further from zero by ${num(closer, 0)}</span>`}</div></td>
        <td class="num">${c.bod == null ? "–" : units(c.bod)}</td><td class="num"><b>${c.lat == null ? "–" : units(c.lat)}</b></td><td class="num">${pill(c.change)}</td>${bans ? `<td class="num">${penLine(P)}</td>` : ""}</tr>`;
    }).join("")}
    ${rest.length ? `<tr><td class="ct" style="white-space:normal"><a href="#dsym-others" class="dsymjump">${bans ? "Other underlyings" : "All underlyings"} (${rest.length})</a><div class="posd" title="${esc(rest.join(", "))}">not in the F&amp;O ban · net deltas added up</div></td>
        <td class="num">${oB == null ? "–" : units(oB)}</td><td class="num"><b>${oN == null ? "–" : units(oN)}</b></td><td class="num">${pill(oC)}</td>${bans ? '<td class="num"><span class="muted">–</span></td>' : ""}</tr>` : ""}</table></div>
    <div class="kv">${fileLines}</div>`;
  } else {
    const c = calc(pick), P = penaltyOf(pick);
    top = `
    <div class="muted" style="font-size:13px">Net delta now · ${esc(pick)} <span title="Quantity × delta, added over the positions switched on (a future's delta is 1)">(units)</span></div>
    <div class="total">${c.lat == null ? "–" : units(c.lat)}${breach(c, pick) ? ` ${CRY}` : ""}</div>
    <div class="kv">
      <div title="${B ? esc(B.source) : "No separate begin-of-day file yet: the latest file is the day's first"}">BOD · positions at start × ${B ? lbl(B) : lbl(L)} delta</div><div class="v">${c.bod == null ? "–" : units(c.bod)}</div>
      <div title="${esc(L.source)}">Now · positions now × ${lbl(L)} delta</div><div class="v">${c.lat == null ? "–" : units(c.lat)}</div>
      ${splitKv(c)}
      ${P && !P.missing ? `<div title="NSE F&amp;O ban penalty with 18% GST: details below the table"><b>Ban penalty + GST</b>${P.pm ? "" : ' <span class="muted">(estimate)</span>'}</div><div class="v"><b class="${P.qty ? "up" : "muted"}">${inr(P.total)}</b></div>` : ""}
      ${closerBox(c, pick)}
    </div>`;
  }
  $("#result").innerHTML = `${top}
    ${many ? (() => {
      const banned = syms.filter(banOf).sort(), rest = syms.filter((u) => !banOf(u)).sort();
      return banned.map(block).join("") + (rest.length ? `<details id="dsym-others" class="dothers" style="margin-top:18px"${deltaOthersOpen ? " open" : ""}><summary style="cursor:pointer"><b>${banned.length ? "Other underlyings" : "All underlyings"} (${rest.length})</b> <span class="muted">· not in the F&amp;O ban: ${esc(rest.join(", "))}</span></summary>${rest.map(block).join("")}</details>` : "");
    })() : [pick, ...syms.filter((u) => u !== pick)].map(block).join("")}
    <p class="hint" style="margin-top:18px">Deltas from ${XN} Clearing's SPAN files: the day's begin-of-day file${B ? ` (<code>${esc(B.source)}</code>)` : ""} and the latest (<code>${esc(L.source)}</code>). ${
      B ? "" : "No separate begin-of-day file yet: the latest file is the day's first, so deltas haven't moved. "}BOD positions are fixed for the day (kept in this browser for today only); lots now come from Positions: a contract removed or switched off there counts as closed (0 now). The SPAN file switch at the top doesn't change this view. Switch to <b>Margin ₹</b> to see the margin.</p>`;

  // one-glance bar: every F&O ban stock held, its state, BOD -> now and the penalty; tap to jump to it
  const gl = $("#glance");
  if (gl) {
    const bans = syms.filter(banOf).sort();
    gl.hidden = !bans.length;
    gl.innerHTML = bans.map((u) => {
      const c = calc(u), P = penaltyOf(u), set = !!bp.syms[u];
      const st = !set ? "nobod" : P?.missing ? "nobod" : hit(P) ? "bad" : "ok";
      const word = st === "bad" ? "Breach" : st === "ok" ? "OK" : P?.missing ? "No delta" : "Set BOD";
      const tip = st === "bad" ? (P.qty ? `FutEq ${P.flip ? "changed sign" : "grew"}: penalty ${inr(P.total)} with GST` : `contracts added today add ${units(P.addSum)} delta`)
        : st === "ok" ? "within the ban rules" : P?.missing ? "a contract has no delta" : "no BOD positions: set them to check this stock";
      return `<a href="#dsym-${esc(u)}" class="gchip ${st}" data-s="${esc(u)}" title="${esc(u)}: ${tip}">
        <span class="gdot" aria-hidden="true"></span><b>${esc(u)}</b><span class="gword">${word}</span>
        <span class="gnums">${c.bod == null || !set ? "" : `<span class="gbod">${units(c.bod)} → </span>`}<b>${c.lat == null ? "–" : units(c.lat)}</b></span>${P && !P.missing && P.total ? `<span class="gpen">${inr(P.total)}</span>` : ""}</a>`;
    }).join("");
    gl.querySelectorAll(".gchip").forEach((a) => (a.onclick = (e) => {
      e.preventDefault();
      sfSet("dsym", a.dataset.s);
      const t = document.getElementById(`dsym-${a.dataset.s}`);
      t?.scrollIntoView({ behavior: "smooth", block: "start" });
    }));
  }
  // plan cuts: for the picked stock, how much to reduce to get back to its BOD delta (cuts never go past zero)
  const qh = $("#qHint");
  if (qh) {
    const u = $("#qSym")?.value || pick, c = syms.includes(u) ? calc(u) : null, P = syms.includes(u) ? penaltyOf(u) : null;
    // FutEq further from zero than at BOD (or past zero): cut at least the difference, never past zero
    const need = !c || !bp.syms[u] || c.lat == null || c.bod == null ? 0
      : Math.max(Math.abs(c.lat) - Math.abs(c.bod), c.lat * c.bod < 0 ? Math.abs(c.lat) : 0);
    const amt = Math.min(Math.ceil(need), Math.ceil(Math.abs(c?.lat || 0)));
    // contracts added today that add delta: cutting other contracts doesn't clear that; cut them, or add reducing ones
    const fr = P?.fresh?.length ? `<div style="margin-top:6px"><span class="up"><b>Added today, together ${units(P.addSum)} delta:</b></span> cut ${P.fresh.map((r) => `<b>${posLabel(r.p).slice(esc(r.p.u).length + 1)}</b>`).join(", ")} in Positions, or add contracts that reduce delta by at least ${num(Math.abs(P.addSum), 0)}. Cutting other contracts doesn't clear this.</div>` : "";
    qh.innerHTML = (amt > 0
      ? `<b>${esc(u)}</b>: reduce by at least <b>${num(amt, 0)}</b> to get back to the BOD delta (${units(c.bod)}), and at most ${num(Math.abs(Math.round(c.lat)), 0)} (to zero). <button class="ghost" id="qUse" style="font-size:13px;padding:2px 8px">Use ${num(amt, 0)}</button>`
      : c && bp.syms[u] ? `<b>${esc(u)}</b> is within its BOD delta (${units(c.bod)}): ${fr ? "" : "cuts are optional, "}at most ${num(Math.abs(Math.round(c.lat || 0)), 0)} (to zero).`
      : "Finds which positions in that underlying to cut to bring its net delta back to its BOD delta, or to zero, nearest expiry and OTM shorts first.") + fr;
    const qu = $("#qUse");
    if (qu) qu.onclick = () => { $("#qAmt").value = String(amt); sfSet("damt", String(amt)); sfSet("dsym", u); };
  }

  const r = $("#result");
  r.querySelectorAll(".dsymjump").forEach((x) => (x.onclick = (e) => {
    e.preventDefault();
    const t = document.getElementById(x.getAttribute("href").slice(1)), d = t?.closest("details");
    if (d) d.open = true;
    t?.scrollIntoView({ behavior: "smooth", block: "start" });
  }));
  const dO = r.querySelector(".dothers");
  if (dO) dO.ontoggle = () => (deltaOthersOpen = dO.open);
}

// ------------------------------------------------------------------ shortfall: which positions to cut
// "2,50,000", "₹2.5L", "-250000.00", "1.2 cr" → rupees (a broker's shortfall may come with a minus sign)
function parseAmount(s) {
  const t = String(s || "").toLowerCase().replace(/[₹,\s]|rs\.?|inr/g, "");
  const m = t.match(/(\d*\.?\d+)(cr|crore|crores|l|lac|lacs|lakh|lakhs|k)?/);
  if (!m) return 0;
  const mult = { cr: 1e7, crore: 1e7, crores: 1e7, l: 1e5, lac: 1e5, lacs: 1e5, lakh: 1e5, lakhs: 1e5, k: 1e3 }[m[2]] || 1;
  return Number(m[1]) * mult;
}

async function shortfallPage() {
  const AMT_KEY = `span-shortfall-${EX}`, CASH_KEY = `span-shortfall-cash-${EX}`, LONG_KEY = `span-shortfall-sell-long-${EX}`, NAKED_KEY = `span-shortfall-unhedged-first-${EX}`;
  const today = S.meta.latest.date.replace(/-/g, "");
  app.innerHTML = `
    <h1>Cover a shortfall or reduce delta</h1>
    <p class="lede" id="lmLede" hidden>Checks one client's index options against NSE's position limits and picks which to cut if one is exceeded: the most delta per lot first, so there are the fewest lots to trade. Sold options are cut first, then bought ones.</p>
    <p class="lede" id="sfLede">Enter the margin shortfall your broker shows, or switch to Delta and enter how much net delta to reduce. This picks the ideal calculator positions to cut, one lot
      at a time: nearest expiry first; within it, out-of-the-money sold options with the least premium left, then the rest (other sold options: those that cost the least premium to buy back for the margin they free). A sold call and a sold put of the same expiry (a strangle, an iron condor) are cut together, lot for lot, so the position stays balanced; the last lot is cut on one side only if that is enough. Among premiums within a few paise of each other, one contract is finished before the next, so there are fewer to trade. Bought options are kept unless you allow selling them. Uses ${XN}'s ${esc(SNAP[spanFile().snap] || spanFile().snap)} SPAN file of ${iso2date(spanFile().date)}${S.meta.bod ? ` (${useBod() ? "BOD" : "latest"}, as set in the <a href="#/calculator">calculator</a>)` : ""}.</p>
    <div class="grid2">
      <div>
        <div class="card">
          <div class="toolbar" style="justify-content:space-between;margin:0 0 12px"><h2 style="margin:0">Plan cuts by</h2>${sfModes("sfMode", !MCX)}</div>
          <div id="sfByMargin">
            <label for="sfAmt" class="hint" style="display:block;margin:0 0 6px">Amount to free (type or paste: 2,50,000 · 2.5L · -250000)</label>
            <input id="sfAmt" inputmode="decimal" autocomplete="off" style="width:100%;font-size:18px" placeholder="₹ shortfall">
            <div id="sfParsed" class="hint"></div>
          </div>
          <div id="sfByDelta" hidden>
            <label for="sfSym" class="hint" style="display:block;margin:0 0 6px">Underlying (deltas of different underlyings can't be added together)</label>
            <select id="sfSym" style="width:100%"></select>
            <label for="sfDelta" class="hint" style="display:block;margin:12px 0 6px">Reduce net delta by (units: quantity × delta)</label>
            <input id="sfDelta" inputmode="decimal" autocomplete="off" style="width:100%;font-size:18px" placeholder="e.g. 500">
            <div class="toolbar" id="sfPct" style="margin:8px 0 0;gap:8px"><button data-f="bod" id="sfBod" title="Cut until the net delta is back to its BOD delta (needs the BOD lots, set in Positions)">Until BOD</button></div>
            <div id="sfDParsed" class="hint"></div>
            <div id="sfBan"></div>
          </div>
          <div id="sfByLimit" hidden>
            <label for="lmSym" class="hint" style="display:block;margin:0 0 6px">Index (each one has its own limits; index options only, futures aren't counted)</label>
            <select id="lmSym" style="width:100%"></select>
            <div class="toolbar" style="margin:12px 0 0;gap:8px"><div class="chips" id="lmWhen" role="group" aria-label="Limit"><button data-w="intraday" title="Net ₹5,000 cr, gross ₹10,000 cr a side">Intraday</button><button data-w="eod" title="Net ₹1,500 cr, gross ₹10,000 cr a side">End of day</button></div></div>
            <div class="lmgrid">
              <label>Index price<input id="lmSpot" inputmode="decimal" autocomplete="off"></label>
              <label title="The latest RBI repo rate">Repo rate, %<input id="lmRate" inputmode="decimal" autocomplete="off"></label>
              <label>As of (IST)<input id="lmAt" type="datetime-local"></label>
            </div>
            <div id="lmNote" class="hint"></div>
          </div>
          <label class="hint" id="sfCashL" style="display:flex;gap:8px;align-items:flex-start;margin-top:12px">
            <input type="checkbox" role="switch" class="switch" id="sfCash">
            <span>Count option cash flow: buying back a sold option pays its premium out; selling a bought option brings its premium in.</span></label>
          <label class="hint" style="display:flex;gap:8px;align-items:flex-start;margin-top:8px">
            <input type="checkbox" role="switch" class="switch" id="sfLong">
            <span>Allow selling bought options. Off: they're kept as hedges. On: they can be cut too (selling one can raise the margin on what it hedges).</span></label>
          <label class="hint" style="display:flex;gap:8px;align-items:flex-start;margin-top:8px">
            <input type="checkbox" role="switch" class="switch" id="sfNaked">
            <span>Cut unhedged sold options first: sold calls (or puts) beyond the bought calls (or puts) on the same underlying, so spreads stay whole. Off: hedged and unhedged ones are treated alike.</span></label>
        </div>
        <div class="card">
          <div class="toolbar" style="justify-content:space-between;margin:0 0 6px"><h2 style="margin:0">Positions that may be cut</h2>
            <a href="#/calculator" style="font-size:13px">Edit positions</a></div>
          <p class="hint" style="margin-top:0">The ticked positions from the calculator. Untick any you want to keep whole.</p>
          <div class="scroll"><table id="sfPos"></table></div>
        </div>
      </div>
      <div class="card" id="sfResult"></div>
    </div>`;
  const active = S.positions.filter((p) => !p.off);
  if (!active.length) {
    $("#sfPos").innerHTML = `<tr><td class="empty">No positions. <a href="#/calculator">Add or upload them in the calculator</a> first.</td></tr>`;
    $("#sfResult").innerHTML = `<div class="muted">The plan appears here.</div>`;
    return;
  }
  await Promise.all([...new Set(active.map((p) => p.u))].map(contracts));
  const cfg = marginCfg(), indexSyms = cfg.index_underlyings || DEFAULT_CONFIG.index_underlyings;
  const amt = $("#sfAmt"), cashBox = $("#sfCash"), longBox = $("#sfLong"), nakedBox = $("#sfNaked");
  try {
    amt.value = localStorage.getItem(AMT_KEY) || "";
    cashBox.checked = localStorage.getItem(CASH_KEY) !== "0";
    longBox.checked = localStorage.getItem(LONG_KEY) === "1";
    nakedBox.checked = localStorage.getItem(NAKED_KEY) !== "0";
  } catch { cashBox.checked = true; nakedBox.checked = true; }
  let showAll = false, mode = sfGet("mode") === "delta" ? "delta" : sfGet("mode") === "limit" && !MCX ? "limit" : "margin";
  const symSel = $("#sfSym"), dAmt = $("#sfDelta");
  fillDeltaSyms(symSel);
  dAmt.value = sfGet("damt");
  const byDelta = () => mode === "delta";
  const byLimit = () => mode === "limit", lmSym = $("#lmSym");
  // delta: one underlying at a time; position limit: one index, its options only
  const inPlan = (p) => (byLimit() ? p.u === lmSym.value && p.kind !== "F" : !byDelta() || p.u === symSel.value);
  const posDelta = (p) => p.qty * (checkDelta(p) ?? 0);
  // the amount "Until BOD" worked out, unrounded, while the box still shows it: a rounded one could stop just short
  let exact = null;
  // delta to cut to get back to the BOD delta (BOD lots x BOD-file delta), as on the Delta page; null if no BOD lots
  let bodInfo = null;
  const refreshBod = async () => {
    const sym = symSel.value;
    // no BOD lots entered: the positions are taken as unchanged since BOD, so only the deltas' moves count
    const set = bodPositions().syms[sym] || Object.fromEntries(S.positions.filter((p) => p.u === sym).map((p) => [posKey(p), p.qty]));
    bodInfo = null;
    {
      try {
        const cache = S.meta.bod ? contractCache.bod : contractCache.latest;
        await loadContracts(cache, !!S.meta.bod, sym);
        let bod = 0, base = 0;
        for (const key of Object.keys(set)) {
          const [u, kind, pe, k] = key.split("|");
          const p = { u, kind, pe, k: kind === "F" ? null : Number(k) };
          bod += set[key] * (posContract(p, cache)?.d ?? 0);
          base += set[key] * (checkDelta(p) ?? 0);
        }
        // F&O ban: the base position is measured with the same deltas as the position now, as in NSE's penalty
        bodInfo = { sym, bod: banOf(sym) ? base : bod, set, lots: !!bodPositions().syms[sym] };
      } catch {}
    }
    if (symSel.value !== sym) return;
    if (byDelta()) { drawBanLine(); if (!parseAmount(dAmt.value) && bodInfo) runBodDefault(); else if (banOf(sym)) run(); }
  };
  const bodNeed = () => {
    if (!bodInfo || bodInfo.sym !== symSel.value) return null;
    const lat = checkNet(active.filter(inPlan)), bod = bodInfo.bod;
    return Math.max(Math.abs(lat) - Math.abs(bod), lat * bod < 0 ? Math.abs(lat) : 0);
  };
  const setNeed = (n) => { exact = n; dAmt.value = String(Math.ceil(n - 1e-6)); run(); };
  const runBodDefault = () => { const n = bodNeed(); if (n > 0.005) setNeed(n); };
  // F&O ban: the check NSE makes, on the BOD lots and the positions left after cutting c (units per active position)
  const banAfter = (c) => {
    if (!banOf(symSel.value) || !bodInfo?.lots || bodInfo.sym !== symSel.value) return null;
    const nowQty = {};
    active.forEach((p, i) => { if (inPlan(p)) { const k = posKey(p); nowQty[k] = (nowQty[k] || 0) + Math.sign(p.qty) * (Math.abs(p.qty) - c[i]); } });
    return banCheck([...new Set([...Object.keys(nowQty), ...Object.keys(bodInfo.set)])].map((key) => {
      const [u, kind, pe, k] = key.split("|");
      return { bq: bodInfo.set[key] || 0, lq: nowQty[key] || 0, d: checkDelta({ u, kind, pe, k: kind === "F" ? null : Number(k) }) };
    }), S.contracts[symSel.value]?.spot || 0);
  };
  const drawBanLine = () => {
    const R = banAfter(active.map(() => 0)), el = $("#sfBan");
    if (!el) return;
    if (!banOf(symSel.value)) { el.innerHTML = ""; return; }
    if (!R || R.missing) { el.innerHTML = `<div class="banbox"><b>F&amp;O ban</b>: ${R ? "some contracts have no delta in the file, so the ban check can't be made." : "enter the BOD lots in Positions to check these positions against the ban."}</div>`; return; }
    const lat = checkNet(active.filter(inPlan)), n = bodNeed();
    el.innerHTML = `<div class="banbox${R.qty ? " on" : ""}"><b>F&amp;O ban${R.qty ? ": violation" : ""}</b>. Net delta ${units(bodInfo.bod)} at BOD, <b>${units(lat)}</b> now. ${
      R.flip ? `It has <b>changed sign</b>: bring it to 0, or back to the ${bodInfo.bod < 0 ? "minus" : "plus"} side.`
        : R.qty ? `It has <b>grown</b>: reduce it by at least ${num(Math.ceil(n - 1e-6), 0)} without going past zero.`
        : R.fresh.length ? "The net delta is within its BOD level, but a contract added today adds delta: see the calculator's Delta view." : "Within its BOD level, same sign."}</div>`;
  };
  const drawMode = () => {
    document.querySelectorAll("#sfMode button").forEach((x) => { x.classList.toggle("on", x.dataset.m === mode); x.setAttribute("aria-pressed", x.dataset.m === mode); });
    $("#sfByMargin").hidden = mode !== "margin";
    $("#sfByLimit").hidden = $("#lmLede").hidden = !byLimit();
    $("#sfLede").hidden = byLimit();
    document.querySelectorAll("#lmWhen button").forEach((x) => { x.classList.toggle("on", x.dataset.w === lmWhen); x.setAttribute("aria-pressed", x.dataset.w === lmWhen); });
    $("#sfByDelta").hidden = !byDelta();
    $("#sfCashL").style.display = mode === "margin" ? "flex" : "none";
    // position limit: bought options may always be sold; the other modes keep the person's own choice
    longBox.disabled = byLimit();
    try { longBox.checked = byLimit() || localStorage.getItem(LONG_KEY) === "1"; } catch { if (byLimit()) longBox.checked = true; }
  };
  const otmTxt = (p) => (isOtmShort(S.contracts[p.u], p) ? ' <span class="muted">· OTM</span>' : "");
  const locked = (p) => isLongOption(p) && !byLimit() && !longBox.checked;
  const price = (p) => posContract(p)?.p || 0;
  const lotsTxt = (p, units) => (p.lot > 1 ? `${num(units / p.lot, 0)}` : num(units, 0));
  const naked = unhedgedUnits(active);
  const hedgeTxt = (p, i) => (p.kind === "F" || p.qty > 0 ? ""
    : !naked[i] ? ' <span class="muted">· hedged</span>'
    : naked[i] < Math.abs(p.qty) ? ` <span class="muted">· ${lotsTxt(p, naked[i])} ${p.lot > 1 ? "lots" : "qty"} unhedged</span>` : "");
  const drawPos = () => { $("#sfPos").innerHTML = `<tr><th></th><th>Contract</th><th>Side</th><th class="num">${S.positions.some((p) => p.lot > 1) ? "Lots" : "Qty"}</th><th class="num"${byDelta() ? ' title="Quantity × delta"' : ""}>${byDelta() ? "Delta (units)" : "Price"}</th></tr>` +
    active.map((p, i) => !inPlan(p) ? "" : locked(p)
      ? `<tr class="off"><td><input type="checkbox" disabled aria-label="Bought options are kept" title="Bought options are kept as hedges; tick 'Allow selling bought options' to cut them"></td>
      <td>${posLabel(p)} <span class="muted">· bought option, kept</span></td>`
      : `<tr class="${p.keep ? "off" : ""}"><td><input type="checkbox" class="sfOk" data-i="${i}"${p.keep ? "" : " checked"} aria-label="May be cut"></td>
      <td>${posLabel(p)}${otmTxt(p)}${hedgeTxt(p, i)}${p.pe === today ? ' <span class="up">· expires today</span>' : ""}</td>
      <td><span class="tag ${p.qty > 0 ? "b" : "s"}">${p.qty > 0 ? "BUY" : "SELL"}</span></td>
      <td class="num">${lotsTxt(p, Math.abs(p.qty))}</td><td class="num">${!posContract(p) ? "–" : byDelta() ? units(posDelta(p)) : num(price(p))}</td></tr>`).join("");
    $("#sfPos").querySelectorAll(".sfOk").forEach((b) => (b.onchange = () => {
      const p = active[+b.dataset.i];
      p.keep = !b.checked;
      b.closest("tr").classList.toggle("off", p.keep);
      savePositions();
      run();
    }));
  };
  drawPos();

  const lotOf = (p) => (p.lot > 1 ? p.lot : 1);
  const unitName = (p) => (p.lot > 1 ? "lots" : "qty");
  let target = 0, cuts = [], suggested = [], order = [], together = false;

  // rows in the order the plan cuts them: suggested ones first; nearest expiry; unhedged (if set); OTM shorts, least premium first
  const isOtm = active.map((p) => isOtmShort(S.contracts[p.u], p));
  const group = (i) => (nakedBox.checked && !naked[i] ? 2 : 0) + (isOtm[i] ? 0 : 1);
  const left = (i) => {
    if (active[i].kind === "F" || active[i].qty > 0) return 0;
    const c = S.contracts[active[i].u], o = posContract(active[i]);
    return price(active[i]) / ((o && underlyingPrice(c, o)) || c.spot || 1); // MCX: the option's future, not the spot
  };
  const idealFirst = (x, y) => (suggested[y] > 0) - (suggested[x] > 0) || active[x].pe.localeCompare(active[y].pe) || group(x) - group(y) || left(x) - left(y) || x - y;
  // why a position is cut where it is, under its name in the plan
  const why = (p, i) => {
    const nearest = active.filter((x) => inPlan(x) && !x.keep && !locked(x)).map((x) => x.pe).sort()[0];
    return [p.pe === today ? "expires today" : p.pe === nearest ? "nearest expiry" : "later expiry",
      p.kind === "F" ? "future" : p.qty > 0 ? "bought option" : isOtm[i] ? `OTM, ₹${num(price(p))} premium left` : `not OTM, ₹${num(price(p))} premium left`,
      p.kind !== "F" && p.qty < 0 && nakedBox.checked ? (naked[i] ? "unhedged" : "hedged") : ""].filter(Boolean).join(" · ");
  };

  // what a set of cuts (units per active position) does: margin after, released, option cash flow, freed
  function evalCuts(c) {
    const after = active.map((p, i) => ({ ...p, qty: Math.sign(p.qty) * (Math.abs(p.qty) - c[i]) })).filter((p) => p.qty);
    const now = need(portfolioMargin(S.contracts, active, cfg));
    const end = after.length ? need(portfolioMargin(S.contracts, after, cfg)) : 0;
    const cashFlow = cashBox.checked ? active.reduce((t, p, i) => t + (p.kind === "F" ? 0 : Math.sign(p.qty) * c[i] * price(p)), 0) : 0;
    return { now, end, released: now - end, cashFlow, freed: now - end + cashFlow };
  }

  // delta: why the suggested cuts stop before the amount
  function whyShort(net) {
    const more = active.filter((p, i) => inPlan(p) && posDelta(p) * net > 0 && Math.abs(p.qty) > cuts[i]);
    const fits = more.filter((p) => Math.abs(posDelta(p) / p.qty) * lotOf(p) <= Math.abs(net) + 1e-6);
    if (fits.some((p) => !p.keep && locked(p))) return 'The rest is in bought options, which are kept. Turn on "Allow selling bought options" to cut them too.';
    if (fits.some((p) => p.keep)) return "The rest is in positions you've chosen to keep. Tick them to allow cutting them.";
    // only lots too big to fit are left: name the one that would land nearest zero, to add by hand
    const past = more.filter((p) => !p.keep && !locked(p)).map((p) => ({ p, to: net - posDelta(p) / Math.abs(p.qty) * lotOf(p) })).sort((x, y) => Math.abs(x.to) - Math.abs(y.to))[0];
    return past ? `One more lot would take it past zero: the nearest is ${posLabel(past.p)}, to ${units(past.to)}. ${banOf(symSel.value) ? "In the F&amp;O ban a change of sign is a violation." : "Add it by hand below if you want that."}` : "Nothing else that may be cut reduces it.";
  }

  function runDelta() {
    sfSet("damt", dAmt.value);
    const sym = symSel.value, net = checkNet(active.filter(inPlan));
    // a minus sign means a target net delta (e.g. the BOD delta -456), not an amount to reduce by
    const typed = parseAmount(dAmt.value), isTarget = /^\s*[-−–]/.test(dAmt.value) && typed > 0 && net < 0;
    const asked = isTarget ? Math.max(0, Math.abs(net) - typed) : typed;
    const missing = active.filter((p) => inPlan(p) && !posContract(p)).length;
    target = Math.min(exact ?? asked, Math.abs(net));
    if (Math.abs(net) - target < 0.5) target = Math.abs(net); // "all of it": the last fraction would still have a sign
    $("#sfPct").querySelectorAll("button").forEach((x) => (x.disabled = Math.abs(net) < 0.005));
    $("#sfDParsed").textContent = [isTarget ? (asked > 0 ? `Read as a target net delta of -${num(typed, 0)}: reduce by ${num(asked, 0)}.` : `Already at or past a net delta of -${num(typed, 0)}: nothing to reduce.`) : "",
      asked > Math.abs(net) + 1 ? `The net delta is ${units(net)}, so this plans to bring it to zero.` : "",
      missing ? `${missing} position${missing > 1 ? "s aren't" : " isn't"} in this SPAN file, so counted as zero delta.` : ""].filter(Boolean).join(" ");
    if (Math.abs(net) < 0.005 || !(target > 0)) {
      $("#sfResult").innerHTML = `<div class="muted" style="font-size:13px">${esc(sym)} net delta now (units)${banTag(sym)}</div><div class="total">${units(net)}</div>
        <p class="muted">${Math.abs(net) < 0.005 ? "Already at zero: nothing to reduce." : "Enter how much to reduce it by to see which positions to cut."}</p>`;
      return;
    }
    // half a unit of slack, as amounts are shown rounded; none when it must reach zero or the BOD delta
    const slack = exact != null || target === Math.abs(net) ? 0 : 0.5;
    const plan = planDelta(S.contracts, active, sym, Math.max(target - slack, 1e-6), { deltaOf: checkDelta, today, allowed: (p) => !p.keep, sellLongOptions: longBox.checked, unhedgedFirst: nakedBox.checked, order: "ideal" });
    suggested = plan.cut;
    together = plan.together;
    cuts = [...suggested];
    order = active.map((p, i) => i).filter((i) => inPlan(active[i]) && !active[i].keep && !locked(active[i]))
      .sort(idealFirst);
    render();
  }

  // ---- position limits in index options (positionlimit.js)
  const lmIndices = [...new Set(active.filter((p) => p.kind !== "F" && indexSyms.includes(p.u)).map((p) => p.u))];
  lmSym.innerHTML = lmIndices.map((u) => `<option value="${esc(u)}"${u === sfGet("lsym") ? " selected" : ""}>${esc(u)}</option>`).join("") || '<option value="">No index options ticked</option>';
  const LIMIT_AIM = 0.998; // a breached limit is brought down to this share of it
  let lmWhen = sfGet("lwhen") === "eod" ? "eod" : "intraday", LM = null;
  $("#lmRate").value = sfGet("lrate") || "6";
  const cr = (x) => `₹${num(x / 1e7, Math.abs(x) < 1e9 ? 2 : 0)} cr`, signCr = (x) => (x < 0 ? "−" : "+") + cr(Math.abs(x));
  const numOf = (id) => { const v = $(id).value.replace(/[₹,\s%]/g, ""); return v && isFinite(v) ? Math.max(0, Number(v)) : 0; };
  const fillLimitSym = () => {
    const u = lmSym.value;
    $("#lmSpot").value = S.contracts[u]?.spot || "";
  };
  fillLimitSym();
  if (byLimit()) drawPos(); // the list depends on the index picked
  // Volatility: the begin-of-day SPAN file carries NSE's previous-day "Applicable Annualised Volatility" (the FOVOLT
  // file's last column, to 4 decimals), one figure per underlying. Later files move it with the day's prices.
  let bodVol = null; // { v, date } for the index picked; null if there's no BOD file: the SPAN file's deltas are used
  const fillVol = async () => {
    const u = lmSym.value, first = S.meta.bod || (S.meta.latest.snap === "i1" ? S.meta.latest : null);
    bodVol = null;
    if (!u || !first) return;
    try {
      const c = await loadContracts(S.meta.bod ? contractCache.bod : contractCache.latest, !!S.meta.bod, u);
      if (S.meta.bod && !S.meta.bod.underlyings?.includes(u)) return; // came from the latest file instead
      const v = c.options.find((o) => o.v)?.v;
      if (!v || !document.contains(lmSym) || lmSym.value !== u) return; // moved on meanwhile
      bodVol = { v, date: first.date };
      if (byLimit()) run();
    } catch { /* the SPAN file's deltas are used */ }
  };
  // the time of the check, in IST whatever the computer's time zone. The box follows the clock until a time is typed in
  // it, and again once it's emptied.
  const nowIST = () => new Date(Date.now() + 198e5).toISOString().slice(0, 16);
  let ownTime = false;
  $("#lmAt").value = nowIST();
  $("#lmAt").addEventListener("input", () => { ownTime = !!$("#lmAt").value; });
  const clock = setInterval(() => {
    const box = $("#lmAt");
    if (!document.contains(lmSym)) { clearInterval(clock); return; } // left the page
    // waits while a time is being typed or a plan has been edited by hand, which a new plan would undo
    if (ownTime || !byLimit() || document.activeElement === box || $("#sfResult").contains(document.activeElement)
      || cuts.some((c, i) => c !== suggested[i]) || box.value === nowIST()) return;
    box.value = nowIST();
    run();
  }, 5000);
  const limitTime = () => {
    const t = $("#lmAt").value || nowIST();
    return { date: t.slice(0, 10).replace(/-/g, ""), min: +t.slice(11, 13) * 60 + +t.slice(14, 16) };
  };
  // everything the check needs, from the boxes; deltas per active position (0 where it isn't counted)
  function limitInputs() {
    const u = lmSym.value, at = limitTime(), eod = lmWhen === "eod", spot = numOf("#lmSpot"), vol = bodVol?.v || 0, rate = numOf("#lmRate") / 100;
    let gone = 0, missing = 0;
    const deltas = active.map((p) => {
      if (!inPlan(p)) return 0;
      if (!counts(p.pe, at.date, at.min, eod)) { gone++; return 0; }
      if (vol) return circularDelta(p.kind, spot, p.k, vol, rate, minutesToExpiry(at.date, eod ? EXPIRY_MIN : at.min, p.pe));
      const c = posContract(p);
      if (!c) missing++;
      return c?.d ?? 0;
    });
    return { u, at, eod, spot, vol, deltas, gone, missing,
      limits: LIMITS[lmWhen], expiryDay: S.contracts[u]?.options.some((o) => o.pe === at.date) };
  }
  // cuts (units per active position) -> the three limits after them
  const limitAfter = (c) => checkLimits(LM.measure(c), LM.limits);
  function runLimit() {
    sfSet("lrate", $("#lmRate").value);
    if (!lmSym.value) {
      LM = null; $("#lmNote").textContent = "";
      $("#sfResult").innerHTML = '<p class="muted">These limits are for index options (NIFTY, BANKNIFTY, ...). Add some in the calculator first.</p>';
      return;
    }
    LM = limitInputs();
    if (!(LM.spot > 0)) { $("#sfResult").innerHTML = '<p class="muted">Enter the index price.</p>'; return; }
    LM.measure = (c) => {
      let long = 0, short = 0;
      active.forEach((p, i) => { const v = Math.sign(p.qty) * (Math.abs(p.qty) - c[i]) * LM.deltas[i] * LM.spot; if (v > 0) long += v; else short -= v; });
      return { long, short, net: long - short };
    };
    $("#lmNote").innerHTML = [LM.vol ? `Volatility ${num(LM.vol * 100, 2)}% a year, the previous trading day's figure, from NSE's begin-of-day SPAN file of ${iso2date(bodVol.date)}.` : "", LM.vol ? "Deltas worked out as in the circular (Black-Scholes, whole minutes to 15:30 on expiry)." : "<b>Using the SPAN file's deltas</b>, which can differ from NSE's. No begin-of-day file was found to take the volatility from.",
      LM.gone ? `${LM.gone} position${LM.gone > 1 ? "s" : ""} expired${LM.eod ? " or expiring today" : ""}: not counted.` : "",
      LM.missing ? `${LM.missing} not in this SPAN file, so counted as zero delta.` : ""].filter(Boolean).join(" ");
    const plan = planLimit(active, LM.deltas, LM.spot, LM.limits, { aim: LIMIT_AIM, allowed: (p) => inPlan(p) && !p.keep, sellLongOptions: true, unhedgedFirst: nakedBox.checked });
    LM.before = plan.before;
    suggested = plan.cut; cuts = [...suggested]; together = false;
    order = active.map((p, i) => i).filter((i) => inPlan(active[i]) && LM.deltas[i] && !active[i].keep && !locked(active[i]))
      .sort((x, y) => (suggested[y] > 0) - (suggested[x] > 0) || Math.abs(LM.deltas[y]) - Math.abs(LM.deltas[x]) || x - y);
    render();
  }
  const LM_NAMES = { net: "Net", long: "Gross long", short: "Gross short" };
  function limitHead(edited) {
    const now = LM.before, end = limitAfter(cuts), any = cuts.some((c) => c), sgn = LM.measure(active.map(() => 0)).net;
    const near = !now.breach && now.checks.some((c) => c.value >= 0.8 * c.limit);
    const status = !now.breach ? (near ? "Within limits, but over 80% of one" : "Within limits") : end.breach ? "Limit exceeded: not fixed yet" : "Limit exceeded: fixed by these cuts";
    const worst = [...now.checks].sort((a, b) => b.value / b.limit - a.value / a.limit)[0];
    const time = LM.eod || !now.breach ? "" : LM.at.min >= NO_CURE_MIN ? "After 14:45 there's no cure period: a breach in a snapshot counts at once." : "If a snapshot finds this, NSE takes another 15 minutes later: be back within the limit by then.";
    const asd = now.breach ? (LM.eod ? "An end-of-day breach attracts an Additional Surveillance Deposit (ASD), blocked for a month." : LM.expiryDay ? "Today is an expiry day: an intraday breach attracts 1.5 times the ASD, blocked for a month." : "") : "";
    const stuck = end.breach && !edited ? (active.some((p, i) => LM.deltas[i] && !p.keep && locked(p)) ? ' The rest is in bought options, which are kept. Turn on "Allow selling bought options" to cut them too.' : " Tick more positions to allow cutting them.") : "";
    return `<div class="muted" style="font-size:13px">${esc(LM.u)} options · ${LM.eod ? "end-of-day" : "intraday"} limits${any ? (edited ? " · your edits" : " · suggested cuts") : ""}</div>
      <div class="total">${num(worst.value / worst.limit * 100, 1)}% <span class="muted" style="font-size:15px;font-weight:400">of the ${LM_NAMES[worst.key].toLowerCase()} limit</span></div>
      <p class="${now.breach && end.breach ? "up" : now.breach || !near ? "down" : ""}" style="margin:4px 0 0"><b>${status}.</b>${stuck}</p>
      ${time || asd ? `<div class="banbox on" style="margin-top:8px">${[time, asd].filter(Boolean).join(" ")}</div>` : ""}
      <div class="scroll" style="margin-top:12px"><table id="lmChecks"><tr><th>Limit</th><th class="num">Now</th>${any ? '<th class="num">After cuts</th>' : ""}</tr>
        ${now.checks.map((c, i) => `<tr><td>${LM_NAMES[c.key]}${c.key === "net" && sgn ? ` <span class="muted">(${sgn > 0 ? "long" : "short"})</span>` : ""}</td><td class="num">${cr(c.value)}<div class="${c.over ? "up" : "muted"}" style="font-size:11px">${num(c.value / c.limit * 100, 1)}% of ${cr(c.limit)}</div></td>${any ? `<td class="num ${end.checks[i].over ? "up" : ""}">${cr(end.checks[i].value)}</td>` : ""}</tr>`).join("")}</table></div>`;
  }

  function run() {
    try {
      localStorage.setItem(AMT_KEY, amt.value);
      localStorage.setItem(CASH_KEY, cashBox.checked ? "1" : "0");
      if (!byLimit()) localStorage.setItem(LONG_KEY, longBox.checked ? "1" : "0");
      localStorage.setItem(NAKED_KEY, nakedBox.checked ? "1" : "0");
    } catch {}
    if (byLimit()) { runLimit(); return; }
    if (byDelta()) { runDelta(); return; }
    target = parseAmount(amt.value);
    $("#sfParsed").textContent = amt.value.trim() ? `Read as ${inr(target)}` : "";
    if (!(target > 0)) {
      $("#sfResult").innerHTML = `<div class="muted" style="font-size:13px">Margin required now</div><div class="total">${inr(need(portfolioMargin(S.contracts, active, cfg)))}</div>
        <p class="muted">Enter a shortfall to see which positions to cut.</p>`;
      return;
    }
    const plan = planReduction(S.contracts, active, target, cfg, { today, cash: cashBox.checked, allowed: (p) => !p.keep, priceOf: price, sellLongOptions: longBox.checked, unhedgedFirst: nakedBox.checked, order: "ideal", pairSides: true });  // a sold call and put of one expiry: cut lot for lot
    suggested = active.map(() => 0);
    for (const x of plan.rows) suggested[x.i] = x.cut;
    cuts = [...suggested];
    // suggested cuts first, then every other position that may be cut
    order = active.map((p, i) => i).filter((i) => !active[i].keep && !locked(active[i]))
      .sort(idealFirst);
    render();
  }

  function render() {
    const tot = evalCuts(cuts), d = byDelta(), L = byLimit();
    const net = d ? checkNet(active.filter(inPlan)) : 0, dCut = (i) => -posDelta(active[i]) / Math.abs(active[i].qty) * cuts[i];
    const netEnd = d ? net + order.reduce((t, i) => t + dCut(i), 0) : 0, reduced = Math.abs(net) - Math.abs(netEnd);
    const flipped = d && netEnd * net < 0 && Math.abs(netEnd) >= 0.005;
    const short = target - tot.freed;
    // each row: what the plan frees less without that row's cut (cuts interact through hedges)
    const rowFreed = cuts.map((c, i) => {
      if (!c || d || L) return 0;
      const without = [...cuts]; without[i] = 0;
      return tot.freed - evalCuts(without).freed;
    });
    const edited = cuts.some((c, i) => c !== suggested[i]);
    // only positions being cut (or suggested); the others on request, to add a cut by hand
    const shownRows = order.filter((i) => showAll || cuts[i] || suggested[i]), others = order.filter((i) => !cuts[i] && !suggested[i]).length;
    const who = edited ? " · your edits" : " · suggested cuts";
    const R = d ? banAfter(cuts) : null;
    const dShort = target - reduced, sym = symSel.value, rise = tot.end - tot.now;
    const rises = `<div class="kv" style="margin-top:10px">
        <div>Margin required now</div><div class="v">${inr(tot.now)}</div>
        <div>After the cuts</div><div class="v">${inr(tot.end)}</div>
        <div>${rise > 0.5 ? "Margin goes up by" : "Margin released"}</div><div class="v${rise > 0.5 ? " up" : ""}">${inr(Math.abs(rise))}</div>
      </div>`;
    const head = L ? limitHead(edited) + (cuts.some((c) => c) ? rises : "") : d ? `
      <div class="muted" style="font-size:13px">${esc(sym)}${banTag(sym)} net delta ${dShort <= 0.5 ? "reduced as asked" : "not reduced enough yet"}${who}</div>
      <div class="total">${units(net)} → ${units(netEnd)}</div>
      <p class="${dShort <= 0.5 ? "down" : "up"}" style="margin:4px 0 0">${reduced < -0.5 ? `Moves ${num(-reduced, 0)} further from zero.` : `${num(Math.max(0, reduced), 0)} closer to zero, of ${num(target, 0)} asked.`}${dShort > 0.5 && !edited ? ` ${whyShort(netEnd)}` : ""}${flipped ? " These cuts take it past zero, to the other side." : ""}</p>
      ${together && !edited ? `<p class="hint" style="margin:6px 0 0"><b>Make all of these cuts.</b> They only work together: some of them alone can take the net delta past zero or further from it.</p>` : ""}
      ${R && !R.missing ? `<div class="banbox${R.qty ? " on" : ""}" style="margin-top:8px"><b>F&amp;O ban after these cuts:</b> ${R.flip ? `still a violation, the sign is different from BOD (${units(bodInfo.bod)}).` : R.qty ? `still a violation, larger than at BOD (${units(bodInfo.bod)}).`
        : R.fresh.length ? "net delta is fine, but a contract added today still adds delta." : `no violation (${units(bodInfo.bod)} at BOD).`}</div>` : ""}
      ${rises}` : `
      <div class="muted" style="font-size:13px">${short <= 0.5 ? "Shortfall covered" : "Not covered yet"}${who}</div>
      <div class="total">${inr(tot.freed)} <span class="muted" style="font-size:15px;font-weight:400">freed of ${inr(target)}</span></div>
      ${short > 0.5 ? `<p class="up" style="margin:4px 0 0">${inr(short)} still short.${edited ? "" : " Cutting every allowed position that frees funds isn't enough: allow more positions, or add funds."}</p>`
        : `<p class="down" style="margin:4px 0 0">${inr(-short)} to spare.</p>`}
      <div class="kv" style="margin-top:10px">
        <div>Margin required now</div><div class="v">${inr(tot.now)}</div>
        <div>After the cuts</div><div class="v">${inr(tot.end)}</div>
        <div>Margin released</div><div class="v">${inr(tot.released)}</div>
        ${cashBox.checked ? `<div>Option cash flow</div><div class="v">${tot.cashFlow < 0 ? "−" : "+"}${inr(Math.abs(tot.cashFlow))}</div>` : ""}
      </div>`;
    if (L && !LM.before.breach && !edited && !showAll) { // nothing to cut: just the three limits
      $("#sfResult").innerHTML = head;
      return;
    }
    $("#sfResult").innerHTML = `${head}
      <div class="scroll" style="margin-top:14px"><table${L ? ' class="lmplan"' : ""} id="sfPlan">
        <tr><th>Contract</th><th>Action</th><th class="num" title="Lots to cut; type any number up to what you hold">Cut / held</th>${L ? "" : '<th class="num">Left</th>'}${L ? '<th class="num" title="How much this cut changes the net FutEq position value">Effect</th>' : d ? '<th class="num" title="How much this cut changes the net delta, in units">Delta</th>' : '<th class="num" title="How much less the plan frees without this row\'s cut">Frees</th>'}</tr>
        ${shownRows.map((i) => {
          const p = active[i], lot = lotOf(p), held = Math.abs(p.qty) / lot, c = cuts[i] / lot;
          return `<tr class="${c ? "" : "off"}"><td class="ct">${posLabel(p)}<div class="muted" style="font-size:11.5px">${L ? `delta ${num(LM.deltas[i], 2)}${p.qty < 0 && nakedBox.checked ? (naked[i] ? " · unhedged" : " · hedged") : ""}` : why(p, i)}</div></td>
          <td>${c ? `<span class="tag ${p.qty > 0 ? "s" : "b"}">${p.qty > 0 ? "SELL" : "BUY"}</span>` : '<span class="muted">–</span>'}</td>
          <td class="num nowrap"><input type="number" class="cutin" data-i="${i}" min="0" max="${held}" step="1" value="${c}"${held > 999 ? ' style="width:76px"' : ""} aria-label="${unitName(p)} to cut"><span class="muted"> / ${num(held, 0)}</span>${lot > 1 && c ? `<div class="muted" style="font-size:11px">${num(cuts[i], 0)} qty</div>` : ""}</td>
          ${L ? "" : `<td class="num">${num(held - c, 0)}</td>`}
          <td class="num">${c && L ? `<b>${signCr(-Math.sign(p.qty) * cuts[i] * LM.deltas[i] * LM.spot)}</b>` : c && d ? `<b>${units(dCut(i))}</b>` : c ? `<b>${rowFreed[i] < 0 ? "−" : ""}${inr(Math.abs(rowFreed[i]))}</b>` : ""}</td></tr>`;
        }).join("") || '<tr><td class="empty" colspan="5">No cuts.</td></tr>'}
      </table></div>
      ${others ? `<button class="linkbtn" id="sfMore">${showAll ? "Hide positions not being cut" : `Add a cut by hand (${others} other position${others > 1 ? "s" : ""})`}</button>` : ""}
      <div class="toolbar" style="margin-top:14px;gap:8px">
        <button class="primary" id="sfApply"${cuts.some((c) => c) ? "" : " disabled"}>Apply to calculator positions</button>
        ${edited ? '<button id="sfReset">Back to suggested cuts</button>' : ""}
        <button id="sfClear">Clear all cuts</button>
      </div>
      <p class="hint" style="margin-top:14px">Cut = lots to close (${active.some((p) => p.lot > 1) ? "a lot is the contract's lot size" : "quantities in units"}).
        Edit any row, up to the lots you hold, and the totals update. ${L
          ? `The options with the most delta per lot are cut first, so there are the fewest lots to trade. A breached limit is brought down to ${num(LIMIT_AIM * 100, 1)}% of it. Limits are per PAN: add the client's positions at other brokers too. Not counted: index futures, which have their own limits, and the extra room NSE gives for cash and shares held. Rules: NSE/SURV/70553, 71673 and 77779.` : d
          ? "Delta = how much the cut changes the net delta: quantity cut × the contract's delta (a future's is 1). Deltas are from the SPAN file, not live, and move with the price."
          : `"Frees" is how much less the plan frees without that row's cut, so rows don't add up exactly when cuts hedge each other. Prices are from the SPAN file, not live quotes.
        Brokers may require more (their own buffers), so leave some room.`}</p>`;
    $("#sfPlan").querySelectorAll(".cutin").forEach((b) => (b.onchange = () => {
      const i = +b.dataset.i, p = active[i], lot = lotOf(p), held = Math.abs(p.qty) / lot;
      const n = Math.min(held, Math.max(0, Math.round(Number(b.value) || 0)));
      cuts[i] = n * lot;
      render();
      const again = $(`#sfPlan .cutin[data-i="${i}"]`);
      if (again) again.focus();
    }));
    if ($("#sfMore")) $("#sfMore").onclick = () => { showAll = !showAll; render(); };
    if ($("#sfReset")) $("#sfReset").onclick = () => { cuts = [...suggested]; render(); };
    $("#sfClear").onclick = () => { cuts = active.map(() => 0); render(); };
    $("#sfApply").onclick = () => {
      active.forEach((p, i) => {
        if (!cuts[i]) return;
        const left = Math.abs(p.qty) - cuts[i];
        if (left <= 0) { S.positions.splice(S.positions.indexOf(p), 1); return; }
        p.qty = Math.sign(p.qty) * left;
        if (p.lot > 1) p.lots = left / p.lot;
      });
      savePositions();
      location.hash = "#/calculator";
    };
  }
  document.querySelectorAll("#sfMode button").forEach((x) => (x.onclick = () => {
    mode = x.dataset.m; showAll = false;
    sfSet("mode", mode);
    drawMode(); drawPos(); run(); drawBanLine();
  }));
  symSel.onchange = () => { sfSet("dsym", symSel.value); showAll = false; exact = null; $("#sfBan").innerHTML = ""; drawPos(); run(); refreshBod(); };
  $("#sfPct").querySelectorAll("button").forEach((x) => (x.onclick = () => {
    exact = null;
    if (x.dataset.f === "bod") {
      // first choice: back to the BOD delta. If that can't be done safely (no BOD lots, or the net delta has
      // changed sign since BOD), go to zero instead.
      const n = bodNeed(), lat = checkNet(active.filter(inPlan));
      if (n == null || bodInfo.bod * lat <= 0) {
        if (Math.abs(lat) >= 0.005) setNeed(Math.abs(lat));
        $("#sfDParsed").textContent = n == null ? "The BOD delta could not be worked out, so this plans to bring it to zero." : "The net delta is on the other side of zero from BOD, so this plans to bring it to zero.";
        return;
      }
      if (n > 0.005) setNeed(n);
      const noLots = !bodPositions().syms[bodInfo.sym] ? " No BOD lots entered, so positions are taken as unchanged since BOD: if you closed or traded any today, enter the BOD lots in Positions first." : "";
      $("#sfDParsed").textContent = (n > 0.005 ? "" : `Already within its BOD delta (${units(bodInfo.bod)}): nothing needed to get back to it.`) + noLots;
      return;
    }
    dAmt.value = Math.max(1, Math.round(Math.abs(checkNet(active.filter(inPlan))) * x.dataset.f));
    run();
  }));
  dAmt.addEventListener("input", () => { exact = null; run(); });
  lmSym.onchange = () => { sfSet("lsym", lmSym.value); showAll = false; fillLimitSym(); drawPos(); run(); fillVol(); };
  document.querySelectorAll("#lmWhen button").forEach((x) => (x.onclick = () => { lmWhen = x.dataset.w; sfSet("lwhen", lmWhen); showAll = false; drawMode(); run(); }));
  fillVol();
  for (const id of ["lmSpot", "lmRate", "lmAt"]) $(`#${id}`).addEventListener("input", run);
  drawMode();
  amt.addEventListener("input", run);
  cashBox.addEventListener("change", run);
  nakedBox.addEventListener("change", run);
  longBox.addEventListener("change", () => { drawPos(); run(); });
  run();
  refreshBod();
}

// ------------------------------------------------------------------ changes
async function changesPage() {
  S.changes ||= await getJSON("changes/latest.json");
  const ch = { ...S.changes, rows: S.changes.rows.filter((r) => matchesExpiry(r.futExpiry)) };
  const refLabel = (r) => (r ? `${iso2date(r.date)} ${SNAP[r.snap] || r.snap}` : "n/a");
  const key = ch.prevDay ? "dPrevDay" : ch.dayFirst ? "dIntraday" : "dPrevSnap";
  const vs = { dPrevDay: "prev day", dIntraday: "start of day", dPrevSnap: "prev file" }[key];
  const withD = ch.rows.filter((r) => r[key] != null);
  const moved = (r, d) => r[key] != null && r[key] * d > 0.0005; // d: 1 up, -1 down
  const ups = withD.filter((r) => moved(r, 1)).length, downs = withD.filter((r) => moved(r, -1)).length;
  // the counts are buttons: each lists its underlyings in the table below (as on BOD vs BOD)
  const cnt = (n, d) => { const w = d > 0 ? "up" : "down";
    return n ? `<button class="cnt ${w}" data-d="${d}" aria-pressed="false" title="List the ${n} with margin ${w} vs ${vs}">${n}</button>` : "0"; };
  const top = [...withD].sort((a, b) => b[key] - a[key]);
  const rise = top[0] && top[0][key] > 0.0005 ? top[0] : null;
  const fall = top.at(-1) && top.at(-1)[key] < -0.0005 ? top.at(-1) : null;
  let filter = "all", q = "", sortKey = key, dir = -1, move = 0; // move: the count clicked, 1 up, -1 down

  app.innerHTML = `
    <h1>Margin changes</h1>
    <p class="lede">How much SPAN margin moved for every ${MCX ? "MCX commodity" : "F&amp;O underlying"}, as a share of its price. Margin % here is ${MCX
      ? "SPAN on one short near-month future as a share of that future's price (MCX's Initial Margin %), compared with the same contract in the earlier file"
      : `${XN}'s price scan range divided by the underlying price: roughly the SPAN on an unhedged future`}.
      Latest: <b>${iso2date(ch.date)} ${SNAP[ch.snap] || ch.snap}</b>${[
        ch.prevDay && `the previous day (${refLabel(ch.prevDay)})`,
        ch.dayFirst && `the start of the day (${refLabel(ch.dayFirst)})`,
        ch.prevSnap && `the previous file (${refLabel(ch.prevSnap)})`,
      ].filter(Boolean).reduce((t, x, i, a) => t + (i === 0 ? ", compared with " : i === a.length - 1 ? " and " : ", ") + x, "")}.</p>
    <div class="stats">
      <div class="stat"><div class="l">Margin up vs ${vs}</div><div class="n up">${cnt(ups, 1)}</div></div>
      <div class="stat"><div class="l">Margin down vs ${vs}</div><div class="n down">${cnt(downs, -1)}</div></div>
      <div class="stat"><div class="l">Biggest rise</div><div class="n">${rise ? esc(rise.sym) : "–"}</div><div class="l">${rise ? signed(rise[key], 2, " pp") + caTag(rise.ca) : "none"}</div></div>
      <div class="stat"><div class="l">Biggest fall</div><div class="n">${fall ? esc(fall.sym) : "–"}</div><div class="l">${fall ? signed(fall[key], 2, " pp") + caTag(fall.ca) : "none"}</div></div>
    </div>
    <div class="card" id="chCard">
      <div class="toolbar">
        <input id="q" placeholder="Search symbol…">
        <div class="chips"><button data-f="all" class="on">All</button><button data-f="index">Indices</button><button data-f="stock">${MCX ? "Commodities" : "Stocks"}</button>${S.ban?.scrips.length ? `<button data-f="ban">In F&amp;O ban</button>` : ""}</div>
        <span class="muted" style="font-size:12px">pp = percentage points. Click a row for its history.</span>
      </div>
      <div id="chMove" class="bodmove" hidden></div>
      <div class="scroll"><table id="chT"></table></div>
    </div>`;

  const idx = new Set(S.meta.underlyings.filter((u) => u.index).map((u) => u.sym));
  const cols = [
    ["sym", "Symbol"], ["spot", MCX ? "Futures price" : "Price", 2], ["scanPct", "SPAN %", 2], ["dPrevSnap", "vs prev file"],
    ["dIntraday", "vs begin of day"], ["dPrevDay", "vs prev day"], ["atmIv", "ATM IV %", 1], ["dIvPrevDay", "IV chg"],
  ];
  function draw() {
    let rows = ch.rows.filter((r) => (filter === "all" || (filter === "ban" ? banOf(r.sym) : (filter === "index") === idx.has(r.sym))) && r.sym.includes(q)
      && (!move || moved(r, move)));
    app.querySelectorAll(".stats .cnt").forEach((b) => b.setAttribute("aria-pressed", String(+b.dataset.d === move)));
    const mv = $("#chMove");
    mv.hidden = !move;
    if (move) {
      const n = move > 0 ? ups : downs, w = move > 0 ? "up" : "down";
      mv.innerHTML = `<span>Showing <b>${rows.length === n ? n : `${rows.length} of ${n}`}</b> with <b>margin <span class="${w}">${w}</span></b> vs ${vs}</span>
        <button class="linkbtn" id="chMoveX">Show all</button>`;
      $("#chMoveX").onclick = () => showMove(0);
    }
    rows = rows.sort((a, b) => {
      const x = a[sortKey], y = b[sortKey];
      if (sortKey === "sym") return dir * x.localeCompare(y);
      return dir * ((x ?? -1e9) - (y ?? -1e9));
    });
    const maxPct = Math.max(...ch.rows.map((r) => r.scanPct || 0));
    $("#chT").innerHTML = `<tr>${cols.map(([k, l]) => `<th class="sort ${k === "sym" ? "" : "num"}" data-k="${k}">${l}${k === sortKey ? (dir < 0 ? " ↓" : " ↑") : ""}</th>`).join("")}<th></th></tr>` +
      rows.map((r) => `<tr style="cursor:pointer" data-s="${esc(r.sym)}">
        <td><b>${esc(r.sym)}</b>${banTag(r.sym)}${caTag(r.ca)}</td><td class="num">${num(MCX && r.fut != null ? r.fut : r.spot)}</td><td class="num">${num(r.scanPct)}%</td>
        <td class="num">${signed(r.dPrevSnap)}</td><td class="num">${signed(r.dIntraday)}</td><td class="num">${signed(r.dPrevDay)}</td>
        <td class="num">${num(r.atmIv, 1)}</td><td class="num">${signed(r.dIvPrevDay, 1)}</td>
        <td style="width:90px"><div class="bar" style="width:${((r.scanPct || 0) / maxPct) * 80}px"></div></td></tr>`).join("") ||
      `<tr><td class="empty" colspan="9">Nothing matches.</td></tr>`;
    $("#chT").querySelectorAll("th.sort").forEach((th) => (th.onclick = () => {
      dir = sortKey === th.dataset.k ? -dir : th.dataset.k === "sym" ? 1 : -1;
      sortKey = th.dataset.k; draw();
    }));
    $("#chT").querySelectorAll("tr[data-s]").forEach((tr) => (tr.onclick = (e) => { if (!e.target.closest("a")) location.hash = `#/history/${encodeURIComponent(tr.dataset.s)}`; }));
  }
  $("#q").oninput = (e) => { q = e.target.value.trim().toUpperCase(); draw(); };
  // a count: only its underlyings, biggest move first, search and type cleared so the list matches the number;
  // clicked again: back to all
  function showMove(d) {
    move = d; sortKey = key; dir = d ? -d : -1;
    q = $("#q").value = ""; filter = "all";
    app.querySelectorAll(".chips button").forEach((x) => x.classList.toggle("on", x.dataset.f === "all"));
    draw();
  }
  app.querySelectorAll(".stats .cnt").forEach((b) => (b.onclick = () => {
    if (move === +b.dataset.d) { showMove(0); return; }
    showMove(+b.dataset.d);
    $("#chCard").scrollIntoView({ behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth", block: "start" });
  }));
  app.querySelectorAll(".chips button").forEach((b) => (b.onclick = () => {
    filter = b.dataset.f; app.querySelectorAll(".chips button").forEach((x) => x.classList.toggle("on", x === b)); draw();
  }));
  draw();
}

// ------------------------------------------------------------------ F&O ban: delta changes of the banned stocks
async function banPage(arg) {
  const B = S.ban, title = "<h1>F&amp;O ban: delta changes</h1>";
  if (!B?.scrips.length) {
    app.innerHTML = `${title}<div class="card empty">${MCX ? "The F&amp;O ban applies to NSE stocks. Switch to NSE above."
      : B ? `No stocks in the F&amp;O ban for ${iso2date(B.tradeDate)}.` : "NSE's ban list isn't loaded yet."}</div>`;
    return;
  }
  const b = banOf(arg) || B.scrips[0];
  const c = S.meta.underlyings.some((u) => u.sym === b.sym) ? await loadContracts(contractCache.latest, false, b.sym) : { spot: null, options: [] };
  const exps = [...new Set(c.options.map((o) => o.pe))].sort();
  let pe = exps.includes(selectedExpiry) ? selectedExpiry : exps.find((x) => !isBse(b.sym, x)) || exps[0], kind = "all", near = true;
  app.innerHTML = `${title}
    <p class="lede">Stocks in NSE's F&amp;O ban list for <b>${iso2date(B.tradeDate)}</b>, and how each option's delta has moved since the
      ban began. Deltas are from NSE Clearing's SPAN files; latest: <b>${iso2date(B.spanDate)} ${SNAP[B.snap] || B.snap}</b>. During a ban, trades
      must bring the net delta in the stock closer to zero by the end of the day.</p>
    <div class="stats banlist">${B.scrips.map((x) => `<a class="stat${x === b ? " on" : ""}" href="#/ban/${encodeURIComponent(x.sym)}">
      <div class="n">${esc(x.sym)}</div><div class="l">In ban ${banSince(x)}${x.since === B.tradeDate ? ' <span class="dchg big">new</span>' : ""}</div></a>`).join("")}</div>
    <div class="card"><h2>${esc(b.sym)}</h2>
      <p class="hint" style="margin-top:0">Price ${[b.base && `${num(b.base.spot)} before the ban (${iso2date(b.base.date)} close)`, b.prev && b.prev.date !== b.base?.date && `${num(b.prev.spot)} at the previous close (${iso2date(b.prev.date)})`,
        `<b>${num(c.spot)}</b> now`].filter(Boolean).join(" → ")}${b.base && c.spot ? ` · ${priceChg(c.spot, b.base.spot)} since the ban began` : ""}. A future's delta is always 1.</p>
      <div class="toolbar">
        <select id="bPe" aria-label="Expiry" style="width:auto">${exps.map((x) => `<option value="${x}"${x === pe ? " selected" : ""}>${pe2date(x)}${isBse(b.sym, x) ? " · BSE" : ""}</option>`).join("")}</select>
        <div class="chips" id="bKind"><button data-k="all" class="on">All</button><button data-k="C">Calls</button><button data-k="P">Puts</button></div>
        <label class="chk"><input type="checkbox" class="switch" role="switch" id="bNear" checked> Only deltas from 0.05 to 0.95</label>
        <input id="bQ" type="search" inputmode="search" autocomplete="off" placeholder="Search strike, e.g. 1760 or 1760 CE" aria-label="Search options by strike" style="flex:1;min-width:180px;max-width:280px">
      </div>
      <div class="scroll"><table id="bT" class="compact"></table></div>
      <p class="hint"><span class="dchg gain">▲ +0.0100</span> delta increased &nbsp; <span class="dchg loss">▼ -0.0100</span> delta decreased &nbsp; <span class="dchg gain big">▲ +0.0500</span> <span class="dchg loss big">▼ -0.0500</span> by 0.05 or more &nbsp; – not listed then.
        A put's delta is negative, so a decrease (say -0.40 to -0.45) means it moves more with the price.</p></div>`;
  let q = "";
  function draw() {
    // search: a strike (or its start: "17" finds 1700, 1720, ...), optionally with CE / PE; it overrides the delta range
    const qs = q.toUpperCase().replace(/,/g, ""), qk = (qs.match(/\d+(?:\.\d+)?/) || [""])[0], qo = /\b(CE|C|CALLS?)\b/.test(qs) ? "C" : /\b(PE|P|PUTS?)\b/.test(qs) ? "P" : "";
    const rows = c.options.filter((o) => o.pe === pe && (kind === "all" || o.o === kind) && (!qo || o.o === qo)
      && (qk ? String(strk(o.k)).replace(/,/g, "").startsWith(qk) : !near || (Math.abs(o.d) >= 0.05 && Math.abs(o.d) <= 0.95)))
      .sort((x, y) => x.k - y.k || x.o.localeCompare(y.o));
    $("#bT").innerHTML = `<tr><th>Option</th><th class="num">Price</th><th class="num">Delta before ban</th><th class="num">Delta prev close</th><th class="num">Delta now</th>
      <th class="num">Change since ban began</th><th class="num">Change vs prev close</th></tr>` + (rows.map((o) => {
      const [was, prev] = b.deltas[banKey(o.o, o.pe, o.k)] || [];
      return `<tr><td><b>${strk(o.k)}</b> ${o.o === "C" ? "CE" : "PE"}</td><td class="num">${num(o.p)}</td><td class="num">${num(was, 4)}</td><td class="num">${num(prev, 4)}</td>
        <td class="num"><b>${dTxt(o.d)}</b></td><td class="num">${deltaChg(o.d, was)}</td><td class="num">${deltaChg(o.d, prev)}</td></tr>`;
    }).join("") || `<tr><td class="empty" colspan="7">${q ? `No ${esc(pe2date(pe))} option matches “${esc(q)}”.` : "No options to show."}</td></tr>`);
  }
  $("#bPe").onchange = (e) => { pe = e.target.value; draw(); };
  $("#bQ").oninput = (e) => { q = e.target.value.trim(); draw(); };
  $("#bNear").onchange = (e) => { near = e.target.checked; draw(); };
  document.querySelectorAll("#bKind button").forEach((x) => (x.onclick = () => {
    kind = x.dataset.k; document.querySelectorAll("#bKind button").forEach((y) => y.classList.toggle("on", y === x)); draw();
  }));
  draw();
}

// ------------------------------------------------------------------ begin of day vs begin of day
async function bodPage() {
  let bod;
  try { bod = await getJSON("bod/latest.json"); }
  catch {
    app.innerHTML = `<div class="card empty">BOD vs BOD needs a begin-of-day SPAN file for each of two trading days.
      ${MCX ? 'Upload File ID 1 for each date. <a href="https://www.mcxccl.com/risk-management/daily-span-risk-parameter-file">MCX Clearing SPAN files</a>.' : ""}</div>`;
    return;
  }
  // Expiry navigator: each underlying's near, next or far-month future, compared with the same contract in the
  // previous BOD. A date chosen in the top bar's expiry filter takes precedence: that contract, whichever month.
  const MONTH_NAMES = ["Near month", "Next month", "Far month"];
  const months = bod.months || [bod.rows];
  let month = 0;
  try { month = Math.min(+localStorage.getItem(`span-bod-month-${EX}`) || 0, months.length - 1); } catch {}
  const rowsFor = (m) => (selectedExpiry
    ? Object.values(Object.fromEntries(months.flat().filter((r) => r.futExpiry === selectedExpiry).map((r) => [r.sym, r])))
    : months[m] || []);
  // contracts with no margin on either day (no lot size, e.g. BSE index futures in NSE Clearing's file) are left out.
  // spanChg + restChg = totalChg: the margin change split into SPAN and exposure (MCX: ELM and other margins)
  const sub = (a, b) => (a != null && b != null ? b - a : null);
  bod = { ...bod, rows: rowsFor(month).filter((r) => r.total != null || r.totalPrev != null).map((r) => {
    const spanChg = sub(r.spanLotPrev, r.spanLot);
    // margin as a share of price: SPAN % + exposure % (ELM % on MCX), so a price move alone doesn't show as a change
    const mPct = r.spanPct != null && r.expPct != null ? r.spanPct + r.expPct : null;
    const mPctPrev = r.spanPctPrev != null && r.expPctPrev != null ? r.spanPctPrev + r.expPctPrev : null;
    return { ...r, spanChg, restChg: r.totalChg != null && spanChg != null ? r.totalChg - spanChg : null, mPct, mPctChg: sub(mPctPrev, mPct) };
  }) };
  const REST = MCX ? "ELM + other" : EXPO;
  const d1 = iso2date(bod.prevDate), d2 = iso2date(bod.date);
  const monthLabel = selectedExpiry ? `future expiring ${pe2date(selectedExpiry)}` : `${MONTH_NAMES[month].toLowerCase()} future`;
  // the top boxes, two ways: margin per lot in rupees (moves with the price too) and SPAN + exposure % of price
  const moved = (r, k, d) => r[k] != null && r[k] * d > 0.005; // d: 1 up, -1 down
  const tally = (k) => {
    const w = bod.rows.filter((r) => r[k] != null), by = [...w].sort((a, b) => b[k] - a[k]);
    return { k, ups: w.filter((r) => moved(r, k, 1)).length, downs: w.filter((r) => moved(r, k, -1)).length,
      rise: by[0]?.[k] > 0.005 ? by[0] : null, fall: by.at(-1)?.[k] < -0.005 ? by.at(-1) : null };
  };
  const TR = tally("totalChgPct"), TP = tally("mPctChg");
  const MP = `SPAN + ${MCX ? "ELM" : "exp"} %`;
  // summary: one row per way of measuring, Up / Down / Biggest rise / Biggest fall across
  const who = (x, k, unit) => (x ? `<b>${esc(x.sym)}</b> ${signed(x[k], 2, unit)}${caTag(x.ca)}` : '<span class="muted">none</span>');
  // the counts are buttons: each lists its underlyings in the table below
  const cnt = (t, label, d) => { const n = d > 0 ? t.ups : t.downs, w = d > 0 ? "up" : "down";
    return n ? `<button class="cnt ${w}" data-k="${t.k}" data-d="${d}" data-l="${esc(label)}" data-n="${n}" aria-pressed="false" title="List the ${n} with ${esc(label)} ${w}">${n}</button>` : `<span class="${w}">0</span>`; };
  const sumRow = (t, label, hint, unit) => `<div class="row"><div class="h" title="${hint}">${label}</div>
    <div class="c" data-h="Up">${cnt(t, label, 1)}</div><div class="c" data-h="Down">${cnt(t, label, -1)}</div>
    <div class="c w" data-h="Biggest rise">${who(t.rise, t.k, unit)}</div><div class="c w" data-h="Biggest fall">${who(t.fall, t.k, unit)}</div></div>`;
  const pchg = (x) => (x == null ? '<span class="muted">–</span>'
    : `<span class="${x > 0 ? "gain" : x < 0 ? "loss" : "muted"}">${x > 0 ? "+" : ""}${num(x)}%</span>`);
  const money = (x) => (x == null ? "–" : inr(x));
  const moneyChg = (x) => (x == null ? '<span class="muted">–</span>'
    : `<span class="${x > 0 ? "up" : x < 0 ? "down" : "muted"}">${x > 0 ? "+" : x < 0 ? "−" : ""}${inr(Math.abs(x))}</span>`);
  let filter = "all", q = "", sortKey = "mPctChg", dir = -1, move = null; // move: the count clicked, {k, d, l, n}
  // corporate actions of F&O stocks with an ex-date from the previous BOD onwards (NSE's daily bc file)
  let caLine = "";
  if (!MCX) {
    try {
      const ca = (await getJSON("corporate_actions.json")).actions.filter((a) => a.exDate > bod.prevDate);
      if (ca.length) caLine = `<p class="hint" style="margin:8px 0 0"><b>Corporate actions</b> (ex-date; <span class="ca">CA</span>
        marks them; for a bonus, split or consolidation the comparison uses adjusted previous-day prices and the current published lot size):
        ${ca.map((a) => `${esc(a.sym)} ${iso2date(a.exDate)} · ${esc(a.purpose)}`).join(" &nbsp;|&nbsp; ")}</p>`;
    } catch { /* list not built yet */ }
  }

  app.innerHTML = `
    <div class="toolbar" style="justify-content:space-between">
      <div><h1>Begin of day vs begin of day</h1>
      <p class="lede" style="margin:0">Each underlying in <b>Today BOD</b> <span class="muted">(${d2})</span> compared with
        <b>Prev day BOD</b> <span class="muted">(${d1})</span>: ${XN}'s first SPAN file of each trading day. Margin is for one lot of the ${monthLabel}, short, the same contract on both days:
        SPAN plus ${MCX ? "ELM, tender, additional, special and delivery margins (futures price × that day's rates from MCX's daily margin file)" : "exposure (futures price × that day's exposure rate)"}.</p></div>
      <a class="btn" href="${API}exports/bod_vs_bod.csv" download="bod_vs_bod_${bod.prevDate}_to_${bod.date}.csv">${selectedExpiry ? "Download full CSV" : "Download CSV"}</a>
    </div>
    ${caLine}
    ${MCX && (!bod.prevMarginFile || !bod.marginFile) ? `<p class="hint">Daily Margin CSV missing for
      ${[!bod.prevMarginFile && d1, !bod.marginFile && d2].filter(Boolean).join(" and ")}.
      Those figures use the configured ELM and omit tender, additional, special and delivery margins.</p>` : ""}
    <div class="bodsum">
      <div class="row head"><div></div><div>Up</div><div>Down</div><div>Biggest rise</div><div>Biggest fall</div></div>
      ${sumRow(TR, "Margin ₹ / lot", "Rupee margin on one lot. Moves with the price as well as with SPAN and exposure rates", "%")}
      ${sumRow(TP, MP, `${MP} of price: changes only when the exchange's rates change`, " pp")}
    </div>
    <div class="card" id="bodCard">
      <div class="toolbar" style="margin-bottom:10px">
        <span class="muted" style="font-size:13px">Futures expiry</span>
        <div class="chips" id="bodMonth">${selectedExpiry
          ? `<button class="on" disabled>${pe2date(selectedExpiry)}</button><button id="bodAll" title="Clear the expiry filter in the top bar">Show by month</button>`
          : MONTH_NAMES.map((n, i) => `<button data-m="${i}" class="${i === month ? "on" : ""}" ${(months[i] || []).length ? "" : 'disabled title="No contracts to compare yet: the previous BOD has no data for this month"'}>${n}</button>`).join("")}</div>
      </div>
      <div class="toolbar">
        <input id="q" placeholder="Search symbol…">
        <div class="chips"><button data-f="all" class="on">All</button><button data-f="index">Indices</button><button data-f="stock">${MCX ? "Commodities" : "Stocks"}</button></div>
        <span class="muted" style="font-size:12px">pp = percentage points. Margin rising is red. Click a row for its history.</span>
      </div>
      <div id="bodMove" class="bodmove" hidden></div>
      <div class="scroll" id="bodBox"><table id="bodT" class="compact pin1"></table></div>
    </div>`;

  const idx = new Set(S.meta.underlyings.filter((u) => u.index).map((u) => u.sym));
  // margins first, so the key figures are visible without scrolling; headings wrap onto two lines
  const cols = () => [
    ["sym", "Symbol"], ["totalPrev", "Margin/lot<br>Prev day BOD"], ["total", "Margin/lot<br>Today BOD"],
    ["totalChg", "Margin<br>chg"], ["totalChgPct", "Margin<br>chg %"], ["mPct", `SPAN + ${MCX ? "ELM" : "exp"}<br>%`], ["mPctChg", `SPAN + ${MCX ? "ELM" : "exp"}<br>chg`],
    ["price", MCX ? "Futures<br>price" : "Price"], ["priceChgPct", "Price<br>chg"], ["spanPct", "SPAN<br>%"], ["spanPctChg", "SPAN<br>chg"],
    ["expPct", `${EXPO}<br>%`], ["iv", "ATM<br>IV %"], ["ivChg", "IV<br>chg"],
  ];
  function draw() {
    let rows = bod.rows.filter((r) => (filter === "all" || (filter === "index") === idx.has(r.sym)) && r.sym.includes(q)
      && (!move || moved(r, move.k, move.d)));
    app.querySelectorAll(".bodsum .cnt").forEach((b) => b.setAttribute("aria-pressed", String(!!move && b.dataset.k === move.k && +b.dataset.d === move.d)));
    const mv = $("#bodMove");
    mv.hidden = !move;
    if (move) {
      mv.innerHTML = `<span>Showing <b>${rows.length === move.n ? move.n : `${rows.length} of ${move.n}`}</b> with <b>${esc(move.l)}</b>
        <b class="${move.d > 0 ? "up" : "down"}">${move.d > 0 ? "up" : "down"}</b></span> <button class="linkbtn" id="bodMoveX">Show all</button>`;
      $("#bodMoveX").onclick = () => showMove(null);
    }
    rows.sort((a, b) => (sortKey === "sym" ? dir * a.sym.localeCompare(b.sym) : dir * ((a[sortKey] ?? -1e15) - (b[sortKey] ?? -1e15))));
    $("#bodT").innerHTML = `<tr>${cols().map(([k, l]) => `<th class="sort ${k === "sym" ? "" : "num"}" data-k="${k}">${l}${k === sortKey ? (dir < 0 ? " ↓" : " ↑") : ""}</th>`).join("")}</tr>` +
      rows.map((r) => {
        const tags = [r.futExpiry ? `<span class="muted" title="Futures contract compared">${pe2date(r.futExpiry).replace(/ \d{4}$/, "")}</span>` : "",
          r.lot ? `<span class="muted">×${r.lot}</span>` : "", caTag(r.ca).trim(),
          r.adjFactor ? `<span class="muted" title="Prev day BOD adjusted as NSE adjusts the contracts: prices ÷ ${r.adjFactor}, today's lot. Unadjusted prev BOD price: ${num(r.pricePrevRaw)}">prev BOD ÷${num(r.adjFactor, r.adjFactor % 1 ? 2 : 0)}</span>` : ""].filter(Boolean).join(" ");
        const expiry = ""
          + (r.rolledFrom ? `<br><span class="muted" style="font-size:11px" title="The previous BOD's nearest contract (${pe2date(r.rolledFrom)}) has rolled off, so the same contract as today is compared">rolled from ${pe2date(r.rolledFrom)}</span>` : "")
          + (r.contractChanged ? `<br><span class="up" style="font-size:11px" title="Different contracts on the two days (prev BOD: ${r.futExpiryPrev ? pe2date(r.futExpiryPrev) : "–"}); the previous day has no data for today's contract, so this change mixes two contracts">different contract</span>` : "");
        return `<tr style="cursor:pointer" data-s="${esc(r.sym)}">
        <td><b>${esc(r.sym)}</b>${tags ? `<div class="tags">${tags}</div>` : ""}${expiry ? `<div class="tags">${expiry.replace(/^<br>/, "").replaceAll("<br>", " ")}</div>` : ""}</td>
        <td class="num">${money(r.totalPrev)}</td><td class="num"><b>${money(r.total)}</b></td>
        <td class="num" title="${r.spanChg != null && r.restChg != null ? `SPAN ${r.spanChg < 0 ? "−" : "+"}${inr(Math.abs(r.spanChg))} · ${REST} ${r.restChg < 0 ? "−" : "+"}${inr(Math.abs(r.restChg))}` : ""}">${moneyChg(r.totalChg)}</td>
        <td class="num">${signed(r.totalChgPct, 2, "%")}</td>
        <td class="num">${r.mPct != null ? num(r.mPct) + "%" : "–"}</td><td class="num"><b>${signed(r.mPctChg, 2, " pp")}</b></td>
        <td class="num">${num(r.price)}</td><td class="num">${pchg(r.priceChgPct)}</td>
        <td class="num">${num(r.spanPct)}%</td><td class="num">${signed(r.spanPctChg, 2, " pp")}</td>
        <td class="num">${r.expPct != null ? num(r.expPct) + "%" : "–"}${r.expPctPrev != null && r.expPct !== r.expPctPrev
          ? `<br><span class="muted" style="font-size:11px">was ${num(r.expPctPrev)}%</span>` : ""}</td>
        <td class="num">${num(r.iv, 1)}</td><td class="num">${signed(r.ivChg, 2, " pp")}</td></tr>`;
      }).join("") ||
      `<tr><td class="empty" colspan="${cols().length}">Nothing matches.</td></tr>`;
    edgeFade($("#bodBox"));
    app.querySelectorAll("#bodMonth button[data-m]").forEach((b) => (b.onclick = () => {
      try { localStorage.setItem(`span-bod-month-${EX}`, b.dataset.m); } catch {}
      bodPage();
    }));
    const all = $("#bodAll");
    if (all) all.onclick = () => setExpiry("");
    $("#bodT").querySelectorAll("th.sort").forEach((th) => (th.onclick = () => {
      dir = sortKey === th.dataset.k ? -dir : th.dataset.k === "sym" ? 1 : -1;
      sortKey = th.dataset.k; draw();
    }));
    $("#bodT").querySelectorAll("tr[data-s]").forEach((tr) => (tr.onclick = () => (location.hash = `#/history/${encodeURIComponent(tr.dataset.s)}`)));
  }
  $("#q").oninput = (e) => { q = e.target.value.trim().toUpperCase(); draw(); };
  // a count: only its underlyings, biggest move first, search and type cleared so the list matches the number;
  // clicked again: back to all
  function showMove(m) {
    move = m; sortKey = m ? m.k : "mPctChg"; dir = m ? -m.d : -1;
    q = $("#q").value = ""; filter = "all";
    app.querySelectorAll(".chips button[data-f]").forEach((x) => x.classList.toggle("on", x.dataset.f === "all"));
    draw();
  }
  app.querySelectorAll(".bodsum .cnt").forEach((b) => (b.onclick = () => {
    const { k, d, l, n } = b.dataset;
    if (move && move.k === k && move.d === +d) { showMove(null); return; }
    showMove({ k, d: +d, l, n: +n });
    $("#bodCard").scrollIntoView({ behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth", block: "start" });
  }));
  app.querySelectorAll(".chips button[data-f]").forEach((b) => (b.onclick = () => {
    filter = b.dataset.f; app.querySelectorAll(".chips button[data-f]").forEach((x) => x.classList.toggle("on", x === b)); draw();
  }));
  draw();
}

// ------------------------------------------------------------------ history
let chart = null, schart = null, pchart = null;
async function historyPage(sym) {
  sym = (sym || (MCX ? "GOLD" : "NIFTY")).toUpperCase();
  const allRows = await getJSON(`history/${encodeURIComponent(sym)}.json`);
  const dates = [...new Set(allRows.flatMap((r) =>
    [r.futExpiry, ...Object.keys(r.futuresByExpiry || {})]).filter((date) => /^\d{8}$/.test(date)))].sort();
  const controls = `<div class="toolbar">
    <div><label for="hU">Underlying</label><input id="hU" list="uList2" value="${esc(sym)}"></div>
    <div><label for="hExpiry">Futures expiry</label><select id="hExpiry"><option value="">All expiries</option>
      ${[...new Set([...dates, ...(selectedExpiry ? [selectedExpiry] : [])])].sort()
        .map((date) => `<option value="${date}"${date === selectedExpiry ? " selected" : ""}>${pe2date(date)}</option>`).join("")}
    </select></div>
    <datalist id="uList2">${S.meta.underlyings.map((u) => `<option value="${esc(u.sym)}">`).join("")}</datalist>
  </div>`;
  function bindHistoryControls() {
    $("#hU").onchange = (e) => { location.hash = `#/history/${encodeURIComponent(e.target.value.trim().toUpperCase())}`; };
    $("#hExpiry").onchange = (e) => setExpiry(e.target.value);
  }
  const history = selectedExpiry ? allRows.flatMap((r) => {
    if (r.futExpiry === selectedExpiry) return [r];
    const future = r.futuresByExpiry?.[selectedExpiry];
    if (!future) return [];
    return [{ ...r, ...future, futExpiry: selectedExpiry, expPct: future.expPct ?? null, othPct: future.othPct ?? 0 }];
  }) : MCX && !S.histDelivery ? allRows.map(skipDelivery) : allRows;
  // the switch shows only where it changes something; the first file of the latest such period explains it
  const inDelivery = MCX && !selectedExpiry ? allRows.map(skipDelivery).filter((r) => r.skipped) : [];
  const since = inDelivery.find((r) => r.skipped === inDelivery.at(-1).skipped);
  if (!history.length) {
    if (chart) { chart.remove(); chart = null; }
    if (schart) { schart.remove(); schart = null; }
    if (pchart) { pchart.remove(); pchart = null; }
    app.innerHTML = `<div class="card"><h1>${esc(sym)} margin history</h1>
      <p>No saved futures snapshots match this expiry.</p>${controls}</div>`;
    bindHistoryControls();
    return;
  }
  const adjusted = history.some((r) => r.adjFactor);
  const rows = history.map((r) => {
    if (!r.adjFactor) return r;
    const row = { ...r };
    for (const key of ["spot", "fut", "futScanShort"]) {
      if (row[key] != null) row[key] /= row.adjFactor;
    }
    return row;
  });
  const lot = rows.length && rows.at(-1).futExpiry ? lotFor(sym, rows.at(-1).futExpiry) : null;
  const last = rows.at(-1);
  // last file of each day, oldest first: used for day-on-day price change
  const daily = [...rows.reduce((m, r) => m.set(r.date, r), new Map()).values()];
  const prevDay = daily.length > 1 ? daily.at(-2) : null;
  // margin on one short near-month future, per lot: SPAN + exposure (futures price x that day's exposure rate)
  const L = lot || 1, per = lot ? "lot" : "unit";
  const spanL = (r, units = L) => (r.futScanShort != null ? r.futScanShort * units : null);
  const expL = (r, units = L) => (r.fut != null && r.expPct != null ? (r.fut * r.expPct) / 100 * units : null);
  const othL = (r, units = L) => (r.fut != null && r.othPct ? (r.fut * r.othPct) / 100 * units : 0); // MCX: tender + additional + special + delivery
  const totL = (r, units = L) => {
    const span = spanL(r, units), exposure = expL(r, units);
    return span != null && exposure != null ? span + exposure + othL(r, units) : null;
  };
  const rupees = (x) => (x == null ? "–" : inr(x));
  // MCX: the file's "spot" is a reference price MCX rarely updates (GOLD's stayed 1,24,550 for days), and each futures
  // expiry has its own price scan. So on MCX, price and SPAN % follow the futures contract shown; SPAN % then equals
  // MCX's "Initial Margin(%)" for that contract. NSE keeps the underlying's price and price-scan %.
  const px = (r) => (r ? (MCX && r.fut != null ? r.fut : r.spot) : null);
  const spanPct = (r) => (MCX && r.fut && r.futScanShort != null ? (r.futScanShort / r.fut) * 100 : r.scanPct);
  // change vs the previous file: on MCX only between files of the same futures contract (not across a roll-over)
  const chgPrev = (r, prev) => (MCX && prev && prev.futExpiry !== r.futExpiry ? '<span class="muted">roll</span>' : priceChg(px(r), px(prev)));
  const PRICE = MCX ? "Futures price" : "Price";
  app.innerHTML = `
    <div class="toolbar" style="justify-content:space-between">
      <div><h1>${esc(sym)} margin history</h1>
      <p class="lede" style="margin:0">Margin on one ${lot ? `lot (${lot} units)` : "unit"} of the ${selectedExpiry ? `future expiring ${pe2date(selectedExpiry)}` : "near-month future"} (SPAN + ${MCX ? "ELM + tender, additional, special and delivery margins" : "exposure"}),
      SPAN as a share of price, and ${MCX ? "the futures price" : "the underlying's price"}, across ${rows.length} SPAN file${rows.length === 1 ? "" : "s"} over
      ${daily.length} trading day${daily.length === 1 ? "" : "s"}. Every SPAN file of each day: begin of day, intraday updates${MCX ? "" : " and end of day"}.</p>
      ${adjusted ? '<p class="hint">Charts and price changes are adjusted for bonuses, splits and consolidations. The table shows the original SPAN snapshot price and estimates pre-action lots from the current exchange lot and adjustment factor.</p>' : ""}</div>
      ${controls}
    </div>
    <div class="stats" style="margin-top:16px">
      <div class="stat"><div class="l">SPAN % of ${MCX ? "futures price" : "price"}</div><div class="n">${num(spanPct(last))}%</div></div>
      <div class="stat"><div class="l">Short future margin / ${per}${last.futExpiry ? ` · ${pe2date(last.futExpiry)} expiry` : ""}</div><div class="n">${rupees(totL(last) ?? spanL(last))}</div>
        <div class="s muted">SPAN ${rupees(spanL(last))} + ${MCX ? "ELM" : "exposure"} ${rupees(expL(last))}${last.expPct != null ? ` (${num(last.expPct, 2)}%)` : ""}${othL(last) ? ` + tender/add'l/special/delivery ${rupees(othL(last))} (${num(last.othPct, 2)}%)` : ""}</div></div>
      <div class="stat"><div class="l">ATM IV (${last.ivExpiry ? pe2date(last.ivExpiry) : "–"})</div><div class="n">${num(last.atmIv, 1)}%</div></div>
      <div class="stat"><div class="l">${PRICE}</div><div class="n">${num(px(last))}</div>
        <div class="s">${prevDay ? `${chgPrev(last, prevDay)} <span class="muted">vs ${iso2date(prevDay.date)}</span>` : '<span class="muted">no earlier day yet</span>'}</div></div>
    </div>
    <div class="card"><div class="toolbar"><div class="chips"><button data-m="d">Daily (last file each day)</button><button data-m="a">Every file</button></div>
      ${since ? `<label class="chk"><input type="checkbox" class="switch" role="switch" id="hDel"${S.histDelivery ? " checked" : ""}> Include tender and delivery period</label>` : ""}</div>
      ${since ? `<p class="hint" style="margin-top:0">${S.histDelivery
        ? `The jump from ${iso2date(since.date)} is the tender and delivery margin on the expiring ${pe2date(since.skipped)} contract. It applies only to positions still open in that contract.`
        : `From ${iso2date(since.date)} this follows the ${pe2date(since.futExpiry)} contract, because tender and delivery margins began on the expiring ${pe2date(since.skipped)} one. If you hold an expiring contract, its margin is higher than shown here.`}</p>` : ""}
      <div class="chart-title"><span class="key key-total"></span>Total margin / ${per} <span class="key key-span"></span>SPAN / ${per}
        <span class="muted">· ${MCX ? "ELM and other margins" : "exposure"} = the gap between the two</span></div><div id="chart"></div>
      <div class="chart-title">SPAN % of ${MCX ? "futures price" : "price"}</div><div id="schart"></div>
      <div class="chart-title">${esc(sym)} ${MCX ? "futures price" : "price"}</div><div id="pchart"></div></div>
    <div class="card scroll"><table id="hT"></table></div>`;

  bindHistoryControls();
  $("#hT").innerHTML = `<tr><th>Date</th><th>File</th><th>Futures expiry</th><th class="num">Lot size</th><th class="num">${MCX ? "Futures price" : "Snapshot price"}</th><th class="num">${MCX ? "Chg vs prev file" : "Adjusted chg vs prev file"}</th><th class="num">SPAN %</th>
      <th class="num">Fut SPAN / ${per}</th><th class="num">${EXPO} %</th><th class="num">${EXPO} / ${per}</th>
      <th class="num">Total margin / ${per}</th><th class="num">ATM IV %</th></tr>` +
    rows.map((r, i) => {
      const raw = history[i], prev = rows[i - 1];
      const rowLot = lot ? (raw.adjFactor ? Math.max(1, Math.round(lot / raw.adjFactor)) : lotFor(sym, raw.futExpiry ?? "") || lot) : null;
      const units = rowLot || 1;
      return `<tr><td>${iso2date(r.date)}${r.ca && (!prev || prev.date !== r.date) ? caTag(r.ca) : ""}</td>
        <td>${SNAP[r.snap] || r.snap}</td><td>${r.futExpiry ? pe2date(r.futExpiry) : "–"}</td><td class="num">${rowLot ?? "–"}</td><td class="num">${num(px(raw))}</td>
        <td class="num">${chgPrev(r, prev)}</td><td class="num">${num(spanPct(r))}%</td>
        <td class="num">${rupees(spanL(raw, units))}</td><td class="num">${r.expPct != null ? num(r.expPct) + "%" : "–"}</td>
        <td class="num">${rupees(expL(raw, units))}</td><td class="num"><b>${rupees(totL(raw, units))}</b></td>
        <td class="num">${num(r.atmIv, 1)}</td></tr>`;
    }).reverse().join("");

  const draw = (mode) => {
    const el = $("#chart");
    if (chart) { chart.remove(); chart = null; }
    if (schart) { schart.remove(); schart = null; }
    if (pchart) { pchart.remove(); pchart = null; }
    if (!window.LightweightCharts) { el.innerHTML = `<div class="empty">Chart library didn't load (offline?).</div>`; return; }
    const pts = mode === "d" ? daily : rows;
    // Lightweight Charts needs strictly increasing times. In "every file" mode each file gets a one-minute slot after
    // midnight of its day, in file order. These are placeholders, never shown: the axis shows only dates and the
    // crosshair shows the file's name (Begin day, Intraday 2...).
    const labels = new Map();
    let prevDate = null, slot = 0;
    const times = pts.map((r) => {
      if (mode === "d") return r.date;
      slot = r.date === prevDate ? slot + 1 : 0; prevDate = r.date;
      const t = Date.UTC(+r.date.slice(0, 4), +r.date.slice(5, 7) - 1, +r.date.slice(8, 10), 0, slot) / 1000;
      labels.set(t, `${iso2date(r.date)} · ${SNAP[r.snap] || r.snap}`);
      return t;
    });
    const tm = (r) => times[pts.indexOf(r)];
    const dayOf = (t) => (typeof t === "number" ? new Date(t * 1000).toISOString().slice(0, 10)
      : typeof t === "string" ? t : `${t.year}-${String(t.month).padStart(2, "0")}-${String(t.day).padStart(2, "0")}`);
    // in "every file" mode, step lines: each file's value holds until the next file replaces it
    const shape = mode === "d" ? {} : { lineType: 1 };
    // TradingView's attribution logo (required by the chart library's licence) is kept once, on the bottom chart
    const make = (id, logo = false) => LightweightCharts.createChart($(id), {
      autoSize: true,
      layout: { background: { color: "transparent" }, textColor: cssVar("--dim"), fontFamily: getComputedStyle(document.body).fontFamily, attributionLogo: logo },
      grid: { vertLines: { visible: false }, horzLines: { color: cssVar("--line") } },
      // one price scale per chart, all the same width, so the dates line up across the three charts
      leftPriceScale: { visible: false },
      rightPriceScale: { borderVisible: false, minimumWidth: 96, scaleMargins: { top: 0.12, bottom: 0.08 } },
      timeScale: { borderColor: cssVar("--line"), timeVisible: false, fixLeftEdge: true, fixRightEdge: true,
        // dates only: in "every file" mode only a day's first file (slot 0, i.e. midnight) gets a label
        tickMarkFormatter: (t) => { if (typeof t === "number" && t % 86400) return ""; const d = dayOf(t); return `${+d.slice(8, 10)} ${MONTHS[+d.slice(5, 7) - 1][0]}${MONTHS[+d.slice(5, 7) - 1].slice(1).toLowerCase()}`; } },
      localization: { timeFormatter: (t) => labels.get(t) || iso2date(dayOf(t)) },
      crosshair: { horzLine: { visible: false, labelVisible: false } },
      handleScroll: { vertTouchDrag: false },
    });
    const money = { type: "custom", minMove: 1, formatter: (v) => "₹" + Math.round(v).toLocaleString("en-IN") };
    const data = (f) => pts.filter((r) => f(r) != null).map((r) => ({ time: tm(r), value: f(r) }));

    // 1. margin per lot: total (solid) and SPAN (dashed); the gap between them is exposure / ELM and other margins
    chart = make("#chart");
    chart.addLineSeries({ color: cssVar("--ink"), lineWidth: 2, priceFormat: money, priceLineVisible: false, ...shape }).setData(data(totL));
    chart.addLineSeries({ color: cssVar("--dim"), lineWidth: 2, lineStyle: 2, priceFormat: money, priceLineVisible: false, ...shape }).setData(data(spanL));

    // 2. SPAN as % of price
    schart = make("#schart");
    const a = schart.addLineSeries({ color: cssVar("--accent"), lineWidth: 2, priceLineVisible: false, ...shape,
      priceFormat: { type: "custom", minMove: 0.01, formatter: (v) => v.toFixed(2) + "%" } });
    a.setData(data(spanPct));
    const caPts = pts.filter((r, i) => r.ca && spanPct(r) != null && (mode === "d" || !i || pts[i - 1].date !== r.date));
    if (caPts.length) a.setMarkers(caPts.map((r) => ({ time: tm(r), position: "aboveBar", color: cssVar("--exp"), shape: "arrowDown", text: "CA: " + r.ca })));

    // 3. price
    pchart = make("#pchart", true);
    const pData = data((r) => px(r) || null);
    const up = pData.length > 1 && pData.at(-1).value >= pData[0].value;
    pchart.addAreaSeries({ lineColor: cssVar(up ? "--down" : "--up"), lineWidth: 2, priceLineVisible: false, ...shape,
      topColor: cssVar(up ? "--down" : "--up") + "33", bottomColor: "transparent" }).setData(pData);

    // scroll, zoom and crosshair together
    const all = [chart, schart, pchart];
    all.forEach((c) => c.timeScale().fitContent());
    let syncing = false;
    all.forEach((from) => from.timeScale().subscribeVisibleLogicalRangeChange((r) => {
      if (syncing || !r) return;
      syncing = true; all.forEach((to) => to !== from && to.timeScale().setVisibleLogicalRange(r)); syncing = false;
    }));
  };
  const setMode = (m) => { S.histMode = m; app.querySelectorAll(".chips button").forEach((x) => x.classList.toggle("on", x.dataset.m === m)); draw(m); };
  app.querySelectorAll(".chips button").forEach((btn) => (btn.onclick = () => setMode(btn.dataset.m)));
  if ($("#hDel")) $("#hDel").onchange = (e) => { S.histDelivery = e.target.checked; historyPage(sym); };
  setMode(S.histMode || "d");
}

// ------------------------------------------------------------------ data & api
async function dataPage() {
  const files = await getJSON("exports/index.json");
  const base = new URL(API, location.href).href;
  app.innerHTML = `
    <h1>Data &amp; API</h1>
    <p class="lede">Everything on this site is plain JSON and CSV, free to use. No key needed, CORS open.
      ${S.meta.snapshots.length} SPAN files loaded, latest ${iso2date(S.meta.latest.date)} ${SNAP[S.meta.latest.snap]}
      (${XN} file created ${esc(S.meta.latest.created || "")}).</p>
    ${selectedExpiry ? `<div class="card"><h2>Contracts available for ${pe2date(selectedExpiry)}</h2>
      <p class="muted">Open a symbol's full contract file. Downloads below include all available expiries.</p>
      <div class="toolbar">${S.meta.underlyings.filter((u) => u.expiries?.includes(selectedExpiry))
        .map((u) => `<a href="${API}contracts/${encodeURIComponent(u.sym)}.json">${esc(u.sym)}</a>`).join(" · ") || "No current contracts for this expiry."}</div></div>` : ""}
    <div class="card"><h2>Downloads</h2><table>
      ${Object.entries(files).map(([f, d]) => `<tr><td><a href="${API}exports/${f}" download>${f}</a></td><td class="muted">${esc(d)}</td></tr>`).join("")}
    </table></div>
    <div class="card api"><h2>API</h2><p class="muted" style="margin-top:0">Base URL <code>${esc(base)}</code></p><table>
      <tr><td>meta.json</td><td class="muted">Latest file, list of loaded files, underlyings with expiries, exposure settings</td></tr>
      <tr><td>changes/latest.json</td><td class="muted">SPAN % per underlying and its change vs previous file, start of day and previous day</td></tr>
      <tr><td>bod/latest.json</td><td class="muted">Latest begin of day vs previous begin of day: price, SPAN %, futures SPAN + exposure margin per lot, ATM IV</td></tr>
      ${MCX ? "" : `<tr><td>ban.json</td><td class="muted">NSE's newest F&amp;O ban list: since when, and each contract's [delta before the ban, delta at the previous close]</td></tr>`}
      <tr><td>history/{SYMBOL}.json</td><td class="muted">Every loaded file for one underlying: price, price scan, SPAN %, near-month futures SPAN per unit, ATM IV</td></tr>
      <tr><td>contracts/{SYMBOL}.json</td><td class="muted">Latest file, every contract with price, delta, IV and its 16-scenario risk array (compact arrays)</td></tr>
      <tr><td>lots.json</td><td class="muted">${MCX ? "Lot sizes per expiry, in units of the quoted price (from config.json)" : "Lot sizes per expiry and contract month, from NSE's contract files"}</td></tr>
    </table>
    <p class="hint">Example: <code>curl ${esc(base)}history/${MCX ? "GOLD" : "NIFTY"}.json</code></p></div>
    <div class="card"><h2>How the margin is calculated</h2>
      <p>${MCX ? "MCX Clearing publishes SPAN files six times a day (begin day and five intraday updates)" : "NSE Clearing publishes SPAN files six times a day (begin day, four intraday updates, end of day)"}. Each lists, for every
      futures and options contract, how much one unit gains or loses in 16 market scenarios: price up or down by
      ⅓, ⅔ and the full price-scan range, volatility up or down, plus two extreme moves.</p>
      <p>For a portfolio, each scenario's losses are added across all positions in the same underlying, and the worst
      scenario is the <b>scan risk</b>. That's why hedges cut the margin: a long put gains in the same scenarios where a
      short future loses. A <b>calendar spread charge</b> is added for futures across expiries${MCX ? "" : ` (${num(S.meta.config.calendar_spread_index_pct ?? 1.75, 2)}% of the far month contract for index derivatives, ${num(S.meta.config.calendar_spread_stock_pct ?? 2.2, 2)}% for stock derivatives; on expiry day, contracts expiring that day are margined on their own, with no benefit from other expiries; exposure margin on only a third of the far month future)`}, and SPAN adds the short option value and credits the long option value.${MCX ? "" : ` The long option value is netted across the whole portfolio: where an underlying's long options are worth more than its risk, the rest reduces the SPAN margin of the other underlyings (total SPAN can't go below zero).`} ${MCX
        ? `MCX options are on futures, so an option's delta counts in its future's month, and calendar spreads are formed
      between long and short positions within the expiry ranges the file names. <b>Extreme loss margin</b> is added on futures
      and short options at ${num(S.meta.config.exposure_stock_pct ?? 1, 2)}% (MCX's minimum), charged on the futures price.
      Rates per commodity and lot sizes can be set in <code>config.json</code>.`
        : `<b>Exposure margin</b> is added on futures and short options: ${num(S.meta.config.exposure_index_pct ?? 2, 1)}% for
      index, and for stocks ${S.meta.exposureFile
        ? `the rate in NSE's exposure file (<code>${esc(S.meta.exposureFile)}</code>, including any additional ELM)`
        : `${num(S.meta.config.exposure_stock_pct ?? 3.5, 1)}%`}. Any rate can be overridden in <code>config.json</code>.`}</p></div>`;
}

// ------------------------------------------------------------------ boot
const themeLabel = (b) => { const t = document.documentElement.dataset.theme === "dark" ? "Switch to light mode" : "Switch to dark mode"; b.setAttribute("aria-label", t); b.title = t; };
themeLabel($("#themeBtn"));
$("#themeBtn").onclick = () => {
  window.nsTheme.set(document.documentElement.dataset.theme === "dark" ? "light" : "dark");
  themeLabel($("#themeBtn"));
  route();
};
document.addEventListener("ns-theme", () => { themeLabel($("#themeBtn")); route(); });
// exchange switch: reloads the page with ?ex=..., keeping the page you're on (not an NSE-only symbol)
document.querySelectorAll("#exSw button").forEach((b) => {
  b.classList.toggle("on", b.dataset.ex === EX);
  b.onclick = () => {
    if (b.dataset.ex === EX) return;
    const page = location.hash.replace(/^#\/?/, "").split("/")[0] || "calculator";
    location.href = `${location.pathname}?ex=${b.dataset.ex}#/${page}`;
  };
});
if (MCX) document.title = "SPAN Margins · MCX commodity margin calculator, history and changes";
(async () => {
  try {
    [S.meta, S.lots, S.ban] = await Promise.all([getJSON("meta.json"), getJSON("lots.json").catch(() => ({})),
      MCX ? null : getJSON("ban.json").catch(() => null)]);
  } catch (e) {
    $("#asof").textContent = "";
    app.innerHTML = `<div class="card empty">No ${XN} data yet. Put ${XN} SPAN files in <code>raw/</code> and run <code>python build.py</code>.<br>${esc(e.message)}</div>`;
    return;
  }
  const L = S.meta.latest;
  $("#asof").innerHTML = `SPAN file: <b>${iso2date(L.date)} · ${esc(L.label)}</b> &nbsp;·&nbsp; ${S.meta.underlyings.length} underlyings
    &nbsp;·&nbsp; source <code>${esc(L.source)}</code>${Object.keys(S.lots).length ? "" : ' &nbsp;·&nbsp; <span class="up">lot sizes missing: quantities are in units</span>'}`;
  const expiryFilter = $("#expiryFilter");
  const expiryDates = [...new Set([
    ...S.meta.underlyings.flatMap((u) => u.expiries || []),
    ...(S.meta.historyExpiries || []),
  ])].filter((date) => /^\d{8}$/.test(date)).sort();
  expiryFilter.innerHTML += expiryDates.map((date) => `<option value="${date}">${pe2date(date)}</option>`).join("");
  try { selectedExpiry = localStorage.getItem(`span-expiry-${EX}`) || ""; } catch {}
  if (!expiryDates.includes(selectedExpiry)) selectedExpiry = "";
  try { S.basis = localStorage.getItem(BASIS_KEY) || "latest"; } catch { S.basis = "latest"; }
  S.contracts = contractCache[useBod() ? "bod" : "latest"];
  expiryFilter.value = selectedExpiry;
  expiryFilter.disabled = false;
  expiryFilter.onchange = () => setExpiry(expiryFilter.value);
  window.addEventListener("hashchange", route);
  // the one-glance bar sits just under the sticky top menu, whose height changes when it wraps (phones)
  const topH = () => { const t = document.querySelector(".top"); document.documentElement.style.setProperty("--topH", `${t && getComputedStyle(t).position === "sticky" ? t.offsetHeight : 0}px`); };
  topH();
  window.addEventListener("resize", topH);
  route();
})();
