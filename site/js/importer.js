// Reading positions from a broker CSV export or from the text of a positions screenshot.
// Pure functions, no DOM: used by the calculator page and by the tests (run under Node).
//
// A "candidate" is what we could read from one row/line:
//   { raw, u, kind: "F"|"C"|"P", year, month (1-12), day, k, qty (signed, null if not found), qtyIsLots,
//     bodQty (signed quantity at the start of the day, only from files that have one, e.g. overnight_qty) }
// Turning it into an exact contract (expiry date, strike in the SPAN file) is resolveExpiry() plus the page,
// which knows each underlying's expiries.

const MONTHS = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"];
const MON_RE = "(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)[A-Z]*";
// NSE weekly trading symbols code the month as 1-9, O, N, D
const WEEK_MONTH = { O: 10, N: 11, D: 12 };

// Year after a month: "2026" may follow a space; a two-digit year must be attached (DEC26, DEC'26, DEC-26),
// otherwise "BANKNIFTY DEC FUT 30" would read the quantity 30 as the year 2030.
const YEAR_RE = "(?:[\\s\\-/,']*(20\\d{2})|[\\-/']?(\\d{2}))?(?![\\d.])";
const yearOf = (y4, y2) => (y4 ? +y4 : y2 ? 2000 + +y2 : null);
const norm = (s) => String(s ?? "").toUpperCase().replace(/[−–—]/g, "-").replace(/\s+/g, " ").trim();
const year4 = (y) => (y == null ? null : y < 100 ? 2000 + y : y);

/** Longest known symbol at the start of a compact trading symbol (NIFTY26DEC..., M&M26DEC...). */
function symbolPrefix(token, syms) {
  let best = null;
  for (const s of syms) if (token.startsWith(s) && (!best || s.length > best.length)) best = s;
  return best;
}

/** NSE / broker trading symbol with no spaces: NIFTY26DEC26000CE, NIFTY26DECFUT, NIFTY2612326000CE. */
function parseTradingSymbol(token, syms) {
  const u = symbolPrefix(token, syms);
  if (!u) return null;
  const rest = token.slice(u.length);
  let m;
  if ((m = rest.match(new RegExp(`^(\\d{2})${MON_RE}FUT$`)))) {
    return { u, kind: "F", year: year4(+m[1]), month: MONTHS.indexOf(m[2]) + 1, day: null, k: null };
  }
  if ((m = rest.match(/^(\d{2})(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)(\d+(?:\.\d+)?)(CE|PE)$/))) {
    return { u, kind: m[4] === "CE" ? "C" : "P", year: year4(+m[1]), month: MONTHS.indexOf(m[2]) + 1, day: null, k: +m[3] };
  }
  if ((m = rest.match(/^(\d{2})([1-9OND])(\d{2})(\d+(?:\.\d+)?)(CE|PE)$/))) {
    const month = WEEK_MONTH[m[2]] || +m[2];
    return { u, kind: m[5] === "CE" ? "C" : "P", year: year4(+m[1]), month, day: +m[3], k: +m[4] };
  }
  return null;
}

/**
 * A contract written out in words, in any order: "NIFTY 30 DEC 26000 CE", "NIFTY DEC FUT",
 * "NIFTY 30th w DEC 26000 PE", "BANKNIFTY 30-Dec-2026 52000 CE", "NIFTY 2026-12-29 26000 CALL".
 * Returns the contract and the text left over (used to find the quantity on the same line).
 */
function parseWords(text, syms) {
  const t = " " + norm(text).replace(/\b(NFO|NSE|BFO|BSE|NRML|MIS|CNC|CARRYFORWARD|INTRADAY|OPTIDX|OPTSTK|FUTIDX|FUTSTK)\b/g, " ") + " ";
  // underlying: the longest known symbol that appears as a whole word
  let u = null, uAt = -1;
  for (const s of syms) {
    const re = new RegExp(`(^|[^A-Z0-9&-])${s.replace(/[&-]/g, "\\$&")}(?=[^A-Z0-9&]|$)`);
    const m = t.match(re);
    if (m && (!u || s.length > u.length)) { u = s; uAt = m.index + m[1].length; }
  }
  if (!u) return null;
  let rest = t.slice(0, uAt) + " " + t.slice(uAt + u.length);

  const typeM = rest.match(/(^|[^A-Z])(CE|PE|CALL|PUT|FUTURES?|FUT)(?=[^A-Z]|$)/);
  if (!typeM) return null;
  const kind = /^(CE|CALL)$/.test(typeM[2]) ? "C" : /^(PE|PUT)$/.test(typeM[2]) ? "P" : "F";
  // Strike: the number right before CE/PE ("73500 PE"), which is how every broker writes it. Taking it first
  // means a weekly day like the "3" of "SENSEX 3rd w DEC 73500 PE" can't be mistaken for the strike.
  let k = null;
  const sk = kind !== "F" && rest.match(/(?<![\d.,])(\d{1,6}(?:\.\d{1,2})?)\s*(?:CE|PE|CALL|PUT)(?=[^A-Z]|$)/);
  if (sk) { k = +sk[1]; rest = rest.replace(sk[0], " "); }
  else rest = rest.replace(typeM[0], typeM[1] + " ");

  let year = null, month = null, day = null, m;
  if ((m = rest.match(/(\d{4})-(\d{2})-(\d{2})/))) { // 2026-12-29
    year = +m[1]; month = +m[2]; day = +m[3];
  } else if ((m = rest.match(/(?<!\d)(\d{1,2})[\/-](\d{1,2})[\/-](\d{4})(?!\d)/))) { // 29-12-2026, 29/12/2026
    day = +m[1]; month = +m[2]; year = +m[3];
  } else if ((m = rest.match(new RegExp(`(?<![\\d.,])(\\d{1,2})[^A-Z0-9]{0,3}(?:ST|ND|RD|TH)?[^A-Z0-9]{0,4}(?:W(?![A-Z])[^A-Z0-9]{0,3})?${MON_RE}${YEAR_RE}`)))) {
    // 30 DEC, 30th w DEC, 30-Dec-2026, 30DEC26. Zerodha prints the "rd"/"th" raised and the weekly "w" as a
    // tiny icon, which OCR turns into stray marks ("3° » DEC", "3\" w DEC"): up to a few of those are allowed.
    day = +m[1]; month = MONTHS.indexOf(m[2]) + 1; year = yearOf(m[3], m[4]);
  } else if ((m = rest.match(new RegExp(`(?<![A-Z])${MON_RE}${YEAR_RE}`)))) {
    // DEC, DEC 2026, DEC26 (monthly expiry)
    month = MONTHS.indexOf(m[1]) + 1; year = yearOf(m[2], m[3]);
  }
  if (!month) return null;
  if (day != null && (day < 1 || day > 31)) day = null;
  rest = m ? rest.replace(m[0], " ") : rest;

  if (kind !== "F" && k == null) {
    const sm = rest.match(/(?<![\d.,])(\d{1,6}(?:\.\d{1,2})?)(?![\d,])/); // otherwise the first plain number left
    if (!sm) return null;
    k = +sm[1];
    rest = rest.replace(sm[0], " ");
  }
  return { contract: { u, kind, year, month, day, k }, rest };
}

/** Integer quantity in some text: "-75", "+150", "1,950" (not prices like 125.40). */
function findQty(text) {
  const m = norm(text).match(/(?:^|[\s:(|])([-+]?\d{1,3}(?:,\d{2,3})+|[-+]?\d+)(?=$|[\s)|])/g);
  if (!m) return null;
  for (const tok of m) {
    const n = +tok.replace(/[\s:(|]/g, "").replace(/,/g, "");
    if (Number.isFinite(n) && n !== 0) return n;
  }
  return null;
}

/** One contract from text: tries a compact trading symbol first, then words. */
export function parseContract(text, syms) {
  for (const token of norm(text).split(/[\s,;|]+/)) {
    const c = token.length >= 8 && parseTradingSymbol(token, syms);
    if (c) return { contract: c, rest: norm(text).replace(token, " ") };
  }
  return parseWords(text, syms);
}

/** CSV text to rows of cells (handles quotes, commas or semicolons or tabs). */
export function parseCSV(text) {
  const src = String(text).replace(/^﻿/, "");
  const first = src.split(/\r?\n/).find((l) => l.trim()) || "";
  const delim = [",", ";", "\t"].sort((a, b) => first.split(b).length - first.split(a).length)[0];
  const rows = [];
  let row = [], cell = "", q = false;
  for (let i = 0; i < src.length; i++) {
    const ch = src[i];
    if (q) {
      if (ch === '"' && src[i + 1] === '"') { cell += '"'; i++; }
      else if (ch === '"') q = false;
      else cell += ch;
    } else if (ch === '"') q = true;
    else if (ch === delim) { row.push(cell.trim()); cell = ""; }
    else if (ch === "\n" || ch === "\r") {
      if (ch === "\r" && src[i + 1] === "\n") i++;
      row.push(cell.trim()); cell = "";
      if (row.some((c) => c !== "")) rows.push(row);
      row = [];
    } else cell += ch;
  }
  row.push(cell.trim());
  if (row.some((c) => c !== "")) rows.push(row);
  return rows;
}

const COLS = {
  inst: /^(instrument|symbol|trading ?symbol|tradingsymbol|scrip|script|contract|contract ?name|security|instrument ?name|name|underlying)$/i,
  qty: /^(net ?qty\.?|net ?quantity|qty\.?|quantity|net|position|open ?qty\.?|current ?qty\.?|lots?|no\.? of lots)$/i,
  // quantity at the start of the day (the base position): overnight / carry-forward / BOD quantity
  bod: /^(overnight ?(qty\.?|quantity)?|carry ?forward ?(qty\.?|quantity)?|cf ?qty\.?|bod ?(qty\.?|quantity)?|day ?start ?qty\.?)$/i,
  side: /^(side|buy\/sell|b\/s|transaction ?type|trade ?type|action|direction)$/i,
  type: /^(type|option ?type|opt ?type|instrument ?type|ce\/pe|call\/put)$/i,
  expiry: /expiry/i,
  strike: /strike/i,
};

/** Candidates from a CSV: broker exports (Instrument + Qty) or the template (Symbol, Type, Expiry, Strike, Qty). */
export function candidatesFromCSV(text, syms) {
  const rows = parseCSV(text);
  const head = (c) => String(c).replace(/[_.]+/g, " ").replace(/\s+/g, " ").trim(); // open_qty -> open qty
  const hi = rows.findIndex((r) => r.filter((c) => Object.values(COLS).some((re) => re.test(head(c)))).length >= 2);
  if (hi < 0) return { error: "Couldn't find a header row with an instrument/symbol column and a quantity column." };
  const h = rows[hi].map(head);
  const col = (key) => h.findIndex((c) => COLS[key].test(c));
  // a full contract name (trading symbol, instrument) beats a bare underlying or symbol column next to it
  const instCol = () => {
    const strong = h.findIndex((c) => /^(trading ?symbol|tradingsymbol|instrument( ?name)?|contract( ?name)?|scrip|script|security)$/i.test(c));
    return strong >= 0 ? strong : col("inst");
  };
  const ci = { inst: instCol(), qty: col("qty"), side: col("side"), type: col("type"), expiry: col("expiry"), strike: col("strike"),
    bod: col("bod") };
  if (ci.inst < 0 || ci.qty < 0) return { error: "The CSV needs an instrument/symbol column and a quantity column." };
  const qtyIsLots = /lot/i.test(h[ci.qty]);
  const out = [];
  for (const r of rows.slice(hi + 1)) {
    const cell = (i) => (i >= 0 ? r[i] || "" : "");
    const text = [cell(ci.inst), cell(ci.expiry), cell(ci.strike), cell(ci.type)].join(" ").trim();
    if (!text || /SUMMARY|^TOTAL\b/i.test(cell(ci.inst)) || r.some((c) => /^Z?=+\s*SUMMARY\s*=+Z?$/i.test(c))) continue; // summary / total rows
    const num = (i) => { const x = Number(String(cell(i)).replace(/[,\s]/g, "")); return String(cell(i)).trim() && Number.isFinite(x) ? x : null; };
    let qty = num(ci.qty);
    const bodQty = ci.bod >= 0 ? num(ci.bod) ?? 0 : undefined;
    if (qty === 0 && !bodQty) continue; // closed, and not held at the start of the day either
    const side = norm(cell(ci.side));
    if (qty != null && /^(S|SELL|SHORT|SLD|SOLD)$/.test(side)) qty = -Math.abs(qty);
    if (qty != null && /^(B|BUY|LONG|BOT|BOUGHT)$/.test(side)) qty = Math.abs(qty);
    const p = parseContract(text, syms);
    out.push(p ? { raw: r.join(", "), ...p.contract, qty, qtyIsLots, ...(bodQty !== undefined ? { bodQty } : {}) }
      : { raw: r.join(", "), error: "Contract not recognised" });
  }
  return { candidates: out };
}

/**
 * Candidates from OCR text lines of a positions screenshot. A line with a contract takes the first whole
 * number left on it as the quantity; if there's none, a nearby line with "Qty" (phone layouts) is used.
 */
export function candidatesFromText(lines, syms) {
  const out = [];
  const src = lines.map((l) => String(l ?? "")).filter((l) => l.trim());
  const L = src.map(norm);
  // a table with an overnight (start of day) and an open (now) quantity column, in that order: the first two whole
  // numbers on a row are those two (e.g. tradingsymbol, underlying, overnight_qty, open_qty, delta, ...)
  const hdr = L.find((l) => /OVERNIGHT|CARRY ?FORWARD|BOD ?QTY/.test(l) && /OPEN|CURRENT|NET/.test(l));
  const twoQty = hdr && hdr.search(/OVERNIGHT|CARRY ?FORWARD|BOD ?QTY/) < hdr.search(/OPEN|CURRENT|NET/);
  L.forEach((line, i) => {
    if (/SUMMARY/.test(line)) return;
    const p = parseContract(line, syms);
    if (!p) return;
    if (twoQty) {
      const ints = (norm(p.rest).match(/(?:^|\s)([-+]?\d{1,3}(?:,\d{2,3})+|[-+]?\d+)(?=$|\s)/g) || [])
        .map((t) => +t.trim().replace(/,/g, ""));
      if (ints.length >= 2) {
        out.push({ raw: src[i].trim(), ...p.contract, bodQty: ints[0], qty: ints[1], qtyIsLots: false });
        return;
      }
    }
    let qty = findQty(p.rest);
    if (qty == null) {
      for (const near of [L[i + 1], L[i - 1], L[i + 2]]) {
        if (near && /QTY|QUANTITY/.test(near)) { qty = findQty(near.replace(/.*?(QTY\.?|QUANTITY)/, " ")); if (qty != null) break; }
      }
    }
    out.push({ raw: src[i].trim(), ...p.contract, qty, qtyIsLots: false });
  });
  // the same contract read twice (e.g. a name line and a symbol line) counts once
  const seen = new Set();
  return out.filter((c) => {
    const key = [c.u, c.kind, c.year, c.month, c.day, c.k, c.qty, c.bodQty].join("|");
    if (seen.has(key)) return false;
    seen.add(key);
    return true;
  });
}

/**
 * Exact expiry for a candidate, from the underlying's expiries ("YYYYMMDD", sorted).
 * With a day: that date. Without: the last expiry of the month (the monthly contract).
 * Without a year: the nearest such month from `today` (YYYYMMDD) onwards.
 */
export function resolveExpiry(c, expiries, today) {
  const ym = (pe) => [+pe.slice(0, 4), +pe.slice(4, 6), +pe.slice(6, 8)];
  let list = expiries.filter((pe) => { const [y, mo] = ym(pe); return mo === c.month && (c.year == null || y === c.year); });
  if (c.year == null && today) {
    const later = list.filter((pe) => pe >= today);
    if (later.length) list = later;
    const firstYear = list.length ? ym(list[0])[0] : null;
    list = list.filter((pe) => ym(pe)[0] === firstYear);
  }
  if (c.day != null) {
    const exact = list.find((pe) => ym(pe)[2] === c.day);
    if (exact) return exact;
    // "NIFTY 26 DEC 26000 CE": some brokers put a two-digit year before the month
    if (c.year == null && c.day >= 20) return resolveExpiry({ ...c, year: 2000 + c.day, day: null }, expiries, today);
    return null;
  }
  return list.length ? list[list.length - 1] : null;
}

/** Template for the "own CSV" format. */
export const CSV_TEMPLATE = [
  "Symbol,Type,Expiry,Strike,Qty",
  "NIFTY,FUT,2026-12-29,,65",
  "NIFTY,CE,2026-12-29,26000,-65",
  "NIFTY,PE,2026-12-29,25000,65",
  "RELIANCE,FUT,DEC 2026,,-500",
].join("\n") + "\n";
