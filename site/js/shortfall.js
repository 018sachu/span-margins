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

// order "ideal": which positions go first matters more than how few lots it takes. Nearest expiry first (expiries
// more than 15 days away count as one); within it, sold options with the least premium left (as a share of the
// underlying's price) first: they cost the least to buy back and have the least left to earn. Then the rest. With
// unhedgedFirst, unhedged sold options (least premium first) go before any hedged leg. Later groups are touched only when the
// earlier ones have nothing left that frees funds. order "fewest": the cuts that free the most per lot.
// Returns rem (units still held) -> groups of positions in the order they're cut: tests on the position's index, where
// .cheapest means "the least premium first" within the group. premium: per position, as described above.
// Expiries more than 15 days away are one group (premium decides there, not the date); nearer ones go nearest first.
export const FAR_DAYS = 15;
const ymdDate = (s) => new Date(Date.UTC(+s.slice(0, 4), +s.slice(4, 6) - 1, +s.slice(6, 8)));
export function expiryGroup(pe, today) {
  const t = today ? ymdDate(today) : new Date();
  const days = (ymdDate(pe) - t) / 864e5;
  return days > FAR_DAYS ? "far" : pe;
}

function cutOrder(unders, positions, { today, unhedgedFirst, order }) {
  // premium left on a sold option, as a share of its underlying's price: the least is cut first (cheapest to buy back)
  const sold = positions.map((p) => p.kind !== "F" && p.qty < 0);
  const premium = positions.map((p, i) => {
    const o = sold[i] && optionOf(unders[p.u], p);
    return o ? o.p / (underlyingPrice(unders[p.u], o) || 1) : 0;
  });
  const grp = positions.map((p) => expiryGroup(p.pe, today));
  const expiries = [...new Set(grp)].sort();   // "far" sorts after every YYYYMMDD date
  const cheapest = (test) => Object.assign(test, { cheapest: true });
  const passesFor = (rem) => {
    const naked = unhedgedFirst ? unhedgedUnits(positions, rem) : null, passes = [];
    if (order === "ideal") {
      for (const g of expiries) {
        const at = (i) => grp[i] === g;
        if (naked) passes.push(cheapest((i) => at(i) && naked[i] > 0));
        passes.push(cheapest((i) => at(i) && sold[i]), at);
      }
    } else {
      for (const t of today ? [true, false] : [null]) {
        const at = (i) => t === null || t === (positions[i].pe === today);
        if (naked) passes.push((i) => at(i) && naked[i] > 0);
        passes.push(at);
      }
    }
    return passes;
  };
  return { passesFor, premium };
}
// units cut at a time: a lot, or up to 50 slices when the lot size isn't known
const stepOf = (p) => (p.lot > 1 ? p.lot : Math.max(1, Math.ceil(Math.abs(p.qty) / 50)));

// Delta plan: cut positions of one underlying, one lot at a time, until its net delta (quantity x delta) is at least
// reduceBy closer to zero. Only positions on the net delta's side help; a cut that would turn the net delta to the
// other side is never made, so it can stop a little short. Same order of cuts as planReduction.
// deltaOf(p): the contract's delta per unit (null if it's not in the file).
export function planDelta(unders, positions, u, reduceBy, { deltaOf, today = null, allowed = () => true, sellLongOptions = false, unhedgedFirst = false, order = "fewest" }) {
  const rem = positions.map((p) => Math.abs(p.qty)), step = positions.map(stepOf);
  const per = positions.map((p) => (p.u === u ? Math.sign(p.qty) * (deltaOf(p) ?? 0) : 0)); // delta per unit held
  const start = per.reduce((t, d, i) => t + d * rem[i], 0), side = Math.sign(start);
  const { passesFor, premium } = cutOrder(unders, positions, { today, unhedgedFirst, order });
  const may = positions.map((p, i) => p.u === u && (sellLongOptions || !isLongOption(p)) && allowed(p, i) && per[i] * side > 1e-6);
  const cut = positions.map(() => 0);
  let net = start;
  for (let guard = 0; Math.abs(start) - net * side < reduceBy - 1e-6 && guard < 20000; guard++) {
    const left = reduceBy - (Math.abs(start) - net * side);
    let best = null;
    for (const inPass of passesFor(rem)) {
      for (let i = 0; i < positions.length; i++) {
        if (!may[i] || !rem[i] || !inPass(i)) continue;
        const units = Math.min(step[i], rem[i]), gain = per[i] * side * units;
        if (gain > net * side + 1e-6) continue; // would go past zero
        if (inPass.cheapest && best && Math.abs(premium[i] - premium[best.i]) > 1e-9) {
          if (premium[i] < premium[best.i]) best = { i, units, gain };
          continue;
        }
        const covers = gain >= left - 1e-6, bestCovers = best && best.gain >= left - 1e-6;
        if (!best || (covers && (!bestCovers || gain < best.gain)) || (!covers && !bestCovers && gain > best.gain)) best = { i, units, gain };
      }
      if (best) break;
    }
    if (!best) break;
    cut[best.i] += best.units; rem[best.i] -= best.units; net -= side * best.gain;
  }
  return { start, end: net, reduced: Math.abs(start) - Math.abs(net), covered: Math.abs(start) - net * side >= reduceBy - 1e-6, cut };
}

// pairSides: a sold call and a sold put of the same underlying and expiry (a strangle, an iron condor's short legs)
// are cut together, lot for lot, so the position stays balanced; once one side is used up the other is cut alone.
// It's only a preference: the plan also tries cutting one side only, and one lot that covers the whole shortfall,
// and keeps the balanced plan unless another covers the shortfall with clearly fewer lots (at least a quarter fewer).
export function planReduction(unders, positions, target, cfg, opts = {}) {
  if (!opts.pairSides) return planCuts(unders, positions, target, cfg, opts);
  const lots = (pl) => pl.rows.reduce((t, r) => t + r.cut / stepOf(r.p), 0);
  const plans = [planCuts(unders, positions, target, cfg, opts), planCuts(unders, positions, target, cfg, { ...opts, pairSides: false })];
  const single = singleLot(unders, positions, target, cfg, opts);
  if (single) plans.push(single);
  const [paired, ...others] = plans;
  const alt = others.filter((pl) => pl.covered).reduce((b, pl) => (!b || lots(pl) < lots(b) ? pl : b), null);
  if (!alt) return paired;
  return !paired.covered || lots(alt) <= 0.75 * lots(paired) + 1e-9 ? alt : paired;
}

// one lot of one position that frees the whole target by itself: of those, the one with the least premium to pay
// (a sold option's buy-back), then the one that frees the least (the least to undo)
function singleLot(unders, positions, target, cfg, opts) {
  let best = null;
  const cost = (pl) => pl.rows.reduce((t, r) => t + (r.p.kind !== "F" && r.p.qty < 0 ? r.cut * (opts.priceOf?.(r.p) || 0) : 0), 0);
  positions.forEach((p, i) => {
    if (!(opts.sellLongOptions || !isLongOption(p)) || !(opts.allowed || (() => true))(p, i)) return;
    const pl = planCuts(unders, positions, target, cfg, { ...opts, pairSides: false, allowed: (q, k) => k === i, maxSteps: 1 });
    if (!pl.covered) return;
    if (!best || cost(pl) < cost(best) - 0.5 || (Math.abs(cost(pl) - cost(best)) <= 0.5 && pl.freed < best.freed)) best = pl;
  });
  return best;
}

function planCuts(unders, positions, target, cfg, { today = null, cash = true, allowed = () => true, priceOf, sellLongOptions = false, unhedgedFirst = false, order = "fewest", pairSides = false, maxSteps = 2000 } = {}) {
  const n = positions.length;
  const step = positions.map(stepOf);
  const rem = positions.map((p) => Math.abs(p.qty));
  const legs = (i, r) => ({ ...positions[i], qty: Math.sign(positions[i].qty) * r });
  // per underlying, the engine's rows don't depend on other underlyings: recompute only the one that changes
  const syms = [...new Set(positions.map((p) => p.u))];
  const groupOf = (u, override) => {
    const list = [];
    positions.forEach((p, i) => {
      if (p.u !== u) return;
      const r = override && override.has(i) ? override.get(i) : rem[i];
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
  const { passesFor, premium } = cutOrder(unders, positions, { today, unhedgedFirst, order });
  const groups = new Map(syms.map((u) => [u, groupOf(u)]));
  const start = combine(groups);
  let cur = start, freed = 0, released = 0, cashFlow = 0;
  const cut = new Array(n).fill(0), relBy = new Array(n).fill(0), cashBy = new Array(n).fill(0);
  for (let guard = 0; freed < target - 0.5 && guard < maxSteps; guard++) {
    const cands = [...Array(n).keys()].filter((i) => rem[i] > 0 && (sellLongOptions || !isLongOption(positions[i])) && allowed(positions[i], i));
    // the other side's sold option to cut with i (the one with the most lots left), when pairing
    const partnerOf = (i) => {
      const p = positions[i];
      if (!pairSides || p.kind === "F" || p.qty >= 0) return -1;
      let j = -1;
      for (const k of cands) {
        const q = positions[k];
        if (q.u === p.u && q.pe === p.pe && q.kind !== "F" && q.kind !== p.kind && q.qty < 0 && (j < 0 || rem[k] > rem[j])) j = k;
      }
      return j;
    };
    let best = null;
    // the first group with a cut that frees funds is used
    for (const inPass of passesFor(rem)) {
      for (const i of cands) {
        if (!inPass(i)) continue;
        const j = partnerOf(i), legsCut = new Map([[i, Math.max(0, rem[i] - step[i])]]);
        if (j >= 0) legsCut.set(j, Math.max(0, rem[j] - step[j]));
        const g = groupOf(positions[i].u, legsCut);
        const gs = new Map(groups).set(positions[i].u, g);
        const m = combine(gs);
        const cfs = new Map([...legsCut].map(([k, r2]) => {
          const p = positions[k];
          return [k, cash && p.kind !== "F" ? Math.sign(p.qty) * (rem[k] - r2) * (priceOf(p) || 0) : 0];
        }));
        const cf = [...cfs.values()].reduce((a, b) => a + b, 0);
        const gain = cur - m + cf;
        if (gain <= 0.5) continue;
        const move = { i, legsCut, cfs, g, m, cf, gain };
        if (inPass.cheapest && best && Math.abs(premium[i] - premium[best.i]) > 1e-9) {
          if (premium[i] < premium[best.i]) best = move;
          continue;
        }
        // the most freed per cut, but once one cut covers what's left, the smallest such cut (least to undo)
        const left = target - freed, covers = gain >= left - 0.5, bestCovers = best && best.gain >= left - 0.5;
        if (!best || (covers && (!bestCovers || gain < best.gain)) || (!covers && !bestCovers && gain > best.gain))
          best = move;
      }
      if (best) break;
    }
    if (!best) break;
    const { i } = best;
    for (const [k, r2] of best.legsCut) {          // a pair's released margin is shared between its two legs
      relBy[k] += (cur - best.m) / best.legsCut.size; cashBy[k] += best.cfs.get(k);
      cut[k] += rem[k] - r2; rem[k] = r2;
    }
    released += cur - best.m; cashFlow += best.cf;
    groups.set(positions[i].u, best.g);
    cur = best.m; freed += best.gain;
  }
  return { start, end: cur, freed, released, cashFlow, covered: freed >= target - 0.5,
    rows: positions.map((p, i) => ({ p, i, cut: cut[i], left: rem[i], released: relBy[i], cash: cashBy[i] })).filter((x) => x.cut > 0) };
}
