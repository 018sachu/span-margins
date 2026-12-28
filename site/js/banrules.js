// F&O ban rules for one stock, kept apart from the page so tests can check them.
//
// rows: one per contract, { bq, lq, d }: quantity at BOD (the base position, units, minus = sold), quantity now,
// and the delta used for the check (the 2 PM file's; a future's is 1). spot: the underlying's price.
//
// - FutEq (NSE's penalty): base = Σ bq × d, now = Σ lq × d. If positions changed and |FutEq| grew, or its sign
//   changed, the violated quantity × spot is the violation value: 1% of it, at least ₹5,000 and at most
//   ₹1,00,000, plus 18% GST. With no change in positions there's no violation, whatever the deltas did.
// - Added contracts: a contract whose quantity grew, or changed side, since BOD is an addition. Additions are
//   allowed if, taken together, they reduce the delta (e.g. short calls against a long position). If together
//   they add delta the same way as the BOD FutEq (or any, if it was flat), it's a breach; `fresh` lists the
//   additions that add delta.
export function banCheck(rows, spot) {
  const sum = (q) => rows.reduce((t, r) => {
    const x = q(r);
    if (!x) return t;
    return t == null || r.d == null ? null : t + x * r.d;
  }, 0);
  const base = sum((r) => r.bq), now = sum((r) => r.lq);
  if (base == null || now == null) return { missing: true, adds: [], fresh: [], qty: 0, total: 0, breach: false };
  const B0 = Math.round(base) || 0, N0 = Math.round(now) || 0;
  // the sign is checked before rounding: even a fraction of a unit on the other side is a change of sign
  const flip = Math.abs(base) > 1e-3 && Math.abs(now) > 1e-3 && base * now < 0;
  const traded = rows.some((r) => r.bq !== r.lq);
  const dir = Math.sign(B0);
  const adds = [];
  rows.forEach((r, i) => {
    if (!r.lq || !(Math.abs(r.lq) > Math.abs(r.bq) || r.lq * r.bq < 0)) return;
    const added = r.lq * r.bq < 0 ? r.lq : r.lq - r.bq; // changed side: all of the new side is added
    adds.push({ i, ad: r.d == null ? null : added * r.d });
  });
  const addSum = adds.some((a) => a.ad == null) ? null : Math.round(adds.reduce((t, a) => t + a.ad, 0));
  const together = addSum != null && (dir ? Math.sign(addSum) === dir : addSum !== 0);
  const fresh = together ? adds.filter((a) => (dir ? Math.sign(a.ad) === dir : Math.round(a.ad) !== 0)) : [];
  const qty = !traded ? 0 : flip ? Math.abs(N0) || 1 : Math.max(0, Math.abs(N0) - Math.abs(B0));
  const price = spot || 0, value = qty * price;
  const pen = qty ? Math.min(Math.max(value * 0.01, 5000), 100000) : 0, gst = pen * 0.18;
  return { base: B0, now: N0, flip, traded, adds, addSum, fresh, qty, price, value, pen, gst, total: pen + gst,
    breach: !!(qty || fresh.length) };
}
