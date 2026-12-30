// Client (PAN) position limits in index options, on a FutEq (delta) basis, and which positions to cut when one is
// exceeded. Pure: tests/test_span.py runs it in node.
//
// Rules: NSE/SURV/70553 (30 Sep 2025), as changed by NSE/SURV/71673 (5 Dec 2025), 75524 (31 Jul 2026) and
// 77779 (4 Dec 2026, in force from 7 Dec 2026). End-of-day limits: NSE/SURV/68845 (30 Jun 2025).
// - Each index on its own; index options only (index futures have separate limits).
// - Long side = long calls + short puts, short side = long puts + short calls; net = long side - short side.
//   Value = quantity x delta x index price.
// - Extra room: cash and equivalents on the long side, shares held on the short side, for net and gross alike.
import { unhedgedUnits } from "./shortfall.js";

const CR = 1e7;
export const LIMITS = {
  intraday: { net: 5000 * CR, gross: 10000 * CR },
  eod: { net: 1500 * CR, gross: 10000 * CR },
};
export const EXPIRY_MIN = 15 * 60 + 30;   // contracts expire at 15:30 (NSE/SURV/77779 point 2.5)
export const NO_CURE_MIN = 14 * 60 + 45;  // no 15-minute cure period for snapshots after 14:45

const dayNo = (d) => Date.UTC(+d.slice(0, 4), +d.slice(4, 6) - 1, +d.slice(6, 8)) / 864e5;

// Minutes from a snapshot (date YYYYMMDD, whole minutes since midnight IST) to 15:30 on the expiry date, in calendar
// days. Never negative.
export const minutesToExpiry = (date, min, pe) => Math.max(0, (dayNo(pe) - dayNo(date)) * 1440 + EXPIRY_MIN - Math.floor(min));

// standard normal distribution function (Abramowitz & Stegun 26.2.17, error under 1e-7)
function cdf(x) {
  const t = 1 / (1 + 0.2316419 * Math.abs(x));
  const tail = Math.exp(-x * x / 2) / Math.sqrt(2 * Math.PI)
    * t * (0.31938153 + t * (-0.356563782 + t * (1.781477937 + t * (-1.821255978 + t * 1.330274429))));
  return x >= 0 ? 1 - tail : tail;
}

// The circular's Black-Scholes delta: N(d1) for a call, N(d1) - 1 for a put. vol and rate are fractions (0.12, 0.06).
export function circularDelta(kind, spot, k, vol, rate, minutes) {
  const T = minutes / 525600;
  const d1 = T > 0 && vol > 0
    ? (Math.log(spot / k) + (rate + 0.5 * vol * vol) * T) / (vol * Math.sqrt(T))
    : (spot > k ? 1 : spot < k ? -1 : 0) * Infinity || 0;
  const n = d1 === Infinity ? 1 : d1 === -Infinity ? 0 : cdf(d1);
  return kind === "C" ? n : n - 1;
}

// Does a contract count? Not once expired; at the end of the day, not on its expiry day either.
export const counts = (pe, date, min, eod) => (pe === date ? !eod && min < EXPIRY_MIN : pe > date);

// rows: { qty (minus = sold), d: delta per unit }. Returns the long side, short side (both >= 0) and net, in rupees.
export function exposure(rows, spot) {
  let long = 0, short = 0;
  for (const r of rows) {
    const v = r.qty * r.d * spot;
    if (v > 0) long += v; else short -= v;
  }
  return { long, short, net: long - short };
}

// The three checks: value against limit + credit. limits: LIMITS.intraday or .eod; cash, stock in rupees.
export function checkLimits(e, limits, { cash = 0, stock = 0 } = {}) {
  const row = (key, value, base, credit) => ({ key, value, limit: base + credit, over: Math.max(0, value - base - credit) });
  const checks = [
    row("net", Math.abs(e.net), limits.net, e.net < 0 ? stock : cash),
    row("long", e.long, limits.gross, cash),
    row("short", e.short, limits.gross, stock),
  ];
  return { checks, breach: checks.some((c) => c.over > 0) };
}

// Which positions to cut, and by how much, so that no limit is exceeded. Only reduces positions held.
// positions: { u, kind, pe, k, qty, lot }; deltas: delta per unit, same order. aim: bring a breached limit down to this
// share of it, as deltas keep moving. Cuts the most delta per lot first (the cure period is 15 minutes, so fewest
// lots matter most); with unhedgedFirst, unhedged sold options before hedged ones; bought options last, if allowed.
// Worked out a contract at a time, not a lot at a time: a position at the limit can be tens of thousands of lots.
export function planLimit(positions, deltas, spot, limits, { cash = 0, stock = 0, aim = 1, allowed = () => true, sellLongOptions = false, unhedgedFirst = false } = {}) {
  const n = positions.length, rem = positions.map((p) => Math.abs(p.qty)), cut = new Array(n).fill(0);
  const per = positions.map((p, i) => Math.sign(p.qty) * deltas[i] * spot); // rupees of exposure per unit held
  const now = () => exposure(positions.map((p, i) => ({ qty: Math.sign(p.qty) * rem[i], d: deltas[i] })), spot);
  // cut one side (1 long, -1 short) by at least `need` rupees, rounded up to whole lots
  const reduce = (side, need) => {
    const idx = positions.map((p, i) => i)
      .filter((i) => per[i] * side > 1e-9 && allowed(positions[i], i) && (sellLongOptions || positions[i].qty < 0))
      .sort((a, b) => (positions[a].qty > 0) - (positions[b].qty > 0) || Math.abs(per[b]) - Math.abs(per[a]) || positions[a].pe.localeCompare(positions[b].pe));
    for (const nakedOnly of unhedgedFirst ? [true, false] : [false]) {
      for (const i of idx) {
        if (need <= 0.5) return;
        const lot = positions[i].lot > 1 ? positions[i].lot : 1;
        const max = nakedOnly ? Math.floor(unhedgedUnits(positions, rem)[i] / lot) * lot : rem[i];
        const units = Math.min(max, Math.ceil(need / Math.abs(per[i]) / lot - 1e-9) * lot);
        cut[i] += units; rem[i] -= units; need -= units * Math.abs(per[i]);
      }
    }
  };
  const start = now(), before = checkLimits(start, limits, { cash, stock });
  const capOf = (side, base) => base + (side > 0 ? cash : stock);
  if (before.breach) {
    const main = start.net < 0 ? -1 : 1, sideOf = (e, s) => (s > 0 ? e.long : e.short);
    // the side against the net first: cutting it makes the net larger, which the other side's cut then has to cover
    for (const s of [-main, main]) {
      const cap = capOf(s, limits.gross), v = sideOf(now(), s);
      if (v > cap) reduce(s, v - cap * aim);
    }
    const cap = capOf(main, limits.net), v = now().net * main;
    if (v > cap) reduce(main, v - cap * aim);
  }
  const end = now(), after = checkLimits(end, limits, { cash, stock });
  return { cut, start, end, before, after, covered: !after.breach };
}
