"""
SPAN margin engine (Python). site/js/margin.js is a line-by-line port of this file,
and tests/test_margin.py checks that both give the same numbers.

Position: {"u": "NIFTY", "kind": "F" | "C" | "P", "pe": "20261229", "k": 26000 (options only),
           "qty": signed units (+ long, - short)}

Per underlying (SPAN "combined commodity"):
  scenario loss[s] = sum(qty * riskArray[s])          (16 scenarios)
  scan risk        = max(0, max(scenario loss))
  calendar spread  = flat charge per spread formed between expiries (from the file's dSpread list).
                     NSE names exact expiries; MCX names an expiry range ("tier"), where long and
                     short deltas inside the range offset each other at the flat rate.
                     NSE (when config.json sets calendar_spread_index_pct / _stock_pct): each spread is
                     charged that % of its far-month leg's value (index 1.75%, stock 2.2%) instead of the
                     file's flat rate, and no spread is formed with a leg expiring that day (SEBI: no calendar
                     spread benefit on expiry day). MCX keeps the file's flat rates.
                     Expiry day (NSE): positions in contracts expiring that day are margined as a portfolio
                     of their own, so they get no offset from other expiries in the scan risk either.
  SPAN             = max(scan + spread, short-option-minimum) + short option value - long option value, floored at 0
Exposure margin (not in the SPAN file; set in config.json):
  futures          = |qty| * futures price * rate
                     NSE calendar spread (long one expiry, short another): one third of the far leg's exposure,
                     none on the near leg; only the unpaired quantity pays in full.
  short options    = |qty| * underlying price * rate (options on futures, as on MCX: that future's price)
Premium            = long options pay it, short options receive it (shown separately)
MCX extras         = when the contract data carries "extra" (from MCX's DailyMargin file), the ELM rate
                     comes from there, and tender, additional, special and delivery margins are added:
                     each a % of contract value, long-side or short-side rates by the position's side.
                     Futures get all of them; short options get ELM, additional and special at their
                     future's short-side rates, on that future's price.

This follows how NSE describes SPAN; broker numbers can differ a little (rounding, extra
margins on expiry day, their own add-ons). Always verify against your broker.
"""
from __future__ import annotations

DEFAULT_CONFIG = {
    "index_underlyings": ["NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "NIFTYNXT50", "SENSEX", "BANKEX", "SENSEX50"],
    "exposure_index_pct": 2.0,
    "exposure_stock_pct": 3.5,
    "exposure_overrides_pct": {},
    "calendar_spread_index_pct": None,  # NSE: 1.75 (config.json); None = the SPAN file's flat rate (MCX)
    "calendar_spread_stock_pct": None,  # NSE: 2.2
    "as_of": None,  # YYYYMMDD of the SPAN file: legs expiring that day form no calendar spread (NSE)
    # NSE: SPAN margin = SPAN risk requirement less the net option value of the whole portfolio, so a long
    # option's value in one underlying offsets risk in another. False = floor each underlying at zero (MCX).
    "portfolio_option_value": False,
}


def calendar_pct(sym: str, cfg: dict) -> float | None:
    """NSE calendar spread charge, as a fraction of the far-month leg's value; None when not configured."""
    k = "calendar_spread_index_pct" if sym in cfg["index_underlyings"] else "calendar_spread_stock_pct"
    v = cfg.get(k)
    return None if v is None else v / 100.0


def leg_price(under: dict, pe: str) -> float:
    """Price of the future expiring on pe (a spread's far leg); the spot when there is none (weekly options)."""
    for f in under["futures"]:
        if f["pe"] == pe:
            return f["p"]
    return under["spot"]


def pair_futures(net: dict[str, float]) -> list[tuple[str, str, float]]:
    """Calendar spreads in futures: long quantity in one expiry paired with short in another, nearest expiries
    first. net: expiry -> net qty. Returns (near pe, far pe, qty) pairs."""
    longs = [[pe, q] for pe, q in sorted(net.items()) if q > 0]
    shorts = [[pe, -q] for pe, q in sorted(net.items()) if q < 0]
    pairs = []
    i = j = 0
    while i < len(longs) and j < len(shorts):
        q = min(longs[i][1], shorts[j][1])
        a, b = sorted((longs[i][0], shorts[j][0]))
        pairs.append((a, b, q))
        longs[i][1] -= q
        shorts[j][1] -= q
        if longs[i][1] <= 1e-9:
            i += 1
        if shorts[j][1] <= 1e-9:
            j += 1
    return pairs


def find_contract(under: dict, pos: dict) -> dict | None:
    if pos["kind"] == "F":
        for f in under["futures"]:
            if f["pe"] == pos["pe"]:
                return f
        return None
    for o in under["options"]:
        if o["pe"] == pos["pe"] and o["o"] == pos["kind"] and abs(o["k"] - float(pos["k"])) < 1e-6:
            return o
    return None


def underlying_price(under: dict, opt: dict) -> float:
    """Price an option's exposure is charged on: its future's price for options on futures, else spot."""
    if opt.get("upe"):
        for f in under["futures"]:
            if f["pe"] == opt["upe"]:
                return f["p"]
    return under["spot"]


def exposure_rate(sym: str, cfg: dict) -> float:
    if sym in cfg.get("exposure_overrides_pct", {}):
        return cfg["exposure_overrides_pct"][sym] / 100.0
    if sym in cfg["index_underlyings"]:
        return cfg["exposure_index_pct"] / 100.0
    return cfg["exposure_stock_pct"] / 100.0


def contract_rate(c: dict, rate: float) -> float:
    """ELM for one contract: NSE's contract-wise rate (F_AEL_OPT_CONTRACTS file, e.g. 1.5x for far
    out-of-the-money options, extra on expiry day) when the contract carries one, else the flat rate."""
    return c["elm"] / 100.0 if c.get("elm") is not None else rate


def _range_spread(rem: dict[str, float], sp: dict) -> tuple[float, list] | None:
    """
    MCX-style spread: both legs name the same expiry range. Long deltas in the range offset short
    deltas in the range; consumed in expiry order. Returns (spreads formed, legs) or None if no spread.
    """
    a = next(l for l in sp["legs"] if l["rs"] == "A")
    b = next(l for l in sp["legs"] if l["rs"] == "B")
    pes = sorted(pe for pe in rem if a["sPe"] <= pe <= a["ePe"])
    longs = sum(rem[pe] for pe in pes if rem[pe] > 0)
    shorts = sum(-rem[pe] for pe in pes if rem[pe] < 0)
    n = min(longs / a["i"], shorts / b["i"])
    if n <= 1e-9:
        return None
    for sign, need in ((1, n * a["i"]), (-1, n * b["i"])):
        for pe in pes:
            if need <= 1e-12:
                break
            x = rem[pe]
            if x * sign > 0:
                take = min(abs(x), need)
                rem[pe] = x - sign * take
                need -= take
    return n, [f"{a['sPe']}-{a['ePe']}"]


def spread_charge(under: dict, deltas: dict[str, float], pct: float | None = None,
                  as_of: str | None = None) -> tuple[float, list]:
    """Form calendar spreads in the order the file lists them. deltas: expiry -> net delta (units).
    pct (NSE): charge pct of the far leg's value per spread instead of the file's flat rate, and form no
    spread with a leg expiring on as_of."""
    rem = dict(deltas)
    total = 0.0
    used = []
    if sum(1 for x in rem.values() if abs(x) >= 1e-9) < 2:
        return total, used  # a spread needs deltas in two expiries (shortcut only: same result)
    for sp in under["spreads"]:
        legs = sp["legs"]
        if len(legs) < 2:
            continue
        if any("sPe" in l for l in legs):
            # MCX: only two legs on one shared range are used (all of MCX's spreads have that shape)
            if (len(legs) != 2 or not all("sPe" in l for l in legs) or {l["rs"] for l in legs} != {"A", "B"}
                    or len({(l["sPe"], l["ePe"]) for l in legs}) != 1):
                continue
            r = _range_spread(rem, sp)
            if r:
                n, names = r
                total += n * sp["rate"]
                used.append({"legs": names, "spreads": n, "rate": sp["rate"], "charge": n * sp["rate"]})
            continue
        # side A legs must share a sign, side B legs the opposite sign
        a = [l for l in legs if l["rs"] == "A"]
        b = [l for l in legs if l["rs"] == "B"]
        if not a or not b:
            continue
        if pct is not None and as_of and any(l["pe"] == as_of for l in legs):
            continue
        da = [rem.get(l["pe"], 0.0) for l in a]
        db = [rem.get(l["pe"], 0.0) for l in b]
        if any(abs(x) < 1e-9 for x in da + db):
            continue
        sign_a = 1 if da[0] > 0 else -1
        if any((x > 0) != (sign_a > 0) for x in da) or any((x > 0) == (sign_a > 0) for x in db):
            continue
        n = min(abs(rem[l["pe"]]) / l["i"] for l in a + b)
        if n <= 1e-9:
            continue
        for l in a + b:
            x = rem[l["pe"]]
            rem[l["pe"]] = x - (n * l["i"] if x > 0 else -n * l["i"])
        rate = sp["rate"] if pct is None else pct * leg_price(under, max(l["pe"] for l in legs))
        charge = n * rate
        total += charge
        used.append({"legs": [l["pe"] for l in a + b], "spreads": n, "rate": rate, "charge": charge})
    return total, used


def _extra_rates(under: dict, pe: str) -> dict | None:
    return (under.get("extra") or {}).get(pe)


def underlying_margin(sym: str, under: dict, positions: list[dict], cfg: dict) -> dict:
    scen = [0.0] * 16
    deltas: dict[str, float] = {}
    long_opt_value = 0.0
    premium_paid = 0.0
    premium_recv = 0.0
    exposure = 0.0
    short_opts = 0.0
    rate = exposure_rate(sym, cfg)
    missing = []
    other = {"additional": 0.0, "special": 0.0, "tender": 0.0, "delivery": 0.0}
    notional = 0.0  # value ELM/exposure is charged on, for the effective rate shown
    pct = calendar_pct(sym, cfg)
    as_of = cfg.get("as_of")
    fut_net: dict[str, float] = {}  # NSE futures, net qty per expiry: exposure charged after pairing spreads

    for pos in positions:
        c = find_contract(under, pos)
        if c is None:
            missing.append(pos)
            continue
        q = float(pos["qty"])
        for i in range(16):
            scen[i] += q * c["ra"][i]
        period = c.get("upe") or c["pe"]  # options on futures count in their future's month
        deltas[period] = deltas.get(period, 0.0) + q * c["d"]
        if pos["kind"] == "F":
            value = abs(q) * c["p"]
            x = _extra_rates(under, c["pe"])
            notional += value
            if x:
                lng = q > 0
                exposure += value * (x["elmL"] if lng else x["elmS"]) / 100
                other["additional"] += value * (x["addL"] if lng else x["addS"]) / 100
                other["special"] += value * (x["splL"] if lng else x["splS"]) / 100
                other["tender"] += value * x["tender"] / 100
                other["delivery"] += value * x["delivery"] / 100
            elif pct is not None:
                fut_net[c["pe"]] = fut_net.get(c["pe"], 0.0) + q
            else:
                exposure += value * contract_rate(c, rate)
        else:
            if q > 0:
                long_opt_value += q * c["p"]
                premium_paid += q * c["p"]
            else:
                premium_recv += -q * c["p"]
                short_opts += -q
                value = -q * underlying_price(under, c)
                x = _extra_rates(under, c.get("upe") or c["pe"])
                notional += value
                if x:
                    exposure += value * x["elmS"] / 100
                    other["additional"] += value * x["addS"] / 100
                    other["special"] += value * x["splS"] / 100
                else:
                    exposure += value * contract_rate(c, rate)

    # NSE calendar spreads in futures: a third of the far leg's exposure, none on the near leg
    cal_futures = []
    fut_by_pe = {f["pe"]: f for f in under["futures"]}
    paired = {pe: 0.0 for pe in fut_net}
    for near, far, q in pair_futures({pe: n for pe, n in fut_net.items() if pe != as_of}):
        f = fut_by_pe[far]
        exposure += q * f["p"] * contract_rate(f, rate) / 3
        paired[near] += q
        paired[far] += q
        cal_futures.append({"near": near, "far": far, "qty": q})
    for pe, n in fut_net.items():
        f = fut_by_pe[pe]
        exposure += (abs(n) - paired[pe]) * f["p"] * contract_rate(f, rate)

    scan = max(0.0, max(scen))
    spread, spreads_used = spread_charge(under, deltas, pct, as_of)
    som = short_opts * under.get("som", 0.0)
    span_raw = max(scan + spread, som) + premium_recv - long_opt_value  # below zero: spare long option value
    span = max(0.0, span_raw)
    worst = max(range(16), key=lambda i: scen[i])
    return {
        "underlying": sym,
        "scan": scan,
        "worstScenario": worst + 1,
        "scenarios": scen,
        "spread": spread,
        "spreadsUsed": spreads_used,
        "calendarFutures": cal_futures,
        "som": som,
        "longOptionValue": long_opt_value,
        "span": span,
        "spanRaw": span_raw,
        "exposure": exposure,
        "exposureRatePct": exposure / notional * 100 if notional else rate * 100,
        **other,
        "otherMargins": sum(other.values()),
        "premiumPaid": premium_paid,
        "premiumReceived": premium_recv,
        "total": span + exposure + sum(other.values()) + premium_paid,
        "missing": missing,
    }


def portfolio_margin(snapshot: dict, positions: list[dict], cfg: dict | None = None) -> dict:
    cfg = {**DEFAULT_CONFIG, **(cfg or {})}
    if not cfg.get("as_of") and snapshot.get("date"):
        cfg["as_of"] = snapshot["date"].replace("-", "")
    # NSE expiry day (SEBI): no benefit between contracts expiring that day and other expiries, so they
    # form a portfolio of their own (they still offset each other within the expiring contracts)
    as_of = cfg.get("as_of")
    by_u: dict[tuple, list] = {}
    for p in positions:
        today = bool(as_of) and calendar_pct(p["u"], cfg) is not None and p["pe"] == as_of
        by_u.setdefault((p["u"], today), []).append(p)
    rows = []
    for (u, today), ps in by_u.items():
        r = underlying_margin(u, snapshot["underlyings"][u], ps, cfg)
        if today:
            r["expiringToday"] = True
        rows.append(r)
    tot = {k: sum(r[k] for r in rows) for k in ("span", "exposure", "additional", "special", "tender", "delivery",
                                               "otherMargins", "premiumPaid", "premiumReceived", "total")}
    tot["optionValueOffset"] = 0.0
    if cfg.get("portfolio_option_value") and rows:
        span = max(0.0, sum(r["spanRaw"] for r in rows))
        tot["optionValueOffset"] = tot["span"] - span
        tot["total"] -= tot["optionValueOffset"]
        tot["span"] = span
    return {"byUnderlying": rows, **tot}
