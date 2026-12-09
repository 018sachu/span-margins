// SPAN margin engine, browser version. Line-by-line port of span/margin.py;
// tests/test_margin.py runs both and checks they agree. See that file for the method.
//
// The browser loads contracts in the compact format written by build.py:
//   futures: [[pe, price, delta, ra16, elm?], ...]
//   options: { pe: [[o, k, price, delta, iv, ra16, elm?], ...] }   elm = contract-wise ELM %
// expandUnderlying() turns that back into the same shape the Python engine uses.

export const DEFAULT_CONFIG = {
  index_underlyings: ["NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "NIFTYNXT50", "SENSEX", "BANKEX", "SENSEX50"],
  exposure_index_pct: 2.0,
  exposure_stock_pct: 3.5,
  exposure_overrides_pct: {},
  calendar_spread_index_pct: null, // NSE: 1.75 (config.json); null = the SPAN file's flat rate (MCX)
  calendar_spread_stock_pct: null, // NSE: 2.2
  calendar_spread_file_rates: false, // NSE: true = spreads at the SPAN file's rate; the % only switches on NSE's rules
  as_of: null, // YYYYMMDD of the SPAN file: legs expiring that day form no calendar spread (NSE)
  // NSE: SPAN margin = SPAN risk requirement less the net option value of the whole portfolio, so a long
  // option's value in one underlying offsets risk in another. false = floor each underlying at zero (MCX).
  portfolio_option_value: false,
};

// NSE calendar spread charge, as a fraction of the far-month leg's value; null when not configured
export function calendarPct(sym, cfg) {
  const v = cfg[cfg.index_underlyings.includes(sym) ? "calendar_spread_index_pct" : "calendar_spread_stock_pct"];
  return v == null ? null : v / 100;
}

// price of the future expiring on pe (a spread's far leg); the spot when there is none (weekly options)
export function legPrice(under, pe) {
  const f = under.futures.find((x) => x.pe === pe);
  return f ? f.p : under.spot;
}

// futures calendar spreads: long qty in one expiry paired with short in another, nearest expiries first
export function pairFutures(net) {
  // closest expiries first, as NSE Clearing pairs them (long Dec + long Jan + short Feb: Feb pairs with Jan)
  const pes = Object.keys(net).sort();
  const left = Object.fromEntries(pes.map((pe) => [pe, net[pe]]));
  const pairs = [];
  for (;;) {
    let best = null;
    pes.forEach((a, i) => {
      if (Math.abs(left[a]) <= 1e-9) return;
      for (let j = i + 1; j < pes.length; j++) {
        const b = pes[j];
        if (Math.abs(left[b]) > 1e-9 && (left[a] > 0) !== (left[b] > 0)) {
          if (!best || j - i < best[0]) best = [j - i, a, b];
          break; // the first opposite leg after a is the closest one after it
        }
      }
    });
    if (!best) return pairs;
    const [, a, b] = best;
    const q = Math.min(Math.abs(left[a]), Math.abs(left[b]));
    pairs.push([a, b, q]);
    left[a] -= left[a] > 0 ? q : -q;
    left[b] -= left[b] > 0 ? q : -q;
  }
}

// order of the per-future margin rates in contracts/*.json "extra" (build.py EXTRA_KEYS)
// initial = MCX Initial Margin % (floor on outright futures); vp = price the % margins are charged on (bhavcopy close)
const EXTRA_KEYS = ["elmL", "elmS", "addL", "addS", "splL", "splS", "tender", "delivery", "initial", "vp"];

export function expandUnderlying(c) {
  // an optional last element is the contract's ELM % (NSE contract-wise ELM file)
  // d = the contract's own delta (shown, and used for delta checks); cd = SPAN's composite delta, used only for
  // the margin's spread charges (older data has no cd: d is the composite one there)
  const fcd = c.fcd || [];
  const futures = c.futures.map(([pe, p, d, ra, elm], i) => {
    const f = { pe, p, d, ra, cd: fcd[i] ?? d };
    if (elm != null) f.elm = elm;
    return f;
  });
  const options = [];
  for (const [pe, rows] of Object.entries(c.options)) {
    const upe = (c.optionUnder || {})[pe]; // options on futures (MCX): the future each expiry is on
    const cds = (c.cd || {})[pe] || [];
    rows.forEach(([o, k, p, d, v, ra, elm], i) => {
      const opt = upe ? { pe, o, k, p, d, v, ra, upe } : { pe, o, k, p, d, v, ra };
      opt.cd = cds[i] ?? d;
      if (elm != null) opt.elm = elm;
      options.push(opt);
    });
  }
  let extra = null; // MCX: per-future margin % from the DailyMargin file
  if (c.extra) {
    extra = {};
    for (const [pe, vals] of Object.entries(c.extra)) extra[pe] = Object.fromEntries(EXTRA_KEYS.map((k, i) => [k, vals[i]]));
  }
  return { spot: c.spot, priceScan: c.priceScan, som: c.som || 0, spreads: c.spreads, futures, options, ...(extra ? { extra } : {}) };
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

// ELM for one contract: NSE's contract-wise rate when the contract carries one (span/margin.py contract_rate)
export const contractRate = (c, rate) => (c.elm != null ? c.elm / 100 : rate);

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

export function spreadCharge(under, deltas, pct = null, asOf = null, fileRates = false) {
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
    if (pct != null && asOf && legs.some((l) => l.pe === asOf)) continue;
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
    const rate = pct == null || fileRates ? sp.rate : pct * legPrice(under, legs.map((l) => l.pe).sort().at(-1));
    const charge = n * rate;
    total += charge;
    used.push({ legs: [...a, ...b].map((l) => l.pe), spreads: n, rate, charge });
  }
  return [total, used];
}

export function underlyingMargin(sym, under, positions, cfg) {
  const scen = new Array(16).fill(0);
  const deltas = {};
  let longOptValue = 0, premiumPaid = 0, premiumRecv = 0, exposure = 0, shortOpts = 0;
  const rate = exposureRate(sym, cfg);
  const missing = [];
  const other = { additional: 0, special: 0, tender: 0, delivery: 0 };
  let notional = 0;
  const extraRates = (pe) => (under.extra && under.extra[pe]) || null;
  const pct = calendarPct(sym, cfg);
  const asOf = cfg.as_of;
  const futNet = {}; // NSE futures, net qty per expiry: exposure charged after pairing spreads
  let hasFut = false, hasOpt = false;
  const imNet = {}; // MCX futures with an Initial Margin %, net qty per expiry (floor below)

  for (const pos of positions) {
    const c = findContract(under, pos);
    if (!c) { missing.push(pos); continue; }
    const q = Number(pos.qty);
    for (let i = 0; i < 16; i++) scen[i] += q * c.ra[i];
    const period = c.upe || c.pe; // options on futures count in their future's month
    deltas[period] = (deltas[period] || 0) + q * (c.cd ?? c.d); // spread charges use SPAN's composite delta
    if (pos.kind === "F") {
      hasFut = true;
      const x = extraRates(c.pe);
      const value = Math.abs(q) * (x ? x.vp || c.p : c.p); // MCX: at the bhavcopy close
      notional += value;
      if (x) {
        const lng = q > 0;
        if (x.initial) imNet[c.pe] = (imNet[c.pe] || 0) + q;
        exposure += (value * (lng ? x.elmL : x.elmS)) / 100;
        other.additional += (value * (lng ? x.addL : x.addS)) / 100;
        other.special += (value * (lng ? x.splL : x.splS)) / 100;
        other.tender += (value * x.tender) / 100;
        other.delivery += (value * x.delivery) / 100;
      } else if (pct != null) {
        futNet[c.pe] = (futNet[c.pe] || 0) + q;
      } else {
        exposure += value * contractRate(c, rate);
      }
    } else if (q > 0) {
      hasOpt = true;
      longOptValue += q * c.p;
      premiumPaid += q * c.p;
    } else {
      hasOpt = true;
      premiumRecv += -q * c.p;
      shortOpts += -q;
      const x = extraRates(c.upe || c.pe);
      const value = -q * (x ? x.vp || underlyingPrice(under, c) : underlyingPrice(under, c));
      notional += value;
      if (x) {
        exposure += (value * x.elmS) / 100;
        other.additional += (value * x.addS) / 100;
        other.special += (value * x.splS) / 100;
      } else {
        exposure += value * contractRate(c, rate);
      }
    }
  }

  // NSE calendar spreads in futures: a third of the far leg's exposure, none on the near leg
  const calendarFutures = [];
  const futByPe = Object.fromEntries(under.futures.map((f) => [f.pe, f]));
  const paired = Object.fromEntries(Object.keys(futNet).map((pe) => [pe, 0]));
  for (const [near, far, q] of pairFutures(Object.fromEntries(Object.entries(futNet).filter(([pe]) => pe !== asOf)))) {
    const f = futByPe[far];
    exposure += (q * f.p * contractRate(f, rate)) / 3;
    paired[near] += q;
    paired[far] += q;
    calendarFutures.push({ near, far, qty: q });
  }
  for (const [pe, n] of Object.entries(futNet)) {
    const f = futByPe[pe];
    exposure += (Math.abs(n) - paired[pe]) * f.p * contractRate(f, rate);
  }

  const scan = Math.max(0, ...scen);
  const [spread, spreadsUsed] = spreadCharge(under, deltas, pct, asOf, !!cfg.calendar_spread_file_rates);
  const som = shortOpts * (under.som || 0);
  let risk = scan + spread;
  // MCX: outright futures pay at least the DailyMargin file's Initial Margin % of their value. Futures
  // paired long against short across expiries keep SPAN's spread treatment; with options, SPAN alone.
  let imFloor = 0;
  if (Object.keys(imNet).length && !hasOpt) {
    const pairedIm = Object.fromEntries(Object.keys(imNet).map((pe) => [pe, 0]));
    for (const [near, far, q] of pairFutures(imNet)) { pairedIm[near] += q; pairedIm[far] += q; }
    for (const [pe, n] of Object.entries(imNet)) {
      const x = extraRates(pe);
      imFloor += ((Math.abs(n) - pairedIm[pe]) * (x.vp || futByPe[pe].p) * x.initial) / 100;
    }
  }
  const spanRisk = risk;
  risk = Math.max(risk, imFloor);
  if (!hasFut && shortOpts === 0) risk = Math.min(risk, longOptValue); // only bought options: can't lose more than they're worth
  const spanRaw = Math.max(risk, som) + premiumRecv - longOptValue; // below zero: spare long option value
  const span = Math.max(0, spanRaw);
  let worst = 0;
  for (let i = 1; i < 16; i++) if (scen[i] > scen[worst]) worst = i;
  const otherMargins = other.additional + other.special + other.tender + other.delivery;
  return {
    underlying: sym, scan, worstScenario: worst + 1, scenarios: scen, spread, spreadsUsed, calendarFutures, som,
    initialMarginFloor: imFloor, floorApplied: imFloor > spanRisk,
    longOptionValue: longOptValue, span, spanRaw, exposure, exposureRatePct: notional ? (exposure / notional) * 100 : rate * 100,
    ...other, otherMargins,
    premiumPaid, premiumReceived: premiumRecv, total: span + exposure + otherMargins + premiumPaid, missing,
  };
}

// unders: { SYM: expandedUnderlying }
export function portfolioMargin(unders, positions, cfg) {
  cfg = { ...DEFAULT_CONFIG, ...(cfg || {}) };
  // NSE expiry day (SEBI): no benefit between contracts expiring that day and other expiries, so they
  // form a portfolio of their own (they still offset each other within the expiring contracts)
  const byU = new Map();
  for (const p of positions) {
    const today = !!cfg.as_of && calendarPct(p.u, cfg) != null && p.pe === cfg.as_of;
    const key = `${p.u}|${today}`;
    if (!byU.has(key)) byU.set(key, { u: p.u, today, ps: [] });
    byU.get(key).ps.push(p);
  }
  const rows = [...byU.values()].map(({ u, today, ps }) => {
    const r = underlyingMargin(u, unders[u], ps, cfg);
    if (today) r.expiringToday = true;
    return r;
  });
  const sum = (k) => rows.reduce((s, r) => s + r[k], 0);
  let span = sum("span"), total = sum("total"), optionValueOffset = 0;
  if (cfg.portfolio_option_value && rows.length) {
    const net = Math.max(0, sum("spanRaw"));
    optionValueOffset = span - net;
    total -= optionValueOffset;
    span = net;
  }
  return {
    byUnderlying: rows,
    span, exposure: sum("exposure"), premiumPaid: sum("premiumPaid"),
    additional: sum("additional"), special: sum("special"), tender: sum("tender"), delivery: sum("delivery"),
    otherMargins: sum("otherMargins"),
    premiumReceived: sum("premiumReceived"), total, optionValueOffset,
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

// MCX: in a contract's last days its tender and delivery margins start (GOLD: 1% -> 33%, 42%, 50%), while the next
// contract's margins stay as they were. skipDelivery(row) gives the row with the first contract not in that period.
// The sign of it: within 15 days of expiry, margins on top of SPAN and ELM at least 1 point above the next contract's.
export function skipDelivery(r) {
  const fb = r.futuresByExpiry || {}, exps = Object.keys(fb).filter((e) => e >= r.futExpiry).sort();
  const day = (e) => Date.UTC(+e.slice(0, 4), +e.slice(4, 6) - 1, +e.slice(6, 8)), now = day(r.date.replace(/-/g, ""));
  let i = 0;
  while (i + 1 < exps.length && fb[exps[i]].othPct != null && fb[exps[i + 1]].othPct != null
    && day(exps[i]) - now <= 15 * 864e5 && fb[exps[i]].othPct - fb[exps[i + 1]].othPct >= 1) i++;
  return i ? { ...r, ...fb[exps[i]], futExpiry: exps[i], skipped: r.futExpiry } : r;
}
