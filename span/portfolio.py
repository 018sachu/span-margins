"""
Margin for a positions file against one SPAN file: the engine behind margin_gui.py (no GUI code here).

    m = load_market(span_file, exposure_file=None, contract_elm_file=None, lot_file=None)
    book = read_positions(positions_file, m)          # rows read from the file, each matched to a contract
    res = compute(m, book)                            # per client (if the file has a client column) and overall

Positions files: a broker export (Instrument + Qty), the site's template (Symbol, Type, Expiry, Strike, Qty),
or an exchange/clearing position file (Instrument Type, Symbol, Expiry Date, Strike Price, Option Type with
long/short or net quantity columns, optionally a client code). CSV, TXT or XLSX. Quantities are in units
unless the quantity column says lots.
"""
from __future__ import annotations

import csv
import io
import re
from datetime import date
from pathlib import Path

from span.config import load_config
from span.margin import portfolio_margin
from span.parser import parse_span, snapshot_from_name

MONTHS = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]
MON_RE = "(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)[A-Z]*"
YEAR_RE = r"(?:[\s\-/,']*(20\d{2})|[\-/']?(\d{2}))?(?![\d.])"
WEEK_MONTH = {"O": 10, "N": 11, "D": 12}


# ---------------------------------------------------------------- market data (SPAN + exposure + lots)
def companion_files(span_file: str | Path) -> dict:
    """Exposure, contract ELM and lot files in the SPAN file's folder, for its date (or the newest before)."""
    p = Path(span_file)
    ymd, _ = snapshot_from_name(p.name)
    out = {"exposure": None, "contract_elm": None, "lots": None}
    if not p.parent.exists():
        return out

    def dated(rx):
        best = None
        for f in p.parent.iterdir():
            m = re.match(rx, f.name, re.IGNORECASE)
            if not m:
                continue
            d = m.group(3) + m.group(2) + m.group(1)  # DDMMYYYY -> YYYYMMDD
            if (not ymd or d <= ymd) and (best is None or d > best[0]):
                best = (d, f)
        return best[1] if best else None

    out["exposure"] = dated(r"^ael_(\d{2})(\d{2})(\d{4})\.csv$")
    out["contract_elm"] = dated(r"^F_AEL_OPT_CONTRACTS_(\d{2})(\d{2})(\d{4})\.csv(\.gz)?$")
    out["lots"] = dated(r"^NSE_FO_contract_(\d{2})(\d{2})(\d{4})\.csv(\.gz)?$")
    if out["lots"] is None and (p.parent / "fo_mktlots.csv").exists():
        out["lots"] = p.parent / "fo_mktlots.csv"
    return out


def load_market(span_file, exposure_file=None, contract_elm_file=None, lot_file=None, cfg: dict | None = None) -> dict:
    import build  # project helpers for NSE's exposure, contract ELM and lot files

    span_file = Path(span_file)
    snap = parse_span(span_file)
    exch = build.exchange_of(span_file.name)
    base = {**load_config(), **(cfg or {})}
    notes = []
    if exch == "mcx":
        mcfg = build.mcx_config(base)
    else:
        mcfg = {k: v for k, v in base.items() if not k.startswith("mcx")}
        if exposure_file:
            rates = build._exposure_from_file(Path(exposure_file))
            mcfg["exposure_overrides_pct"] = {**rates, **base.get("exposure_overrides_pct", {})}
            notes.append(f"Exposure rates for {len(rates)} stocks from {Path(exposure_file).name}")
        else:
            notes.append(f"No exposure file: flat {base.get('exposure_stock_pct', 3.5)}% for stocks, "
                         f"{base.get('exposure_index_pct', 2.0)}% for indices")
        if contract_elm_file:
            elm = build.contract_elm_from_file(Path(contract_elm_file))
            n = 0
            for sym, u in snap["underlyings"].items():
                for f in u["futures"]:
                    if (e := elm.get((sym, f["pe"], "F", None))) is not None:
                        f["elm"] = e
                        n += 1
                for o in u["options"]:
                    if (e := elm.get((sym, o["pe"], o["o"], round(float(o["k"]), 2)))) is not None:
                        o["elm"] = e
                        n += 1
            notes.append(f"Contract-wise ELM for {n:,} contracts from {Path(contract_elm_file).name}")
    lots: dict = {}
    if lot_file:
        lp = Path(lot_file)
        if lp.name.lower().startswith("fo_mktlots"):
            build._lots_from_mktlots(lp, lots)
        else:
            build._lots_from_contract_file(lp, lots)
        notes.append(f"Lot sizes for {len(lots)} symbols from {lp.name}")
    return {"snapshot": snap, "cfg": mcfg, "exchange": exch, "lots": lots, "file": span_file.name,
            "notes": notes, "lot_for": build.lot_for}


# ---------------------------------------------------------------- reading contracts from text
def _norm(s) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[−–—]", "-", str(s if s is not None else "").upper())).strip()


def _year4(y):
    return None if y is None else (2000 + y if y < 100 else y)


def _year_of(y4, y2):
    return int(y4) if y4 else (2000 + int(y2) if y2 else None)


def _prefix(token: str, syms) -> str | None:
    best = None
    for s in syms:
        if token.startswith(s) and (best is None or len(s) > len(best)):
            best = s
    return best


def parse_trading_symbol(token: str, syms) -> dict | None:
    """NIFTY26DEC26000CE, NIFTY26DECFUT, NIFTY2612326000CE (weekly: year, month 1-9/O/N/D, day)."""
    u = _prefix(token, syms)
    if not u:
        return None
    rest = token[len(u):]
    if m := re.fullmatch(rf"(\d{{2}}){MON_RE}FUT", rest):
        return {"u": u, "kind": "F", "year": _year4(int(m[1])), "month": MONTHS.index(m[2]) + 1, "day": None, "k": None}
    if m := re.fullmatch(r"(\d{2})(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)(\d+(?:\.\d+)?)(CE|PE)", rest):
        return {"u": u, "kind": m[4][0], "year": _year4(int(m[1])), "month": MONTHS.index(m[2]) + 1, "day": None,
                "k": float(m[3])}
    if m := re.fullmatch(r"(\d{2})([1-9OND])(\d{2})(\d+(?:\.\d+)?)(CE|PE)", rest):
        return {"u": u, "kind": m[5][0], "year": _year4(int(m[1])), "month": WEEK_MONTH.get(m[2]) or int(m[2]),
                "day": int(m[3]), "k": float(m[4])}
    return None


def parse_words(text: str, syms) -> dict | None:
    """'NIFTY 30 DEC 26000 CE', 'FUTIDX NIFTY 29-DEC-2026 FUT', 'OPTSTK TCS 2026-12-29 3500 PE', ..."""
    t = " " + _norm(text) + " "
    t = re.sub(r"\b(FUTIDX|FUTSTK|FUTCOM|FUTCUR|FUTIVX)\b", " FUT ", t)
    t = re.sub(r"\b(NFO|NSE|BFO|BSE|MCX|NRML|MIS|CNC|CARRYFORWARD|INTRADAY|OPTIDX|OPTSTK|OPTFUT|OPTCUR|XX)\b", " ", t)
    u, at = None, -1
    for s in syms:
        m = re.search(rf"(^|[^A-Z0-9&-]){re.escape(s)}(?=[^A-Z0-9&]|$)", t)
        if m and (u is None or len(s) > len(u)):
            u, at = s, m.start() + len(m[1])
    if not u:
        return None
    rest = t[:at] + " " + t[at + len(u):]
    tm = re.search(r"(^|[^A-Z])(CE|PE|CALL|PUT|FUTURES?|FUT)(?=[^A-Z]|$)", rest)
    if not tm:
        return None
    kind = "C" if tm[2] in ("CE", "CALL") else "P" if tm[2] in ("PE", "PUT") else "F"
    k = None
    sk = kind != "F" and re.search(r"(?<![\d.,])(\d{1,6}(?:\.\d{1,2})?)\s*(?:CE|PE|CALL|PUT)(?=[^A-Z]|$)", rest)
    if sk:
        k = float(sk[1])
        rest = rest.replace(sk[0], " ", 1)
    else:
        rest = rest.replace(tm[0], tm[1] + " ", 1)
    year = month = day = None
    if m := re.search(r"(?<!\d)(20\d{2})(\d{2})(\d{2})(?!\d)", rest):         # 20261229
        year, month, day = int(m[1]), int(m[2]), int(m[3])
    elif m := re.search(r"(\d{4})-(\d{2})-(\d{2})", rest):                    # 2026-12-29
        year, month, day = int(m[1]), int(m[2]), int(m[3])
    elif m := re.search(r"(?<!\d)(\d{1,2})[/-](\d{1,2})[/-](\d{4})(?!\d)", rest):  # 29-12-2026, 29/12/2026
        day, month, year = int(m[1]), int(m[2]), int(m[3])
    elif m := re.search(rf"(?<![\d.,])(\d{{1,2}})[^A-Z0-9]{{0,3}}(?:ST|ND|RD|TH)?[^A-Z0-9]{{0,4}}"
                        rf"(?:W(?![A-Z])[^A-Z0-9]{{0,3}})?{MON_RE}{YEAR_RE}", rest):   # 29-DEC-2026, 30 DEC, 29DEC26
        day, month, year = int(m[1]), MONTHS.index(m[2]) + 1, _year_of(m[3], m[4])
    elif m := re.search(rf"(?<![A-Z]){MON_RE}{YEAR_RE}", rest):                # DEC, DEC 2026, DEC26
        month, year = MONTHS.index(m[1]) + 1, _year_of(m[2], m[3])
    if not month or not 1 <= month <= 12:
        return None
    if day is not None and not 1 <= day <= 31:
        day = None
    rest = rest.replace(m[0], " ", 1)
    if kind != "F" and k is None:
        sm = re.search(r"(?<![\d.,])(\d{1,6}(?:\.\d{1,2})?)(?![\d,])", rest)
        if not sm:
            return None
        k = float(sm[1])
    return {"u": u, "kind": kind, "year": year, "month": month, "day": day, "k": k}


def parse_contract(text: str, syms) -> dict | None:
    for token in re.split(r"[\s,;|]+", _norm(text)):
        if len(token) >= 8 and (c := parse_trading_symbol(token, syms)):
            return c
    return parse_words(text, syms)


def resolve_expiry(c: dict, expiries: list[str], today: str | None) -> str | None:
    """Exact expiry (YYYYMMDD) for a contract: its day if given, else the month's last expiry (the monthly)."""
    lst = [pe for pe in expiries if int(pe[4:6]) == c["month"] and (c["year"] is None or int(pe[:4]) == c["year"])]
    if c["year"] is None and today:
        later = [pe for pe in lst if pe >= today]
        lst = later or lst
        if lst:
            lst = [pe for pe in lst if pe[:4] == lst[0][:4]]
    if c["day"] is not None:
        exact = next((pe for pe in lst if int(pe[6:]) == c["day"]), None)
        if exact:
            return exact
        if c["year"] is None and c["day"] >= 20:  # "NIFTY 26 DEC ...": a two-digit year before the month
            return resolve_expiry({**c, "year": 2000 + c["day"], "day": None}, expiries, today)
        return None
    return lst[-1] if lst else None


# ---------------------------------------------------------------- reading a positions file
COLS = {
    "inst": r"^(instrument|symbol|trading ?symbol|tradingsymbol|scrip|script|contract|contract ?name|security|"
            r"instrument ?name|name|underlying|symbol ?name)$",
    "qty": r"^(net ?qty\.?|net ?quantity|qty\.?|quantity|net|net ?position|position|open ?qty\.?|lots?|net ?lots|"
           r"no\.? of lots|net ?open ?qty|open ?position|open ?interest)$",
    "side": r"^(side|buy/sell|b/s|transaction ?type|trade ?type|action|direction)$",
    "type": r"^(type|option ?type|opt ?type|instrument ?type|ce/pe|call/put|inst ?type|instr ?type)$",
    "expiry": r"expiry|exp\.? ?date|maturity",
    "strike": r"strike",
    "client": r"^(client|client ?code|client ?id|ucc|account|account ?id|cp ?code|client ?account|clnt.*)$",
}
LONG_RE = re.compile(r"(long|buy|bought).*(qty|quantity|lots?)|(qty|quantity).*(long|buy)", re.I)
SHORT_RE = re.compile(r"(short|sell|sold).*(qty|quantity|lots?)|(qty|quantity).*(short|sell)", re.I)


def _rows_from_file(path: Path) -> list[list[str]]:
    if path.suffix.lower() in (".xlsx", ".xlsm"):
        from openpyxl import load_workbook
        wb = load_workbook(path, read_only=True, data_only=True)
        ws = wb.worksheets[0]
        out = [["" if v is None else str(v).strip() for v in r] for r in ws.iter_rows(values_only=True)]
        wb.close()
        return [r for r in out if any(r)]
    raw = path.read_bytes()
    text = raw.decode("utf-8-sig", errors="ignore") if raw[:3] == b"\xef\xbb\xbf" else raw.decode("utf-8", errors="ignore")
    first = next((ln for ln in text.splitlines() if ln.strip()), "")
    delim = max([",", ";", "\t", "|"], key=first.count)
    return [[c.strip() for c in r] for r in csv.reader(io.StringIO(text), delimiter=delim) if any(c.strip() for c in r)]


def _num(s) -> float | None:
    s = str(s).strip().replace(",", "").replace(" ", "")
    neg = s.startswith("(") and s.endswith(")")
    s = s.strip("()")
    try:
        v = float(s)
    except ValueError:
        return None
    return -v if neg else v


def _pick_pair(h: list[str]) -> tuple[int, int] | None:
    """Long and short quantity columns (exchange position files): post exercise/assignment first, then
    carry-forward/net/open, then any; the last such column in the file wins (files list BF, day, then final)."""
    longs = [i for i, c in enumerate(h) if LONG_RE.search(c) and not re.search(r"val|amt|price|rate", c, re.I)]
    shorts = [i for i, c in enumerate(h) if SHORT_RE.search(c) and not re.search(r"val|amt|price|rate", c, re.I)]
    if not longs or not shorts:
        return None
    for pref in (r"post", r"cf|carry|net|open|end|eod", r"."):
        lp = [i for i in longs if re.search(pref, h[i], re.I)]
        sp = [i for i in shorts if re.search(pref, h[i], re.I)]
        if lp and sp:
            return lp[-1], sp[-1]
    return None


def read_positions(path, market: dict, qty_mode: str = "auto") -> dict:
    """
    qty_mode: "auto" (lots when the quantity column's name says so), "units" or "lots".
    Returns {"rows": [...], "clients": [...], "qtyIsLots": bool, "columns": {...}}; each row has
    raw, client, contract fields, units (signed), status ("ok" or why it's not used).
    """
    path = Path(path)
    snap = market["snapshot"]
    unders = snap["underlyings"]
    syms = list(unders)
    today = (snap.get("date") or "").replace("-", "") or None
    rows = _rows_from_file(path)

    hi = -1
    for i, r in enumerate(rows[:50]):
        hits = sum(1 for c in r if any(re.search(rx, c, re.I) for rx in COLS.values())
                   or LONG_RE.search(c) or SHORT_RE.search(c))
        if hits >= 2:
            hi = i
            break
    if hi < 0:
        raise ValueError("Couldn't find a header row (an instrument/symbol column and a quantity column).")
    h = rows[hi]

    def col(key):
        return [i for i, c in enumerate(h) if re.search(COLS[key], c.strip(), re.I)]

    inst, qcol, side, typ, exp, strike, client = (col(k) for k in ("inst", "qty", "side", "type", "expiry", "strike", "client"))
    pair = None if qcol else _pick_pair(h)
    if not inst or not (qcol or pair):
        raise ValueError("The file needs an instrument/symbol column and a quantity column "
                         "(net quantity, or long and short quantity).")
    qty_name = h[qcol[0]] if qcol else h[pair[0]]
    lots_in = qty_mode == "lots" or (qty_mode == "auto" and bool(re.search(r"lot", qty_name, re.I)))
    used_cols = {"instrument": [h[i] for i in inst], "quantity": [h[qcol[0]]] if qcol else [h[pair[0]], h[pair[1]]],
                 "type": [h[i] for i in typ], "expiry": [h[i] for i in exp], "strike": [h[i] for i in strike],
                 "client": h[client[0]] if client else None}

    out = []
    for r in rows[hi + 1:]:
        cell = lambda i: r[i] if i < len(r) else ""  # noqa: E731
        text = " ".join(cell(i) for i in inst + exp + strike + typ).strip()
        if not text:
            continue
        if qcol:
            q = _num(cell(qcol[0]))
        else:
            lq, sq = _num(cell(pair[0])), _num(cell(pair[1]))
            q = None if lq is None and sq is None else (lq or 0) - (sq or 0)
        s = _norm(cell(side[0])) if side else ""
        if q is not None and s in ("S", "SELL", "SHORT", "SLD", "SOLD"):
            q = -abs(q)
        elif q is not None and s in ("B", "BUY", "LONG", "BOT", "BOUGHT"):
            q = abs(q)
        row = {"raw": " | ".join(c for c in r if c), "client": cell(client[0]) if client else "", "qtyIn": q}
        if q is None:
            out.append({**row, "status": "No quantity"})
            continue
        if q == 0:
            out.append({**row, "status": "Closed (quantity 0)"})
            continue
        c = parse_contract(text, syms)
        if not c:
            if re.search(r"total|^\s*$", text, re.I):
                continue
            out.append({**row, "status": "Contract not recognised (or not in this SPAN file)"})
            continue
        u = unders[c["u"]]
        pool = u["futures"] if c["kind"] == "F" else [o for o in u["options"] if o["o"] == c["kind"]]
        # NSE's SPAN file also carries BSE expiries (e.g. 29 and 31 Dec): only expiries listing this exact
        # contract, preferring NSE dates (lot file) or, for futures, an expiry that also has options
        # (no lot file: NSE expires on Tuesdays, or Monday after a holiday; BSE on Thursdays)
        if c["kind"] == "F":
            have = sorted({x["pe"] for x in pool})
        else:
            have = sorted({x["pe"] for x in pool if abs(x["k"] - c["k"]) < 1e-6})
        good = {k for k in (market["lots"].get(c["u"]) or {}) if k.isdigit()}
        if not good and market["exchange"] == "nse":
            good = {pe for pe in have if date(int(pe[:4]), int(pe[4:6]), int(pe[6:])).weekday() in (0, 1)}
        pe = (resolve_expiry(c, [x for x in have if x in good], today) if good else None) or resolve_expiry(c, have, today)
        if not pe:
            month_ok = c["kind"] != "F" and resolve_expiry(c, sorted({x["pe"] for x in pool}), today)
            out.append({**row, "u": c["u"], "status": "Strike not in this SPAN file" if month_ok
                        else "Expiry not in this SPAN file (expired?)"})
            continue
        lot = market["lot_for"](market["lots"], c["u"], pe) if market["lots"] else None
        if lots_in and not lot:
            out.append({**row, "u": c["u"], "status": "Quantity is in lots but no lot size for it (add a lot file)"})
            continue
        units = q * lot if lots_in else q
        leg = {"u": c["u"], "kind": c["kind"], "pe": pe, "qty": units}
        if c["kind"] != "F":
            leg["k"] = c["k"]
            hit = next((o for o in pool if o["pe"] == pe and abs(o["k"] - c["k"]) < 1e-6), None)
        else:
            hit = next((f for f in pool if f["pe"] == pe), None)
        if hit is None:
            out.append({**row, **leg, "status": "Strike not in this SPAN file"})
            continue
        out.append({**row, **leg, "lot": lot, "price": hit["p"], "status": "ok"})
    clients = sorted({r["client"] for r in out if r["status"] == "ok"})
    return {"rows": out, "clients": clients, "qtyIsLots": lots_in, "columns": used_cols, "file": path.name}


# ---------------------------------------------------------------- margins
def contract_label(p: dict) -> str:
    pe = p["pe"]
    d = f"{int(pe[6:])} {MONTHS[int(pe[4:6]) - 1]} {pe[:4]}"
    if p["kind"] == "F":
        return f"{p['u']} {d} FUT"
    k = p["k"]
    return f"{p['u']} {d} {int(k) if float(k).is_integer() else k} {'CE' if p['kind'] == 'C' else 'PE'}"


def merge_legs(rows: list[dict]) -> list[dict]:
    """Same contract on several rows -> one leg (quantities added); legs that net to zero are dropped."""
    by: dict[tuple, dict] = {}
    for r in rows:
        key = (r["u"], r["kind"], r["pe"], r.get("k"))
        if key in by:
            by[key]["qty"] += r["qty"]
        else:
            by[key] = {k: r[k] for k in ("u", "kind", "pe", "qty") } | ({"k": r["k"]} if r["kind"] != "F" else {})
            by[key]["price"] = r["price"]
            by[key]["lot"] = r.get("lot")
    return [p for p in by.values() if abs(p["qty"]) > 1e-9]


TOTAL_KEYS = ("span", "exposure", "otherMargins", "premiumPaid", "premiumReceived", "optionValueOffset", "total")


def compute(market: dict, book: dict, net_option_value: bool | None = None) -> dict:
    """
    Margin per client (clients never offset each other) and overall. need = total - premium paid: a bought
    option's premium is already paid, so it's shown but not part of the margin still to be blocked.
    """
    cfg = dict(market["cfg"])
    if net_option_value is not None and market["exchange"] == "nse":
        cfg["portfolio_option_value"] = net_option_value
    ok = [r for r in book["rows"] if r["status"] == "ok"]
    groups: dict[str, list] = {}
    for r in ok:
        groups.setdefault(r["client"], []).append(r)
    clients = []
    for name in sorted(groups):
        legs = merge_legs(groups[name])
        res = portfolio_margin(market["snapshot"], legs, cfg)
        for lg in legs:
            lg["label"] = contract_label(lg)
            lg["value"] = abs(lg["qty"]) * lg["price"]
        clients.append({"client": name, "legs": legs, "res": res, "need": res["total"] - res["premiumPaid"]})
    tot = {k: sum(c["res"].get(k, 0.0) for c in clients) for k in TOTAL_KEYS}
    tot["need"] = tot["total"] - tot["premiumPaid"]
    return {"clients": clients, "total": tot, "date": market["snapshot"].get("date"),
            "snapshot": market["snapshot"].get("snapshot"), "skipped": [r for r in book["rows"] if r["status"] != "ok"]}


def export_xlsx(result: dict, market: dict, book: dict, out_path) -> None:
    from openpyxl import Workbook
    from openpyxl.styles import Font

    wb = Workbook()
    ws = wb.active
    ws.title = "Summary"
    t = result["total"]
    ws.append(["SPAN file", market["file"]])
    ws.append(["Positions file", book["file"]])
    ws.append(["SPAN date", result["date"]])
    for n in market["notes"]:
        ws.append(["Note", n])
    ws.append([])
    for label, k in (("SPAN", "span"), ("Exposure", "exposure"), ("Other margins (MCX)", "otherMargins"),
                     ("Long option value used across underlyings", "optionValueOffset"),
                     ("Premium received (short options)", "premiumReceived"),
                     ("Premium paid (bought options, already paid)", "premiumPaid"),
                     ("Margin required (SPAN + exposure)", "need")):
        ws.append([label, round(t[k], 2)])
    multi = len(result["clients"]) > 1 or (result["clients"] and result["clients"][0]["client"])
    if multi:
        wc = wb.create_sheet("Clients")
        wc.append(["Client", "Positions", "SPAN", "Exposure", "Premium paid", "Margin required"])
        for c in result["clients"]:
            r = c["res"]
            wc.append([c["client"], len(c["legs"]), round(r["span"], 2), round(r["exposure"], 2),
                       round(r["premiumPaid"], 2), round(c["need"], 2)])
    wu = wb.create_sheet("By underlying")
    hdr = ["Client", "Underlying", "Expiring today", "Scan risk", "Calendar spread", "Short option min", "Short option value",
           "Long option value", "SPAN (before netting)", "Exposure", "Premium paid"]
    wu.append(hdr)
    for c in result["clients"]:
        for u in c["res"]["byUnderlying"]:
            wu.append([c["client"], u["underlying"], "yes" if u.get("expiringToday") else "", round(u["scan"], 2),
                       round(u["spread"], 2), round(u["som"], 2), round(u["premiumReceived"], 2),
                       round(u["longOptionValue"], 2), round(u["spanRaw"], 2), round(u["exposure"], 2),
                       round(u["premiumPaid"], 2)])
    wp = wb.create_sheet("Positions")
    wp.append(["Client", "Contract", "Expiry", "Side", "Quantity", "Lots", "Price", "Value"])
    for c in result["clients"]:
        for lg in c["legs"]:
            wp.append([c["client"], lg["label"], lg["pe"], "Buy" if lg["qty"] > 0 else "Sell", lg["qty"],
                       lg["qty"] / lg["lot"] if lg.get("lot") else None, lg["price"], round(lg["value"], 2)])
    if result["skipped"]:
        wsk = wb.create_sheet("Not used")
        wsk.append(["Row", "Why"])
        for r in result["skipped"]:
            wsk.append([r["raw"], r["status"]])
    for sh in wb.worksheets:
        for cell in sh[1]:
            cell.font = Font(bold=True)
        for colc in sh.columns:
            sh.column_dimensions[colc[0].column_letter].width = min(60, max(10, *(len(str(x.value or "")) + 2 for x in colc)))
    wb.save(out_path)
