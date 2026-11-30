// SPAN margin engine, browser version. Line-by-line port of span/margin.py;
// tests/test_margin.py runs both and checks they agree. See that file for the method.
//
// The browser loads contracts in the compact format written by build.py:
//   futures: [[pe, price, delta, ra16], ...]
//   options: { pe: [[o, k, price, delta, iv, ra16], ...] }
// expandUnderlying() turns that back into the same shape the Python engine uses.

export const DEFAULT_CONFIG = {
  index_underlyings: ["NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "NIFTYNXT50", "SENSEX", "BANKEX", "SENSEX50"],
  exposure_index_pct: 2.0,
  exposure_stock_pct: 3.5,
  exposure_overrides_pct: {},
};

export function expandUnderlying(c) {
  const futures = c.futures.map(([pe, p, d, ra]) => ({ pe, p, d, ra }));
  const options = [];
  for (const [pe, rows] of Object.entries(c.options)) {
    const upe = (c.optionUnder || {})[pe]; // options on futures (MCX): the future each expiry is on
    for (const [o, k, p, d, v, ra] of rows) options.push(upe ? { pe, o, k, p, d, v, ra, upe } : { pe, o, k, p, d, v, ra });
  }
  return { spot: c.spot, priceScan: c.priceScan, som: c.som || 0, spreads: c.spreads, futures, options };
}

export function findContract(under, pos) {
  if (pos.kind === "F") return under.futures.find((f) => f.pe === pos.pe) || null;
  const k = Number(pos.k);
  return under.options.find((o) => o.pe === pos.pe && o.o === pos.kind && Math.abs(o.k - k) < 1e-6) || null;
}

export function underlyingPrice(under, opt) {
  if (opt.upe) {
    const f = under.futures.find((x) => x.pe === opt.upe);
    if (f) return f.p;
  }
  return under.spot;
}

export function exposureRate(sym, cfg) {
  if (sym in (cfg.exposure_overrides_pct || {})) return cfg.exposure_overrides_pct[sym] / 100;
  if (cfg.index_underlyings.includes(sym)) return cfg.exposure_index_pct / 100;
  return cfg.exposure_stock_pct / 100;
}

function rangeSpread(rem, sp) {
  const a = sp.legs.find((l) => l.rs === "A");
  const b = sp.legs.find((l) => l.rs === "B");
  const pes = Object.keys(rem).filter((pe) => a.sPe <= pe && pe <= a.ePe).sort();
  let longs = 0, shorts = 0;
  for (const pe of pes) { if (rem[pe] > 0) longs += rem[pe]; else if (rem[pe] < 0) shorts += -rem[pe]; }
  const n = Math.min(longs / a.i, shorts / b.i);
  if (n <= 1e-9) return null;
  for (const [sign, need0] of [[1, n * a.i], [-1, n * b.i]]) {
    let need = need0;
    for (const pe of pes) {
      if (need <= 1e-12) break;
      const x = rem[pe];
      if (x * sign > 0) {
        const take = Math.min(Math.abs(x), need);
        rem[pe] = x - sign * take;
        need -= take;
      }
    }
  }
  return [n, [`${a.sPe}-${a.ePe}`]];
}

export function spreadCharge(under, deltas) {
  const rem = { ...deltas };
  let total = 0;
  const used = [];
  for (const sp of under.spreads) {
    const legs = sp.legs;
    if (legs.length < 2) continue;
    if (legs.some((l) => "sPe" in l)) {
      if (legs.length !== 2 || !legs.every((l) => "sPe" in l) || new Set(legs.map((l) => l.rs)).size !== 2
          || !legs.some((l) => l.rs === "A") || legs[0].sPe !== legs[1].sPe || legs[0].ePe !== legs[1].ePe) continue;
      const r = rangeSpread(rem, sp);
      if (r) {
        const [n, names] = r;
        total += n * sp.rate;
        used.push({ legs: names, spreads: n, rate: sp.rate, charge: n * sp.rate });
      }
      continue;
    }
    const a = legs.filter((l) => l.rs === "A");
    const b = legs.filter((l) => l.rs === "B");
    if (!a.length || !b.length) continue;
    const da = a.map((l) => rem[l.pe] || 0);
    const db = b.map((l) => rem[l.pe] || 0);
    if ([...da, ...db].some((x) => Math.abs(x) < 1e-9)) continue;
    const signA = da[0] > 0 ? 1 : -1;
    if (da.some((x) => x > 0 !== signA > 0) || db.some((x) => x > 0 === signA > 0)) continue;
    const n = Math.min(...[...a, ...b].map((l) => Math.abs(rem[l.pe]) / l.i));
    if (n <= 1e-9) continue;
    for (const l of [...a, ...b]) {
      const x = rem[l.pe];
      rem[l.pe] = x - (x > 0 ? n * l.i : -n * l.i);
    }
    const charge = n * sp.rate;
    total += charge;
    used.push({ legs: [...a, ...b].map((l) => l.pe), spreads: n, rate: sp.rate, charge });
  }
  return [total, used];
}

export function underlyingMargin(sym, under, positions, cfg) {
  const scen = new Array(16).fill(0);
  const deltas = {};
  let longOptValue = 0, premiumPaid = 0, premiumRecv = 0, exposure = 0, shortOpts = 0;
  const rate = exposureRate(sym, cfg);
  const missing = [];

  for (const pos of positions) {
    const c = findContract(under, pos);
    if (!c) { missing.push(pos); continue; }
    const q = Number(pos.qty);
    for (let i = 0; i < 16; i++) scen[i] += q * c.ra[i];
    const period = c.upe || c.pe; // options on futures count in their future's month
    deltas[period] = (deltas[period] || 0) + q * c.d;
    if (pos.kind === "F") {
      exposure += Math.abs(q) * c.p * rate;
    } else if (q > 0) {
      longOptValue += q * c.p;
      premiumPaid += q * c.p;
    } else {
      premiumRecv += -q * c.p;
      shortOpts += -q;
      exposure += -q * underlyingPrice(under, c) * rate;
    }
  }

  const scan = Math.max(0, ...scen);
  const [spread, spreadsUsed] = spreadCharge(under, deltas);
  const som = shortOpts * (under.som || 0);
  const span = Math.max(0, Math.max(scan + spread, som) - longOptValue);
  let worst = 0;
  for (let i = 1; i < 16; i++) if (scen[i] > scen[worst]) worst = i;
  return {
    underlying: sym, scan, worstScenario: worst + 1, scenarios: scen, spread, spreadsUsed, som,
    longOptionValue: longOptValue, span, exposure, exposureRatePct: rate * 100,
    premiumPaid, premiumReceived: premiumRecv, total: span + exposure + premiumPaid, missing,
  };
}

// unders: { SYM: expandedUnderlying }
export function portfolioMargin(unders, positions, cfg) {
  cfg = { ...DEFAULT_CONFIG, ...(cfg || {}) };
  const byU = {};
  for (const p of positions) (byU[p.u] ||= []).push(p);
  const rows = Object.entries(byU).map(([u, ps]) => underlyingMargin(u, unders[u], ps, cfg));
  const sum = (k) => rows.reduce((s, r) => s + r[k], 0);
  return {
    byUnderlying: rows,
    span: sum("span"), exposure: sum("exposure"), premiumPaid: sum("premiumPaid"),
    premiumReceived: sum("premiumReceived"), total: sum("total"),
  };
}

// The 16 standard SPAN scenarios, for labelling the "worst case" in the UI.
export const SCENARIOS = [
  "Price unchanged, vol up", "Price unchanged, vol down",
  "Price up 1/3 range, vol up", "Price up 1/3 range, vol down",
  "Price down 1/3 range, vol up", "Price down 1/3 range, vol down",
  "Price up 2/3 range, vol up", "Price up 2/3 range, vol down",
  "Price down 2/3 range, vol up", "Price down 2/3 range, vol down",
  "Price up full range, vol up", "Price up full range, vol down",
  "Price down full range, vol up", "Price down full range, vol down",
  "Extreme up move (partial weight)", "Extreme down move (partial weight)",
];
