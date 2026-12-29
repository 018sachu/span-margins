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
// first: they cost the least to buy back and have the least left to earn. Then the rest; among sold options there, the
// one that costs the least premium to buy back for what it frees (planReduction). With unhedgedFirst, an expiry's unhedged sold options
// (out-of-the-money ones first) go before any hedged leg. Later groups are touched only when the
// earlier ones have nothing left that frees funds. order "fewest": the cuts that free the most per lot.
// Returns rem (units still held) -> groups of positions in the order they're cut: tests on the position's index, where
// .cheapest means "the least premium first" within the group (planReduction: see fewestFirst). premium: per position, as described above.
function cutOrder(unders, positions, { today, unhedgedFirst, order }) {
  const otm = positions.map((p) => isOtmShort(unders[p.u], p));
  const premium = positions.map((p, i) => {
    const o = otm[i] && optionOf(unders[p.u], p);
    return o ? o.p / underlyingPrice(unders[p.u], o) : 0;
  });
  const expiries = [...new Set(positions.map((p) => p.pe))].sort();
  const cheapest = (test) => Object.assign(test, { cheapest: true });
  const passesFor = (rem) => {
    const naked = unhedgedFirst ? unhedgedUnits(positions, rem) : null, passes = [];
    if (order === "ideal") {
      for (const pe of expiries) {
        const at = (i) => positions[i].pe === pe;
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
    return passes;
  };
  return { passesFor, premium };
}
// Fewer contracts to trade: premiums within 0.002% of the underlying's price (₹0.50 at 25,000) of the cheapest count
// as equal, and among those a contract already being cut is finished before another is started; the next one started
// is the one with the most units left, so it goes furthest, then the least premium.
const NEAR_PREMIUM = 2e-5;
function fewestFirst(list, premium, cut, rem) {
  const least = Math.min(...list.map((i) => premium[i]));
  return list.filter((i) => premium[i] <= least + NEAR_PREMIUM)
    .sort((a, b) => (cut[b] > 0) - (cut[a] > 0) || rem[b] - rem[a] || premium[a] - premium[b])[0];
}
// units cut at a time: a lot, or up to 50 slices when the lot size isn't known
const stepOf = (p) => (p.lot > 1 ? p.lot : Math.max(1, Math.ceil(Math.abs(p.qty) / 50)));

// Cuts of two or three positions together that bring the net delta into [0, limit] on its own side, when no lot-by-lot
// path gets there: e.g. a sold put (+240) and the bought put hedging it (-23), where the first alone would go past
// zero. Best: leaves no more unhedged sold options than now, then the fewest lots, then nearest zero.
// per: delta per unit held; rem: units held; ok(i): may be cut. Returns units to cut per position, or null.
function comboCut(positions, per, rem, step, start, limit, ok) {
  const side = Math.sign(start), eps = 1e-6;
  const idx = positions.map((p, i) => i).filter((i) => ok(i) && rem[i] && Math.abs(per[i]) > 1e-9);
  const lots = (i) => Math.ceil(rem[i] / step[i]), unitsOf = (i, n) => Math.min(rem[i], n * step[i]);
  const nakedOf = (r) => unhedgedUnits(positions, r).reduce((a, b) => a + b, 0), naked0 = nakedOf(rem);
  let best = null;
  const consider = (picks) => {
    const cut = positions.map(() => 0);
    let n = 0;
    for (const [i, k] of picks) { cut[i] = unitsOf(i, k); n += k; }
    const end = side * (start - cut.reduce((t, c, i) => t + c * per[i], 0));
    if (end < -eps || end > limit + eps) return;
    const more = Math.max(0, nakedOf(rem.map((r, i) => r - cut[i])) - naked0);
    if (!best || more < best.more || (more === best.more && (n < best.n || (n === best.n && end < best.end - eps)))) best = { cut, n, end, more };
  };
  // the last position's lots follow from the others': only the few counts at the edges of the range are tried
  const last = (picks, net, i) => {
    const g = side * per[i] * step[i], max = lots(i), a = (net - limit) / g, b = net / g;
    const lo = Math.max(1, Math.ceil(Math.min(a, b) - eps)), hi = Math.min(max, Math.floor(Math.max(a, b) + eps));
    for (const k of new Set([lo, hi, max])) if (k >= 1 && k <= max) consider([...picks, [i, k]]);
  };
  const s0 = side * start, after = (net, i, k) => net - side * per[i] * unitsOf(i, k);
  for (const i of idx) last([], s0, i);
  for (const i of idx) for (const j of idx) {
    if (i === j) continue;
    for (let k = 1; k <= lots(i); k++) last([[i, k]], after(s0, i, k), j);
  }
  // three at once only when two aren't enough, and only while it stays quick
  const size = idx.reduce((t, i) => t + lots(i), 0);
  if (!best && size * size * idx.length < 2e6) {
    for (let a = 0; a < idx.length; a++) for (let b = a + 1; b < idx.length; b++) for (const j of idx) {
      const i = idx[a], h = idx[b];
      if (j === i || j === h) continue;
      for (let k = 1; k <= lots(i); k++) for (let m = 1; m <= lots(h); m++) last([[i, k], [h, m]], after(after(s0, i, k), h, m), j);
    }
  }
  if (!best) consider(idx.map((i) => [i, lots(i)])); // closing everything that may be cut
  return best && best.cut;
}

// Delta plan: cut positions of one underlying, one lot at a time, until its net delta (quantity x delta) is at least
// reduceBy closer to zero. Only positions on the net delta's side help; a cut that would turn the net delta to the
// other side is never made. If that stops short, cuts of several positions together are tried (comboCut; together:
// true in the result: they must all be made). Same order of cuts as planReduction.
// deltaOf(p): the contract's delta per unit (null if it's not in the file).
export function planDelta(unders, positions, u, reduceBy, { deltaOf, today = null, allowed = () => true, sellLongOptions = false, unhedgedFirst = false, order = "fewest" }) {
  const rem = positions.map((p) => Math.abs(p.qty)), step = positions.map(stepOf);
  const per = positions.map((p) => (p.u === u ? Math.sign(p.qty) * (deltaOf(p) ?? 0) : 0)); // delta per unit held
  const start = per.reduce((t, d, i) => t + d * rem[i], 0), side = Math.sign(start);
  const { passesFor, premium } = cutOrder(unders, positions, { today, unhedgedFirst, order });
  const may = positions.map((p, i) => p.u === u && (sellLongOptions || !isLongOption(p)) && allowed(p, i) && per[i] * side > 1e-9);
  let cut = positions.map(() => 0), together = false;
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
  if (side && Math.abs(start) - net * side < reduceBy - 1e-6) {
    const combo = comboCut(positions, per, positions.map((p) => Math.abs(p.qty)), step, start, Math.max(0, Math.abs(start) - reduceBy),
      (i) => positions[i].u === u && (sellLongOptions || !isLongOption(positions[i])) && allowed(positions[i], i));
    if (combo) { cut = combo; together = true; net = start - cut.reduce((t, c, i) => t + c * per[i], 0); }
  }
  return { start, end: net, reduced: Math.abs(start) - Math.abs(net), covered: Math.abs(start) - net * side >= reduceBy - 1e-6, cut, together };
}

// pairSides: a sold call and a sold put of the same underlying and expiry (a strangle, an iron condor's short legs)
// are cut together, lot for lot, so the position stays balanced; once one side is used up the other is cut alone.
// The last pair is cut on one side only when that alone covers what's left (the sides then differ by one more lot).
export function planReduction(unders, positions, target, cfg, { today = null, cash = true, allowed = () => true, priceOf, sellLongOptions = false, unhedgedFirst = false, order = "fewest", pairSides = false } = {}) {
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
  for (let guard = 0; freed < target - 0.5 && guard < 2000; guard++) {
    const cands = [...Array(n).keys()].filter((i) => rem[i] > 0 && (sellLongOptions || !isLongOption(positions[i])) && allowed(positions[i], i));
    // the other side's sold option to cut with i, when pairing: from the same group if it has one, chosen the same way
    const partnerOf = (i, inPass) => {
      const p = positions[i];
      if (!pairSides || p.kind === "F" || p.qty >= 0) return -1;
      const other = cands.filter((k) => {
        const q = positions[k];
        return q.u === p.u && q.pe === p.pe && q.kind !== "F" && q.kind !== p.kind && q.qty < 0;
      });
      const same = other.filter(inPass);
      if (same.length && inPass.cheapest) return fewestFirst(same, premium, cut, rem);
      return (same.length ? same : other).reduce((j, k) => (j < 0 || rem[k] > rem[j] ? k : j), -1);
    };
    // what cutting these legs (position -> units left) does
    const moveOf = (i, legsCut) => {
      const g = groupOf(positions[i].u, legsCut);
      const m = combine(new Map(groups).set(positions[i].u, g));
      const cfs = new Map([...legsCut].map(([k, r2]) => {
        const p = positions[k];
        return [k, cash && p.kind !== "F" ? Math.sign(p.qty) * (rem[k] - r2) * (priceOf(p) || 0) : 0];
      }));
      const cf = [...cfs.values()].reduce((a, b) => a + b, 0);
      return { i, legsCut, cfs, g, m, cf, gain: cur - m + cf };
    };
    // sold options that aren't out of the money: premium paid (at the file's price) per rupee it frees of what's left
    const costOf = (move) => [...move.legsCut].reduce((t, [k, r2]) => t + (rem[k] - r2) * (optionOf(unders[positions[k].u], positions[k])?.p || 0), 0)
      / Math.min(move.gain, target - freed);
    const isShort = (i) => positions[i].kind !== "F" && positions[i].qty < 0;
    let best = null, pass = null;
    // the first group with a cut that frees funds is used
    for (const inPass of passesFor(rem)) {
      let group = cands.filter(inPass);
      // the least premium first: the best contract by fewestFirst whose cut frees funds
      while (inPass.cheapest && group.length && !best) {
        const i = fewestFirst(group, premium, cut, rem);
        const j = partnerOf(i, inPass), legsCut = new Map([[i, Math.max(0, rem[i] - step[i])]]);
        if (j >= 0) legsCut.set(j, Math.max(0, rem[j] - step[j]));
        const move = moveOf(i, legsCut);
        if (move.gain > 0.5) best = move;
        group = group.filter((k) => k !== i);
      }
      if (inPass.cheapest) group = [];
      const shorts = [];
      for (const i of group) {
        const j = partnerOf(i, inPass), legsCut = new Map([[i, Math.max(0, rem[i] - step[i])]]);
        if (j >= 0) legsCut.set(j, Math.max(0, rem[j] - step[j]));
        const move = moveOf(i, legsCut), { gain } = move;
        if (gain <= 0.5) continue;
        if (order === "ideal" && isShort(i)) shorts.push(move);
        // the most freed per cut, but once one cut covers what's left, the smallest such cut (least to undo)
        const left = target - freed, covers = gain >= left - 0.5, bestCovers = best && best.gain >= left - 0.5;
        if (!best || (covers && (!bestCovers || gain < best.gain)) || (!covers && !bestCovers && gain > best.gain))
          best = move;
      }
      // a sold option is next: the least premium for what it frees, not the one that frees the most
      if (best && shorts.length && isShort(best.i)) {
        best = shorts.map((move) => ({ move, cost: costOf(move) }))
          .reduce((a, b) => (b.cost < a.cost - 1e-9 || (Math.abs(b.cost - a.cost) <= 1e-9 && b.move.gain < a.move.gain) ? b : a)).move;
      }
      if (best) { pass = inPass; break; }
    }
    if (!best) break;
    // the last pair: one leg is enough if it covers what's left (the one that frees less, if either does). Only a leg
    // of the same group: a hedged leg isn't cut in place of the unhedged one that goes first
    const left = target - freed;
    if (best.legsCut.size > 1 && best.gain >= left - 0.5) {
      for (const [k, r2] of [...best.legsCut]) {
        if (!pass(k)) continue;
        const one = moveOf(k, new Map([[k, r2]]));
        if (one.gain >= left - 0.5 && one.gain < best.gain) best = one;
      }
    }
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
