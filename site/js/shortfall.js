// Which positions to cut to free a given amount (the Shortfall page). Pure: tests/test_span.py runs it in node.
import { portfolioMargin, underlyingPrice } from "./margin.js";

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

// A sold option that is out of the money: call strike above the underlying's price, put strike below it.
// MCX options are on a future, so they compare with that future's price.
const optionOf = (under, p) => under.options.find((x) => x.pe === p.pe && x.o === p.kind && x.k === p.k);
export function isOtmShort(under, p) {
  if (p.kind === "F" || p.qty >= 0 || !under) return false;
  const o = optionOf(under, p);
  const s = underlyingPrice(under, o || {});
  return !!s && (p.kind === "C" ? p.k > s : p.k < s);
}

// order "ideal": which positions go first matters more than how few lots it takes. Nearest expiry first; within an
// expiry, out-of-the-money sold options, those with the least premium left (as a share of the underlying's price)
// first: they cost the least to buy back and have the least left to earn. Then the rest. With unhedgedFirst, an expiry's unhedged sold options
// (out-of-the-money ones first) go before any hedged leg. Later groups are touched only when the
// earlier ones have nothing left that frees funds. order "fewest": the cuts that free the most per lot.
export function planReduction(unders, positions, target, cfg, { today = null, cash = true, allowed = () => true, priceOf, sellLongOptions = false, unhedgedFirst = false, order = "fewest" } = {}) {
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
  const otm = positions.map((p) => isOtmShort(unders[p.u], p));
  // ideal order, out-of-the-money sold options: premium left, as a share of the underlying's price
  const premium = positions.map((p, i) => {
    const o = otm[i] && optionOf(unders[p.u], p);
    return o ? o.p / underlyingPrice(unders[p.u], o) : 0;
  });
  const expiries = [...new Set(positions.map((p) => p.pe))].sort();
  const groups = new Map(syms.map((u) => [u, groupOf(u)]));
  const start = combine(groups);
  let cur = start, freed = 0, released = 0, cashFlow = 0;
  const cut = new Array(n).fill(0), relBy = new Array(n).fill(0), cashBy = new Array(n).fill(0);
  for (let guard = 0; freed < target - 0.5 && guard < 2000; guard++) {
    const cands = [...Array(n).keys()].filter((i) => rem[i] > 0 && (sellLongOptions || !isLongOption(positions[i])) && allowed(positions[i], i));
    let best = null;
    const naked = unhedgedFirst ? unhedgedUnits(positions, rem) : null;
    // groups of candidates, in the order they're cut: the first one with a cut that frees funds is used
    const passes = [];
    if (order === "ideal") {
      for (const pe of expiries) {
        const at = (i) => positions[i].pe === pe;
        const cheapest = (test) => Object.assign(test, { cheapest: true });
        if (naked) passes.push(cheapest((i) => at(i) && naked[i] > 0 && otm[i]), (i) => at(i) && naked[i] > 0);
        passes.push(cheapest((i) => at(i) && otm[i]), at);
      }
    } else {
      for (const t of today ? [true, false] : [null]) {
        const at = (i) => t === null || t === (positions[i].pe === today);
        if (naked) passes.push((i) => at(i) && naked[i] > 0);
        passes.push(at);
      }
    }
    for (const inPass of passes) {
      for (const i of cands) {
        if (!inPass(i)) continue;
        const r2 = Math.max(0, rem[i] - step[i]);
        const g = groupOf(positions[i].u, [i, r2]);
        const gs = new Map(groups).set(positions[i].u, g);
        const m = combine(gs);
        const units = rem[i] - r2, p = positions[i];
        const cf = cash && p.kind !== "F" ? Math.sign(p.qty) * units * (priceOf(p) || 0) : 0;
        const gain = cur - m + cf;
        if (gain <= 0.5) continue;
        if (inPass.cheapest && best && Math.abs(premium[i] - premium[best.i]) > 1e-9) {
          if (premium[i] < premium[best.i]) best = { i, r2, g, m, cf, gain };
          continue;
        }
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
