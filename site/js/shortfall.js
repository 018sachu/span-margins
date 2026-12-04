// Which positions to cut to free a given amount (the Shortfall page). Pure: tests/test_span.py runs it in node.
import { portfolioMargin } from "./margin.js";

// Greedy plan: cut one lot at a time, each time the cut that frees the most funds (or, when one cut covers
// what's left, the smallest cut that does), until the shortfall is covered. Contracts expiring today go first;
// with unhedgedFirst, within each of those, sold options not covered by bought ones go before hedged legs (SPAN
// often frees more by cutting a spread's short leg, as the spread's loss sets the margin, but that leaves the
// naked risk on). Freed = margin released (+ option cash flow when counted:
// selling a bought option brings its premium in, buying back a sold one pays its premium out).
// bought options are hedges: not sold to cover a shortfall unless sellLongOptions is set
export const isLongOption = (p) => p.kind !== "F" && p.qty > 0;

// Units of each position that are an unhedged sold option: per underlying and option type (calls, puts), the sold
// units not covered by bought ones (of any strike or expiry). A sold option shares its type's uncovered units, so
// a short call in a bull call spread plus a naked short call are both cut-first until the calls are fully covered.
// rem: units still held per position (default: all of them).
export function unhedgedUnits(positions, rem = positions.map((p) => Math.abs(p.qty))) {
  const sold = new Map(), bought = new Map(), key = (p) => `${p.u}|${p.kind}`;
  positions.forEach((p, i) => {
    if (p.kind === "F" || !rem[i]) return;
    const m = p.qty < 0 ? sold : bought;
    m.set(key(p), (m.get(key(p)) || 0) + rem[i]);
  });
  return positions.map((p, i) => (p.kind === "F" || p.qty > 0 ? 0
    : Math.min(rem[i], Math.max(0, (sold.get(key(p)) || 0) - (bought.get(key(p)) || 0)))));
}

export function planReduction(unders, positions, target, cfg, { today = null, cash = true, allowed = () => true, priceOf, sellLongOptions = false, unhedgedFirst = false } = {}) {
  const n = positions.length;
  const step = positions.map((p) => {
    const q = Math.abs(p.qty);
    const lot = p.lot > 1 ? p.lot : 1;
    return lot > 1 ? lot : Math.max(1, Math.ceil(q / 50)); // no lot size: cut in up to 50 slices
  });
  const rem = positions.map((p) => Math.abs(p.qty));
  const legs = (i, r) => ({ ...positions[i], qty: Math.sign(positions[i].qty) * r });
  // per underlying, the engine's rows don't depend on other underlyings: recompute only the one that changes
  const syms = [...new Set(positions.map((p) => p.u))];
  const groupOf = (u, override) => {
    const list = [];
    positions.forEach((p, i) => {
      if (p.u !== u) return;
      const r = override && override[0] === i ? override[1] : rem[i];
      if (r > 0) list.push(legs(i, r));
    });
    if (!list.length) return { span: 0, spanRaw: 0, exposure: 0, other: 0 };
    const res = portfolioMargin(unders, list, cfg);
    return { span: res.span, spanRaw: res.byUnderlying.reduce((s, x) => s + x.spanRaw, 0), exposure: res.exposure, other: res.otherMargins };
  };
  const combine = (gs) => {
    let span = 0, rawSum = 0, rest = 0;
    for (const g of gs.values()) { span += g.span; rawSum += g.spanRaw; rest += g.exposure + g.other; }
    return (cfg.portfolio_option_value ? Math.max(0, rawSum) : span) + rest;
  };
  const groups = new Map(syms.map((u) => [u, groupOf(u)]));
  const start = combine(groups);
  let cur = start, freed = 0, released = 0, cashFlow = 0;
  const cut = new Array(n).fill(0), relBy = new Array(n).fill(0), cashBy = new Array(n).fill(0);
  for (let guard = 0; freed < target - 0.5 && guard < 2000; guard++) {
    const cands = [...Array(n).keys()].filter((i) => rem[i] > 0 && (sellLongOptions || !isLongOption(positions[i])) && allowed(positions[i], i));
    let best = null;
    // today's expiries first, then the rest; within each, unhedged sold options first when asked
    const passes = [];
    for (const t of today ? [true, false] : [null]) for (const nk of unhedgedFirst ? [true, false] : [false]) passes.push([t, nk]);
    for (const [pass, nakedOnly] of passes) {
      const naked = nakedOnly ? unhedgedUnits(positions, rem) : null;
      for (const i of cands) {
        if (pass !== null && pass !== (positions[i].pe === today)) continue;
        if (nakedOnly && !(naked[i] > 0)) continue;
        const r2 = Math.max(0, rem[i] - step[i]);
        const g = groupOf(positions[i].u, [i, r2]);
        const gs = new Map(groups).set(positions[i].u, g);
        const m = combine(gs);
        const units = rem[i] - r2, p = positions[i];
        const cf = cash && p.kind !== "F" ? Math.sign(p.qty) * units * (priceOf(p) || 0) : 0;
        const gain = cur - m + cf;
        if (gain <= 0.5) continue;
        // the most freed per cut, but once one cut covers what's left, the smallest such cut (least to undo)
        const left = target - freed, covers = gain >= left - 0.5, bestCovers = best && best.gain >= left - 0.5;
        if (!best || (covers && (!bestCovers || gain < best.gain)) || (!covers && !bestCovers && gain > best.gain))
          best = { i, r2, g, m, cf, gain };
      }
      if (best) break;
    }
    if (!best) break;
    const { i } = best;
    relBy[i] += cur - best.m; cashBy[i] += best.cf;
    released += cur - best.m; cashFlow += best.cf;
    cut[i] += rem[i] - best.r2; rem[i] = best.r2;
    groups.set(positions[i].u, best.g);
    cur = best.m; freed += best.gain;
  }
  return { start, end: cur, freed, released, cashFlow, covered: freed >= target - 0.5,
    rows: positions.map((p, i) => ({ p, i, cut: cut[i], left: rem[i], released: relBy[i], cash: cashBy[i] })).filter((x) => x.cut > 0) };
}
