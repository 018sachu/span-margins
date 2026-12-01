import { expandUnderlying, portfolioMargin, SCENARIOS } from "./margin.js";
import { candidatesFromCSV, candidatesFromText, resolveExpiry } from "./importer.js";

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
  const r = await fetch(API + path);
  if (!r.ok) throw new Error(`${path}: HTTP ${r.status}`);
  return r.json();
}
async function contracts(sym) {
  if (!S.contracts[sym]) S.contracts[sym] = expandUnderlying(await getJSON(`contracts/${encodeURIComponent(sym)}.json`));
  return S.contracts[sym];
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
function loadPositions() {
  try { return JSON.parse(localStorage.getItem(POS_KEY) || "[]"); } catch { return []; }
}
function savePositions() {
  try { localStorage.setItem(POS_KEY, JSON.stringify(S.positions)); } catch {}
}
const cssVar = (n) => getComputedStyle(document.documentElement).getPropertyValue(n).trim();

// ------------------------------------------------------------------ router
const routes = { calculator: calculatorPage, changes: changesPage, bod: bodPage, history: historyPage, data: dataPage };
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
      ${XN} Clearing's ${esc(SNAP[S.meta.latest.snap] || S.meta.latest.snap)} SPAN file of ${iso2date(S.meta.latest.date)}.
      Hedged positions get the same offset ${XN} gives.</p>
    <div class="grid2">
      <div>
        <div class="card">
          <h2>Add a position</h2>
          ${selectedExpiry ? '<p class="hint">The expiry filter applies to contract selection. The margin total includes all positions you have added.</p>' : ""}
          <div class="form">
            <div><label>Underlying</label>
              <input id="fU" list="uList" value="${esc(defaultSymbol)}" autocomplete="off">
              <datalist id="uList">${unders.map((u) => `<option value="${esc(u.sym)}">`).join("")}</datalist></div>
            <div><label>Type</label>
              <select id="fKind"><option value="F">Futures</option><option value="C">Call (CE)</option><option value="P">Put (PE)</option></select></div>
            <div><label>Expiry</label><select id="fPe"></select></div>
            <div><label>Strike</label><select id="fK"></select></div>
            <div><label id="fQtyL">Lots</label><input id="fQty" type="number" min="1" value="1"></div>
            <div class="wide"><label>Side</label>
              <div class="seg"><button id="fBuy" class="on buy">Buy</button><button id="fSell">Sell</button></div></div>
            <div class="wide"><label>&nbsp;</label><div class="hint" id="fInfo"></div></div>
            <div><label>&nbsp;</label><button class="primary" id="fAdd" style="width:100%">Add</button></div>
          </div>
        </div>
        <div class="card" id="impCard">
          <h2>Upload positions</h2>
          <p class="hint" style="margin-top:0">A positions CSV or screenshot from your broker (Zerodha, Upstox, Angel One, Dhan, Groww,
            Firstock…), or the <a href="positions_template.csv" download>CSV template</a>. It's read in your browser:
            nothing is uploaded anywhere. You check what was read before it's added.</p>
          <label class="drop" id="impDrop">
            <input type="file" id="impFile" accept=".csv,.txt,text/csv,text/plain,image/*">
            <b>Choose a CSV or screenshot</b><span class="muted"> or drag it here · paste a screenshot with Ctrl+V</span>
          </label>
          <div id="impStatus" class="hint"></div>
          <div id="impReview"></div>
        </div>
        <div class="card">
          <div class="toolbar" style="justify-content:space-between;margin:0 0 6px"><h2 style="margin:0">Positions</h2>
            <button id="clearAll" class="ghost" style="font-size:13px">Clear all</button></div>
          <div class="scroll"><table id="posTable"></table></div>
        </div>
      </div>
      <div class="card" id="result"></div>
    </div>`;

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
    const dates = kind === "F" ? c.futures.map((f) => f.pe) : c.options.filter((o) => o.o === kind).map((o) => o.pe);
    const exps = [...new Set(dates)].filter(matchesExpiry);
    $("#fAdd").disabled = !exps.length;
    const prevPe = keepPe ? fPe.value : null;
    fPe.innerHTML = exps.map((pe) => `<option value="${pe}">${pe2date(pe)}${isBse(sym, pe) ? " · BSE" : ""}</option>`).join("");
    if (prevPe && exps.includes(prevPe)) fPe.value = prevPe;
    fK.disabled = kind === "F";
    if (kind === "F") fK.innerHTML = "<option>–</option>";
    else {
      const ks = [...new Set(c.options.filter((o) => o.pe === fPe.value && o.o === kind).map((o) => o.k))].sort((a, b) => a - b);
      const atm = ks.reduce((b, k) => (Math.abs(k - c.spot) < Math.abs(b - c.spot) ? k : b), ks[0]);
      fK.innerHTML = ks.map((k) => `<option value="${k}" ${k === atm ? "selected" : ""}>${num(k, k % 1 ? 2 : 0)}</option>`).join("");
    }
    if (exps.length) updateInfo();
    else $("#fInfo").textContent = "No contracts of this type for the selected expiry.";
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
    $("#fInfo").innerHTML = ct ? `Price <b>${num(ct.p)}</b> · delta ${num(ct.d, 2)}${ct.v ? ` · IV ${num(ct.v * 100, 1)}%` : ""} · spot ${num(c.spot)}` : "";
  }

  let curSym = fU.value.trim().toUpperCase();
  fU.addEventListener("change", () => {
    const sym = fU.value.trim().toUpperCase();
    if (sym === curSym) return; // same underlying: keep the chosen expiry and strike
    curSym = sym;
    refreshForm(false);
  });
  fKind.addEventListener("change", () => refreshForm(true));
  fPe.addEventListener("change", () => refreshForm(true));
  fK.addEventListener("change", updateInfo);
  $("#fBuy").onclick = () => { side = 1; $("#fBuy").className = "on buy"; $("#fSell").className = ""; };
  $("#fSell").onclick = () => { side = -1; $("#fSell").className = "on sell"; $("#fBuy").className = ""; };
  $("#fAdd").onclick = () => {
    const sym = fU.value.trim().toUpperCase();
    if (!S.contracts[sym] || !fPe.value) return;
    const n = Math.max(1, Math.round(Number(fQty.value) || 1));
    const lot = lotFor(sym, fPe.value) || 1;
    S.positions.push({ u: sym, kind: fKind.value, pe: fPe.value, k: fKind.value === "F" ? null : Number(fK.value),
      qty: side * n * lot, lots: n, lot });
    savePositions();
    renderPositions();
  };
  $("#clearAll").onclick = () => { S.positions = []; savePositions(); renderPositions(); };
  setupImport();
  await refreshForm(false);
  renderPositions();
  // a positions file carried over from the other exchange's calculator (see importFile)
  let pending = null;
  try { pending = JSON.parse(sessionStorage.getItem("span-pending-import") || "null"); sessionStorage.removeItem("span-pending-import"); } catch {}
  if (pending?.ex === EX) await importParsed(pending.kind, pending.text, pending.name);
}

// ------------------------------------------------------------------ upload positions (CSV / screenshot)
function setupImport() {
  const input = $("#impFile"), drop = $("#impDrop");
  input.onchange = () => input.files[0] && importFile(input.files[0]).finally(() => (input.value = ""));
  drop.ondragover = (e) => { e.preventDefault(); drop.classList.add("over"); };
  drop.ondragleave = () => drop.classList.remove("over");
  drop.ondrop = (e) => { e.preventDefault(); drop.classList.remove("over"); const f = e.dataTransfer.files[0]; if (f) importFile(f); };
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

function impStatus(html) { const el = $("#impStatus"); if (el) el.innerHTML = html; }

async function importFile(file) {
  $("#impReview").innerHTML = "";
  try {
    if (file.type.startsWith("image/") || /\.(png|jpe?g|webp|gif|bmp)$/i.test(file.name)) {
      await importParsed("lines", (await ocrImage(file)).join("\n"), file.name);
    } else {
      if (file.size > 2e6) { impStatus("That file is too large for a positions list (over 2 MB)."); return; }
      await importParsed("csv", await file.text(), file.name);
    }
  } catch (e) {
    impStatus(`Couldn't read that file: ${esc(e.message || e)}`);
  }
}

// The other exchange, for positions uploaded on the wrong tab (NIFTY on MCX, GOLD on NSE).
const OX = MCX ? { ex: "nse", name: "NSE", api: "api/v1/" } : { ex: "mcx", name: "MCX", api: "api/v1/mcx/" };
let oxSyms = null;
async function otherExchangeSyms() {
  if (!oxSyms) {
    try { const r = await fetch(OX.api + "meta.json"); oxSyms = r.ok ? (await r.json()).underlyings.map((u) => u.sym) : []; }
    catch { oxSyms = []; }
  }
  return oxSyms;
}

// Contracts in a CSV ("csv") or in lines of screenshot text ("lines") for a list of underlyings.
function readCandidates(kind, text, syms) {
  if (kind === "lines") return { candidates: candidatesFromText(text.split("\n"), syms) };
  const res = candidatesFromCSV(text, syms);
  if (!res.error) return res;
  const alt = candidatesFromText(text.split(/\r?\n/), syms); // not a table we know: plain lines of contracts
  return alt.length ? { candidates: alt } : res;
}

async function importParsed(kind, text, fileName) {
  const syms = S.meta.underlyings.map((u) => u.sym);
  const res = readCandidates(kind, text, syms);
  const here = (res.candidates || []).filter((c) => !c.error).length;
  // Nothing from this exchange? Check whether they're the other exchange's contracts before giving up.
  if (!here) {
    const ox = readCandidates(kind, text, await otherExchangeSyms());
    const there = (ox.candidates || []).filter((c) => !c.error);
    if (there.length) {
      const names = [...new Set(there.map((c) => c.u))].slice(0, 3).join(", ");
      impStatus(`These are <b>${OX.name}</b> positions (${esc(names)}${there.length > 3 ? "…" : ""}), and this is the
        ${XN} calculator. <button class="primary" id="impSwitch" style="margin-left:6px">Open them in the ${OX.name} calculator</button>`);
      $("#impSwitch").onclick = () => {
        try { sessionStorage.setItem("span-pending-import", JSON.stringify({ ex: OX.ex, kind, text, name: fileName })); } catch {}
        location.href = `${location.pathname}?ex=${OX.ex}#/calculator`;
      };
      return;
    }
  }
  if (res.error) { impStatus(esc(res.error)); return; }
  // a file with both exchanges' positions: label the other exchange's rows instead of "not recognised"
  if (res.candidates.some((c) => c.error)) {
    const ox = readCandidates(kind, text, await otherExchangeSyms());
    const theirs = new Set((ox.candidates || []).filter((c) => !c.error).map((c) => c.raw));
    for (const c of res.candidates) if (c.error && theirs.has(c.raw)) c.error = `${OX.name} contract: upload it on the ${OX.name} tab`;
  }
  if (!res.candidates.length) {
    impStatus(kind === "lines"
      ? `Couldn't find any ${MCX ? "MCX" : "F&amp;O"} contracts in the screenshot. A sharper crop of just the positions list
        usually helps, or use your broker's CSV export.`
      : "Couldn't find any contracts in that file.");
    return;
  }
  await showReview(res.candidates, fileName);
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
      return { ...c, pe, ok: false, why: `Strike ${num(c.k, c.k % 1 ? 2 : 0)} not in the SPAN file` };
    }
    return { ...c, pe, lot: lotFor(c.u, pe) || 1, ok: true };
  });
  const good = rows.filter((r) => r.ok);
  for (const r of good) { r.n = r.qty ? Math.abs(r.qty) : 0; r.side = r.qty < 0 ? -1 : 1; r.on = !!r.qty; } // editable state
  // quantities from brokers are usually in units; if they don't fit whole lots, they're probably lots
  let inLots = rows.some((r) => r.qtyIsLots) ||
    (good.some((r) => r.qty) && good.filter((r) => r.qty).every((r) => r.lot > 1 && r.qty % r.lot !== 0 && Math.abs(r.qty) < r.lot));
  const label = (r) => `${esc(r.u)} ${pe2date(r.pe)} ${r.kind === "F" ? "FUT" : num(r.k, r.k % 1 ? 2 : 0) + (r.kind === "C" ? " CE" : " PE")}`;

  impStatus(`Read <b>${rows.length}</b> row${rows.length === 1 ? "" : "s"} from ${esc(fileName)}: ${good.length} matched.
    Check the quantities, especially from screenshots, then add them.`);
  $("#impReview").innerHTML = `
    <div class="toolbar" style="margin:10px 0 6px;font-size:13px">
      <span class="muted">Quantities are in</span>
      <div class="chips"><button id="impUnits">units</button><button id="impLots">lots</button></div>
    </div>
    <div class="scroll"><table id="impT"></table></div>
    <div class="toolbar" style="margin-top:10px">
      <button class="primary" id="impAdd">Add to positions</button>
      <button id="impReplace">Replace my positions</button>
      <button class="ghost" id="impCancel" style="font-size:14px">Cancel</button>
    </div>`;

  const check = (r) => (!r.n ? '<span class="up">quantity not found: enter it</span>'
    : !inLots && r.n % r.lot ? '<span class="up">not a whole number of lots</span>' : "ok");
  const draw = () => {
    $("#impUnits").className = inLots ? "" : "on";
    $("#impLots").className = inLots ? "on" : "";
    $("#impT").innerHTML = `<tr><th></th><th>Contract</th><th>Side</th><th class="num">Qty (${inLots ? "lots" : "units"})</th><th>Check</th></tr>` +
      rows.map((r, i) => r.ok ? `<tr>
          <td><input type="checkbox" data-i="${i}" class="impOn" ${r.on ? "checked" : ""}></td>
          <td>${label(r)} <span class="muted" style="font-size:12px">lot ${r.lot}</span></td>
          <td><select data-i="${i}" class="impSide"><option value="1" ${r.side > 0 ? "selected" : ""}>Buy</option>
            <option value="-1" ${r.side < 0 ? "selected" : ""}>Sell</option></select></td>
          <td class="num"><input type="number" min="1" data-i="${i}" class="impQty" style="width:90px" value="${r.n || ""}"></td>
          <td class="muted" style="font-size:12px">${check(r)}</td></tr>`
        : `<tr><td></td><td colspan="3"><span class="muted">${esc(String(r.raw).slice(0, 90))}</span></td>
          <td style="font-size:12px"><span class="up">${esc(r.why)}</span></td></tr>`).join("");
  };
  draw();
  // typing a quantity ticks the row and refreshes its check
  $("#impT").oninput = (e) => {
    if (!e.target.classList.contains("impQty")) return;
    sync();
    const r = rows[+e.target.dataset.i], tr = e.target.closest("tr");
    r.on = r.n > 0;
    tr.querySelector(".impOn").checked = r.on;
    tr.lastElementChild.innerHTML = check(r);
  };
  const sync = () => $("#impT").querySelectorAll("[data-i]").forEach((el) => {
    const r = rows[+el.dataset.i];
    if (el.classList.contains("impQty")) r.n = Number(el.value) || 0;
    if (el.classList.contains("impSide")) r.side = +el.value;
    if (el.classList.contains("impOn")) r.on = el.checked;
  });
  const toPositions = () => {
    sync();
    return rows.filter((r) => r.ok && r.on && r.n > 0).map((r) => {
      const units = Math.round(inLots ? r.n * r.lot : r.n);
      return { u: r.u, kind: r.kind, pe: r.pe, k: r.kind === "F" ? null : r.k, qty: r.side * units, lots: units / r.lot, lot: r.lot };
    });
  };
  const commit = (replace) => {
    const add = toPositions();
    if (!add.length) { impStatus("Nothing selected to add. Tick the rows and fill in any missing quantities."); return; }
    S.positions = replace ? add : S.positions.concat(add);
    savePositions();
    $("#impReview").innerHTML = "";
    impStatus(`Added ${add.length} position${add.length === 1 ? "" : "s"}${replace ? ", replacing the previous ones" : ""}.`);
    renderPositions();
  };
  $("#impUnits").onclick = () => { sync(); inLots = false; draw(); };
  $("#impLots").onclick = () => { sync(); inLots = true; draw(); };
  $("#impAdd").onclick = () => commit(false);
  $("#impReplace").onclick = () => commit(true);
  $("#impCancel").onclick = () => { $("#impReview").innerHTML = ""; impStatus(""); };
}

async function renderPositions() {
  const t = $("#posTable");
  if (!t) return;
  if (!S.positions.length) {
    t.innerHTML = `<tr><td class="empty">No positions yet. Add one above. ${MCX ? "Try a short GOLD future, then add a long GOLD call and watch the margin drop." : "Try a short NIFTY straddle, then add a long put and watch the margin drop."}</td></tr>`;
    $("#result").innerHTML = `<div class="muted">Margin appears here.</div>`;
    return;
  }
  await Promise.all([...new Set(S.positions.map((p) => p.u))].map(contracts));
  const label = (p) => `${esc(p.u)} ${pe2date(p.pe)}${isBse(p.u, p.pe) ? " (BSE)" : ""} ${p.kind === "F" ? "FUT" : num(p.k, p.k % 1 ? 2 : 0) + (p.kind === "C" ? " CE" : " PE")}`;
  t.innerHTML = `<tr><th>Contract</th><th>Side</th><th class="num">Qty</th><th class="num">Price</th><th></th></tr>` +
    S.positions.map((p, i) => {
      const c = S.contracts[p.u];
      const ct = p.kind === "F" ? c.futures.find((f) => f.pe === p.pe) : c.options.find((o) => o.pe === p.pe && o.o === p.kind && o.k === p.k);
      const q = Math.abs(p.qty);
      return `<tr><td>${label(p)}${ct ? "" : ' <span class="up">(expired / not in file)</span>'}</td>
        <td><span class="tag ${p.qty > 0 ? "b" : "s"}">${p.qty > 0 ? "BUY" : "SELL"}</span></td>
        <td class="num">${p.lot > 1 ? `${p.lots} × ${p.lot}` : num(q, 0)}</td>
        <td class="num">${ct ? num(ct.p) : "–"}</td>
        <td><button class="x" data-i="${i}" title="Remove">✕</button></td></tr>`;
    }).join("");
  t.querySelectorAll(".x").forEach((b) => (b.onclick = () => { S.positions.splice(+b.dataset.i, 1); savePositions(); renderPositions(); }));

  const cfg = S.meta.config;
  const r = portfolioMargin(S.contracts, S.positions, cfg);
  const solo = S.positions.reduce((s, p) => s + portfolioMargin(S.contracts, [p], cfg).total, 0);
  const benefit = solo - r.total;
  // MCX: margins MCX adds on top of SPAN and ELM (from its daily margin file), shown only when non-zero
  const OTHER = [["tender", "Tender margin"], ["additional", "Additional margin"], ["special", "Special margin"], ["delivery", "Delivery margin"]];
  const otherLines = (x, cls = "") => OTHER.filter(([k]) => x[k] > 0.005)
    .map(([k, label]) => `<div class="${cls}">${label}</div><div class="v ${cls}">${inr(x[k])}</div>`).join("");
  const rows = r.byUnderlying.map((u) => `
    <div class="kv" style="margin-top:18px"><div><b>${esc(u.underlying)}</b></div><div class="v"><b>${inr(u.total)}</b></div>
      <div class="sub">Scan risk (worst of 16 scenarios)</div><div class="v sub">${inr(u.scan)}</div>
      <div class="sub" colspan="2" style="grid-column:span 2;padding-left:24px;font-size:12px">Worst case: ${SCENARIOS[u.worstScenario - 1]}</div>
      ${u.spread ? `<div class="sub">Calendar spread charge</div><div class="v sub">${inr(u.spread)}</div>` : ""}
      ${u.premiumReceived ? `<div class="sub">Add short option value (SPAN)</div><div class="v sub">+${inr(u.premiumReceived)}</div>` : ""}
      ${u.longOptionValue ? `<div class="sub">Less long option value</div><div class="v sub">−${inr(u.longOptionValue)}</div>` : ""}
      <div class="sub">${EXPO} @ ${num(u.exposureRatePct, 2)}%</div><div class="v sub">${inr(u.exposure)}</div>
      ${otherLines(u, "sub")}
      ${u.premiumPaid ? `<div class="sub">Premium payable</div><div class="v sub">${inr(u.premiumPaid)}</div>` : ""}
    </div>`).join("");
  $("#result").innerHTML = `
    <div class="muted" style="font-size:13px">Total margin required</div>
    <div class="total">${inr(r.total)}</div>
    <div class="kv">
      <div>${MCX ? "Initial margin (SPAN)" : "SPAN margin"}</div><div class="v">${inr(r.span)}</div>
      <div>${MCX ? "Extreme loss margin" : "Exposure margin"}</div><div class="v">${inr(r.exposure)}</div>
      ${MCX ? OTHER.map(([key, label]) => `<div>${label}</div><div class="v">${inr(r[key])}</div>`).join("") : otherLines(r)}
      <div>Premium payable (buys)</div><div class="v">${inr(r.premiumPaid)}</div>
      <div class="muted">Premium receivable (sells, cash flow)</div><div class="v muted">${inr(r.premiumReceived)}</div>
    </div>
    ${benefit > 1 ? `<div class="benefit">Hedge benefit: <b>${inr(benefit)}</b> less than placing each leg on its own (${inr(solo)}).</div>` : ""}
    ${rows}
    <p class="hint" style="margin-top:18px">${MCX
      ? (S.meta.marginFile
        ? `Estimate from MCX's SPAN file, with ELM, tender, additional, special${S.meta.includeDelivery ? " and delivery" : ""} margins from MCX's daily margin file (<code>${esc(S.meta.marginFile)}</code>). Not included: credits between related commodities (e.g. GOLD vs GOLDM). Brokers may add their own buffers.`
        : "Estimate from MCX's SPAN file. MCX's daily margin file wasn't loaded, so ELM is a flat rate and tender, additional, special and delivery margins are missing. Brokers may add their own buffers.")
      : `Estimate from NSE's SPAN file${S.meta.contractElmFile ? ", with each contract's ELM from NSE's contract-wise ELM file (higher for far out-of-the-money options and on expiry day)" : ""}. Brokers may add extra margin (peak-margin buffers, their own risk add-ons).`}</p>`;
}

// ------------------------------------------------------------------ changes
async function changesPage() {
  S.changes ||= await getJSON("changes/latest.json");
  const ch = { ...S.changes, rows: S.changes.rows.filter((r) => matchesExpiry(r.futExpiry)) };
  const refLabel = (r) => (r ? `${iso2date(r.date)} ${SNAP[r.snap] || r.snap}` : "n/a");
  const key = ch.prevDay ? "dPrevDay" : ch.dayFirst ? "dIntraday" : "dPrevSnap";
  const vs = { dPrevDay: "prev day", dIntraday: "start of day", dPrevSnap: "prev file" }[key];
  const withD = ch.rows.filter((r) => r[key] != null);
  const ups = withD.filter((r) => r[key] > 0.0005).length, downs = withD.filter((r) => r[key] < -0.0005).length;
  const top = [...withD].sort((a, b) => b[key] - a[key]);
  const rise = top[0] && top[0][key] > 0.0005 ? top[0] : null;
  const fall = top.at(-1) && top.at(-1)[key] < -0.0005 ? top.at(-1) : null;
  let filter = "all", q = "", sortKey = key, dir = -1;

  app.innerHTML = `
    <h1>Margin changes</h1>
    <p class="lede">How much SPAN margin moved for every ${MCX ? "MCX commodity" : "F&amp;O underlying"}, as a share of its price. Margin % here is ${XN}'s
      price scan range divided by the underlying price: roughly the SPAN on an unhedged future.
      Latest: <b>${iso2date(ch.date)} ${SNAP[ch.snap] || ch.snap}</b>${[
        ch.prevDay && `the previous day (${refLabel(ch.prevDay)})`,
        ch.dayFirst && `the start of the day (${refLabel(ch.dayFirst)})`,
        ch.prevSnap && `the previous file (${refLabel(ch.prevSnap)})`,
      ].filter(Boolean).reduce((t, x, i, a) => t + (i === 0 ? ", compared with " : i === a.length - 1 ? " and " : ", ") + x, "")}.</p>
    <div class="stats">
      <div class="stat"><div class="l">Margin up vs ${vs}</div><div class="n up">${ups}</div></div>
      <div class="stat"><div class="l">Margin down vs ${vs}</div><div class="n down">${downs}</div></div>
      <div class="stat"><div class="l">Biggest rise</div><div class="n">${rise ? esc(rise.sym) : "–"}</div><div class="l">${rise ? signed(rise[key], 2, " pp") + caTag(rise.ca) : "none"}</div></div>
      <div class="stat"><div class="l">Biggest fall</div><div class="n">${fall ? esc(fall.sym) : "–"}</div><div class="l">${fall ? signed(fall[key], 2, " pp") + caTag(fall.ca) : "none"}</div></div>
    </div>
    <div class="card">
      <div class="toolbar">
        <input id="q" placeholder="Search symbol…">
        <div class="chips"><button data-f="all" class="on">All</button><button data-f="index">Indices</button><button data-f="stock">${MCX ? "Commodities" : "Stocks"}</button></div>
        <span class="muted" style="font-size:12px">pp = percentage points. Click a row for its history.</span>
      </div>
      <div class="scroll"><table id="chT"></table></div>
    </div>`;

  const idx = new Set(S.meta.underlyings.filter((u) => u.index).map((u) => u.sym));
  const cols = [
    ["sym", "Symbol"], ["spot", "Price", 2], ["scanPct", "SPAN %", 2], ["dPrevSnap", "vs prev file"],
    ["dIntraday", "vs begin of day"], ["dPrevDay", "vs prev day"], ["atmIv", "ATM IV %", 1], ["dIvPrevDay", "IV chg"],
  ];
  function draw() {
    let rows = ch.rows.filter((r) => (filter === "all" || (filter === "index") === idx.has(r.sym)) && r.sym.includes(q));
    rows = rows.sort((a, b) => {
      const x = a[sortKey], y = b[sortKey];
      if (sortKey === "sym") return dir * x.localeCompare(y);
      return dir * ((x ?? -1e9) - (y ?? -1e9));
    });
    const maxPct = Math.max(...ch.rows.map((r) => r.scanPct || 0));
    $("#chT").innerHTML = `<tr>${cols.map(([k, l]) => `<th class="sort ${k === "sym" ? "" : "num"}" data-k="${k}">${l}${k === sortKey ? (dir < 0 ? " ↓" : " ↑") : ""}</th>`).join("")}<th></th></tr>` +
      rows.map((r) => `<tr style="cursor:pointer" data-s="${esc(r.sym)}">
        <td><b>${esc(r.sym)}</b>${caTag(r.ca)}</td><td class="num">${num(r.spot)}</td><td class="num">${num(r.scanPct)}%</td>
        <td class="num">${signed(r.dPrevSnap)}</td><td class="num">${signed(r.dIntraday)}</td><td class="num">${signed(r.dPrevDay)}</td>
        <td class="num">${num(r.atmIv, 1)}</td><td class="num">${signed(r.dIvPrevDay, 1)}</td>
        <td style="width:90px"><div class="bar" style="width:${((r.scanPct || 0) / maxPct) * 80}px"></div></td></tr>`).join("") ||
      `<tr><td class="empty" colspan="9">Nothing matches.</td></tr>`;
    $("#chT").querySelectorAll("th.sort").forEach((th) => (th.onclick = () => {
      dir = sortKey === th.dataset.k ? -dir : th.dataset.k === "sym" ? 1 : -1;
      sortKey = th.dataset.k; draw();
    }));
    $("#chT").querySelectorAll("tr[data-s]").forEach((tr) => (tr.onclick = () => (location.hash = `#/history/${encodeURIComponent(tr.dataset.s)}`)));
  }
  $("#q").oninput = (e) => { q = e.target.value.trim().toUpperCase(); draw(); };
  app.querySelectorAll(".chips button").forEach((b) => (b.onclick = () => {
    filter = b.dataset.f; app.querySelectorAll(".chips button").forEach((x) => x.classList.toggle("on", x === b)); draw();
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
  bod = { ...bod, rows: rowsFor(month) };
  const d1 = iso2date(bod.prevDate), d2 = iso2date(bod.date);
  const monthLabel = selectedExpiry ? `future expiring ${pe2date(selectedExpiry)}` : `${MONTH_NAMES[month].toLowerCase()} future`;
  const withT = bod.rows.filter((r) => r.totalChgPct != null);
  const ups = withT.filter((r) => r.totalChgPct > 0.005).length, downs = withT.filter((r) => r.totalChgPct < -0.005).length;
  const byChg = [...withT].sort((a, b) => b.totalChgPct - a.totalChgPct);
  const rise = byChg[0]?.totalChgPct > 0.005 ? byChg[0] : null;
  const fall = byChg.at(-1)?.totalChgPct < -0.005 ? byChg.at(-1) : null;
  const pchg = (x) => (x == null ? '<span class="muted">–</span>'
    : `<span class="${x > 0 ? "gain" : x < 0 ? "loss" : "muted"}">${x > 0 ? "+" : ""}${num(x)}%</span>`);
  const money = (x) => (x == null ? "–" : inr(x));
  const moneyChg = (x) => (x == null ? '<span class="muted">–</span>'
    : `<span class="${x > 0 ? "up" : x < 0 ? "down" : "muted"}">${x > 0 ? "+" : x < 0 ? "−" : ""}${inr(Math.abs(x))}</span>`);
  let filter = "all", q = "", sortKey = "totalChgPct", dir = -1;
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
    <div class="stats" style="margin-top:16px">
      <div class="stat"><div class="l">Margin up</div><div class="n up">${ups}</div></div>
      <div class="stat"><div class="l">Margin down</div><div class="n down">${downs}</div></div>
      <div class="stat"><div class="l">Biggest rise</div><div class="n">${rise ? esc(rise.sym) : "–"}</div><div class="l">${rise ? signed(rise.totalChgPct, 2, "%") + caTag(rise.ca) : "none"}</div></div>
      <div class="stat"><div class="l">Biggest fall</div><div class="n">${fall ? esc(fall.sym) : "–"}</div><div class="l">${fall ? signed(fall.totalChgPct, 2, "%") + caTag(fall.ca) : "none"}</div></div>
    </div>
    <div class="card">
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
      <div class="scroll" id="bodBox"><table id="bodT" class="compact pin1"></table></div>
    </div>`;

  const idx = new Set(S.meta.underlyings.filter((u) => u.index).map((u) => u.sym));
  // margins first, so the key figures are visible without scrolling; headings wrap onto two lines
  const cols = [
    ["sym", "Symbol"], ["totalPrev", "Margin/lot<br>Prev day BOD"], ["total", "Margin/lot<br>Today BOD"],
    ["totalChg", "Margin<br>chg"], ["totalChgPct", "Margin<br>chg %"],
    ["price", "Price"], ["priceChgPct", "Price<br>chg"], ["spanPct", "SPAN<br>%"], ["spanPctChg", "SPAN<br>chg"],
    ["expPct", `${EXPO}<br>%`], ["iv", "ATM<br>IV %"], ["ivChg", "IV<br>chg"],
  ];
  function draw() {
    let rows = bod.rows.filter((r) => (filter === "all" || (filter === "index") === idx.has(r.sym)) && r.sym.includes(q));
    rows.sort((a, b) => (sortKey === "sym" ? dir * a.sym.localeCompare(b.sym) : dir * ((a[sortKey] ?? -1e15) - (b[sortKey] ?? -1e15))));
    $("#bodT").innerHTML = `<tr>${cols.map(([k, l]) => `<th class="sort ${k === "sym" ? "" : "num"}" data-k="${k}">${l}${k === sortKey ? (dir < 0 ? " ↓" : " ↑") : ""}</th>`).join("")}</tr>` +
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
        <td class="num">${moneyChg(r.totalChg)}</td><td class="num">${signed(r.totalChgPct, 2, "%")}</td>
        <td class="num">${num(r.price)}</td><td class="num">${pchg(r.priceChgPct)}</td>
        <td class="num">${num(r.spanPct)}%</td><td class="num">${signed(r.spanPctChg, 2, " pp")}</td>
        <td class="num">${r.expPct != null ? num(r.expPct) + "%" : "–"}${r.expPctPrev != null && r.expPct !== r.expPctPrev
          ? `<br><span class="muted" style="font-size:11px">was ${num(r.expPctPrev)}%</span>` : ""}</td>
        <td class="num">${num(r.iv, 1)}</td><td class="num">${signed(r.ivChg, 2, " pp")}</td></tr>`;
      }).join("") ||
      `<tr><td class="empty" colspan="${cols.length}">Nothing matches.</td></tr>`;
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
  app.querySelectorAll(".chips button").forEach((b) => (b.onclick = () => {
    filter = b.dataset.f; app.querySelectorAll(".chips button").forEach((x) => x.classList.toggle("on", x === b)); draw();
  }));
  draw();
}

// ------------------------------------------------------------------ history
let chart = null, pchart = null;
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
  }) : allRows;
  if (!history.length) {
    if (chart) { chart.remove(); chart = null; }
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
  app.innerHTML = `
    <div class="toolbar" style="justify-content:space-between">
      <div><h1>${esc(sym)} margin history</h1>
      <p class="lede" style="margin:0">Margin on one ${lot ? `lot (${lot} units)` : "unit"} of the ${selectedExpiry ? `future expiring ${pe2date(selectedExpiry)}` : "near-month future"} (SPAN + ${MCX ? "ELM + tender, additional, special and delivery margins" : "exposure"}),
      SPAN as a share of price, and the underlying's price, across ${rows.length} SPAN file${rows.length === 1 ? "" : "s"} over
      ${daily.length} trading day${daily.length === 1 ? "" : "s"}. Every SPAN file of each day: begin of day, intraday updates${MCX ? "" : " and end of day"}.</p>
      ${adjusted ? '<p class="hint">Charts and price changes are adjusted for bonuses, splits and consolidations. The table shows the original SPAN snapshot price and estimates pre-action lots from the current exchange lot and adjustment factor.</p>' : ""}</div>
      ${controls}
    </div>
    <div class="stats" style="margin-top:16px">
      <div class="stat"><div class="l">SPAN % of price</div><div class="n">${num(last.scanPct)}%</div></div>
      <div class="stat"><div class="l">Short future margin / ${per}${last.futExpiry ? ` · ${pe2date(last.futExpiry)} expiry` : ""}</div><div class="n">${rupees(totL(last) ?? spanL(last))}</div>
        <div class="s muted">SPAN ${rupees(spanL(last))} + ${MCX ? "ELM" : "exposure"} ${rupees(expL(last))}${last.expPct != null ? ` (${num(last.expPct, 2)}%)` : ""}${othL(last) ? ` + tender/add'l/special/delivery ${rupees(othL(last))} (${num(last.othPct, 2)}%)` : ""}</div></div>
      <div class="stat"><div class="l">ATM IV (${last.ivExpiry ? pe2date(last.ivExpiry) : "–"})</div><div class="n">${num(last.atmIv, 1)}%</div></div>
      <div class="stat"><div class="l">Price</div><div class="n">${num(last.spot)}</div>
        <div class="s">${prevDay ? `${priceChg(last.spot, prevDay.spot)} <span class="muted">vs ${iso2date(prevDay.date)}</span>` : '<span class="muted">no earlier day yet</span>'}</div></div>
    </div>
    <div class="card"><div class="toolbar"><div class="chips"><button data-m="d" class="on">Daily (last file each day)</button><button data-m="a">Every file</button></div></div>
      <div id="chart"></div>
      <div class="chart-title">${esc(sym)} price</div><div id="pchart"></div></div>
    <div class="card scroll"><table id="hT"></table></div>`;

  bindHistoryControls();
  $("#hT").innerHTML = `<tr><th>Date</th><th>File</th><th>Futures expiry</th><th class="num">Lot size</th><th class="num">Snapshot price</th><th class="num">Adjusted chg vs prev file</th><th class="num">SPAN %</th>
      <th class="num">Fut SPAN / ${per}</th><th class="num">${EXPO} %</th><th class="num">${EXPO} / ${per}</th>
      <th class="num">Total margin / ${per}</th><th class="num">ATM IV %</th></tr>` +
    rows.map((r, i) => {
      const raw = history[i], prev = rows[i - 1];
      const rowLot = lot ? (raw.adjFactor ? Math.max(1, Math.round(lot / raw.adjFactor)) : lotFor(sym, raw.futExpiry ?? "") || lot) : null;
      const units = rowLot || 1;
      return `<tr><td>${iso2date(r.date)}${r.ca && (!prev || prev.date !== r.date) ? caTag(r.ca) : ""}</td>
        <td>${SNAP[r.snap] || r.snap}</td><td>${r.futExpiry ? pe2date(r.futExpiry) : "–"}</td><td class="num">${rowLot ?? "–"}</td><td class="num">${num(raw.spot)}</td>
        <td class="num">${priceChg(r.spot, prev?.spot)}</td><td class="num">${num(r.scanPct)}%</td>
        <td class="num">${rupees(spanL(raw, units))}</td><td class="num">${r.expPct != null ? num(r.expPct) + "%" : "–"}</td>
        <td class="num">${rupees(expL(raw, units))}</td><td class="num"><b>${rupees(totL(raw, units))}</b></td>
        <td class="num">${num(r.atmIv, 1)}</td></tr>`;
    }).reverse().join("");

  const draw = (mode) => {
    const el = $("#chart");
    if (chart) { chart.remove(); chart = null; }
    if (pchart) { pchart.remove(); pchart = null; }
    if (!window.LightweightCharts) { el.innerHTML = `<div class="empty">Chart library didn't load (offline?).</div>`; return; }
    const pts = mode === "d" ? daily : rows;
    // Lightweight Charts needs strictly increasing times; for "every file" mode use synthetic times in snapshot order.
    const ord = (snap) => snap === "s" ? 960 : MCX ? (Number(snap.slice(1)) || 0) * 12 + 240
      : ({ i1: 540, i2: 660, i3: 720, i4: 780, i5: 840, i6: 900 })[snap] || 0;
    const tm = (r) => (mode === "d" ? r.date : Date.UTC(+r.date.slice(0, 4), +r.date.slice(5, 7) - 1, +r.date.slice(8, 10), 0, ord(r.snap)) / 1000);
    chart = LightweightCharts.createChart(el, {
      autoSize: true,
      layout: { background: { color: "transparent" }, textColor: cssVar("--dim"), fontFamily: "IBM Plex Sans" },
      grid: { vertLines: { color: cssVar("--line") }, horzLines: { color: cssVar("--line") } },
      leftPriceScale: { visible: true, borderColor: cssVar("--line"), minimumWidth: 90 },
      rightPriceScale: { borderColor: cssVar("--line"), minimumWidth: 90 },
      timeScale: { borderColor: cssVar("--line"), timeVisible: mode !== "d" },
    });
    const a = chart.addLineSeries({ color: cssVar("--accent"), lineWidth: 2, title: "SPAN %", priceScaleId: "right",
      priceFormat: { type: "custom", formatter: (v) => v.toFixed(2) + "%" } });
    a.setData(pts.filter((r) => r.scanPct != null).map((r) => ({ time: tm(r), value: r.scanPct })));
    const caPts = pts.filter((r, i) => r.ca && r.scanPct != null && (mode === "d" || !i || pts[i - 1].date !== r.date));
    if (caPts.length) a.setMarkers(caPts.map((r) => ({ time: tm(r), position: "aboveBar", color: cssVar("--exp"), shape: "arrowDown", text: "CA: " + r.ca })));
    // rupee series per lot, on the left scale: total (solid), SPAN (dashed), exposure (dotted)
    const money = { type: "custom", formatter: (v) => "₹" + Math.round(v).toLocaleString("en-IN") };
    const series = (color, width, style, title, f) => {
      const s = chart.addLineSeries({ color, lineWidth: width, lineStyle: style, title, priceScaleId: "left", priceFormat: money });
      s.setData(pts.filter((r) => f(r) != null).map((r) => ({ time: tm(r), value: f(r) })));
    };
    series(cssVar("--ink"), 2, 0, `Total / ${per}`, totL);
    series(cssVar("--dim"), 1, 2, `SPAN / ${per}`, spanL);
    series(cssVar("--exp"), 2, 1, `${EXPO} / ${per}`, expL);
    chart.timeScale().fitContent();

    // price chart underneath, on the same dates, scrolling and zooming together with the margin chart
    pchart = LightweightCharts.createChart($("#pchart"), {
      autoSize: true,
      layout: { background: { color: "transparent" }, textColor: cssVar("--dim"), fontFamily: "IBM Plex Sans" },
      grid: { vertLines: { color: cssVar("--line") }, horzLines: { color: cssVar("--line") } },
      // same scale widths as the margin chart above, so the dates line up
      leftPriceScale: { visible: true, borderColor: cssVar("--line"), minimumWidth: 90 },
      rightPriceScale: { borderColor: cssVar("--line"), minimumWidth: 90 },
      timeScale: { borderColor: cssVar("--line"), timeVisible: mode !== "d" },
    });
    const pData = pts.filter((r) => r.spot).map((r) => ({ time: tm(r), value: r.spot }));
    const up = pData.length > 1 && pData.at(-1).value >= pData[0].value;
    const c = pchart.addAreaSeries({ lineColor: cssVar(up ? "--down" : "--up"), lineWidth: 2, title: "Price",
      topColor: cssVar(up ? "--down" : "--up") + "33", bottomColor: "transparent", priceScaleId: "right" });
    c.setData(pData);
    pchart.timeScale().fitContent();
    let syncing = false;
    const link = (from, to) => from.timeScale().subscribeVisibleLogicalRangeChange((r) => {
      if (syncing || !r) return;
      syncing = true; to.timeScale().setVisibleLogicalRange(r); syncing = false;
    });
    link(chart, pchart); link(pchart, chart);
  };
  app.querySelectorAll(".chips button").forEach((btn) => (btn.onclick = () => {
    app.querySelectorAll(".chips button").forEach((x) => x.classList.toggle("on", x === btn)); draw(btn.dataset.m);
  }));
  draw("d");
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
      short future loses. A <b>calendar spread charge</b> is added for futures across expiries, and SPAN adds the short option value and credits the long option value. ${MCX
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
const themeLabel = () => ($("#themeBtn").textContent = document.documentElement.dataset.theme === "dark" ? "Light mode" : "Dark mode");
themeLabel();
$("#themeBtn").onclick = () => {
  const t = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
  document.documentElement.dataset.theme = t;
  themeLabel();
  try { localStorage.setItem("span-theme", t); } catch {}
  route();
};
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
    [S.meta, S.lots] = await Promise.all([getJSON("meta.json"), getJSON("lots.json").catch(() => ({}))]);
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
  expiryFilter.value = selectedExpiry;
  expiryFilter.disabled = false;
  expiryFilter.onchange = () => setExpiry(expiryFilter.value);
  window.addEventListener("hashchange", route);
  route();
})();
