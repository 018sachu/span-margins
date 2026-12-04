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
    with _open_text(path) as fh:
        text = fh.read()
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


def read_positions(path, market: dict, qty_mode: str = "auto", progress=None) -> dict:
    """
    qty_mode: "auto" (lots when the quantity column's name says so), "units" or "lots".
    Returns {"rows": [...], "clients": [...], "qtyIsLots": bool, "columns": {...}}; each row has
    raw, client, contract fields, units (signed), status ("ok" or why it's not used).
    """
    path = Path(path)
    if is_ncl_file(path):
        return read_ncl_positions(path, market, progress)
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
    groups: dict[str, dict] = {}
    contracts: dict[tuple, tuple] = {}
    for r in out:
        if r["status"] == "ok":
            key = (r["u"], r["kind"], r["pe"], r.get("k"))
            g = groups.setdefault(r["client"], {})
            g[key] = g.get(key, 0.0) + r["qty"]
            contracts[key] = (r["price"], r.get("lot"))
    skipped = [{"raw": r["raw"], "status": r["status"], "rows": 1} for r in out if r["status"] != "ok"]
    return _book(groups, contracts, skipped, path.name, "generic", lots_in, used_cols, len(out))


# ---------------------------------------------------------------- NSE Clearing position file (UDiFF)
NCL_COLS = ("TckrSymb", "FinInstrmTp", "XpryDt", "StrkPric", "OptnTp", "PstExrcAssgndLngQty", "PstExrcAssgndShrtQty")


def _open_text(path: Path):
    """Text handle for .csv / .txt, .gz or a .zip holding one file."""
    import gzip
    import zipfile
    suf = path.suffix.lower()
    if suf == ".gz":
        return gzip.open(path, "rt", encoding="utf-8-sig", errors="ignore", newline="")
    if suf == ".zip":
        zf = zipfile.ZipFile(path)
        name = next(n for n in zf.namelist() if not n.endswith("/"))
        return io.TextIOWrapper(zf.open(name), encoding="utf-8-sig", errors="ignore", newline="")
    return open(path, encoding="utf-8-sig", errors="ignore", newline="")


def is_ncl_file(path) -> bool:
    path = Path(path)
    if path.suffix.lower() in (".xlsx", ".xlsm"):
        return False
    with _open_text(path) as fh:
        head = fh.readline()
    return all(c in head for c in NCL_COLS)


def _iso_ymd(s: str) -> str | None:
    """'2026-12-29' / '29-Dec-2026' / '29-DEC-2026' / '20261229' -> '20261229'."""
    s = s.strip()
    if len(s) == 10 and s[4] == "-":
        return s[:4] + s[5:7] + s[8:]
    if len(s) == 8 and s.isdigit():
        return s
    m = re.fullmatch(r"(\d{1,2})[-/ ]([A-Za-z]{3})[-/ ](\d{4})", s)
    if m and m[2].upper() in MONTHS:
        return f"{m[3]}{MONTHS.index(m[2].upper()) + 1:02d}{int(m[1]):02d}"
    return None


def read_ncl_positions(path, market: dict, progress=None) -> dict:
    """
    NSE Clearing's F&O position file (Position_NCL_FO_0_TM_<member>_<date>_F_0000.csv.gz): one row per
    client and contract. Net quantity = PstExrcAssgndLngQty - PstExrcAssgndShrtQty (post exercise and
    assignment, in units); lot size from NewBrdLotQty. Contracts that expired on or before the file's
    business date are closed by then, so they're listed as expired and not margined.
    """
    path = Path(path)
    unders = market["snapshot"]["underlyings"]
    idx: dict[str, tuple[dict, dict]] = {}

    def index(u):
        if u not in idx:
            d = unders.get(u)
            idx[u] = (None, None) if d is None else (
                {f["pe"]: f["p"] for f in d["futures"]},
                {(o["pe"], o["o"], round(o["k"], 2)): o["p"] for o in d["options"]})
        return idx[u]

    cache: dict[tuple, str | None] = {}    # contract -> None (ok) or why it's not used
    contracts: dict[tuple, tuple] = {}     # contract -> (price, lot)
    groups: dict[str, dict] = {}
    skipped: dict[tuple, list] = {}        # (contract text, why) -> [rows, net qty]
    total = 0
    size = path.stat().st_size
    with _open_text(path) as fh:
        rdr = csv.reader(fh)
        h = [c.strip() for c in next(rdr)]
        ix = {c: i for i, c in enumerate(h)}
        iS, iT, iX, iK, iO, iL, iSh = (ix[c] for c in NCL_COLS)
        iAX = ix.get("FininstrmActlXpryDt")
        iC, iCT = ix.get("ClntId"), ix.get("ClntTp")
        iBiz, iLot = ix.get("BizDt"), ix.get("NewBrdLotQty")
        raw_fh = getattr(fh, "buffer", None)
        for n, r in enumerate(rdr, 1):
            if progress and n % 100000 == 0:
                try:
                    progress("Reading positions", min(0.99, (raw_fh.fileobj.tell() if hasattr(raw_fh, "fileobj")
                                                             else raw_fh.tell()) / size), n)
                except Exception:  # noqa: BLE001
                    progress("Reading positions", None, n)
            if len(r) <= iSh:
                continue
            total += 1
            lq, sq = r[iL], r[iSh]
            if lq == sq:
                continue
            try:
                q = float(lq or 0) - float(sq or 0)
            except ValueError:
                continue
            if q == 0:
                continue
            u = r[iS].strip().upper()
            tp = r[iT].strip().upper()
            kind = "F" if tp.endswith("F") else ("C" if r[iO].strip().upper() in ("CE", "CA") else "P")
            pe = _iso_ymd(r[iX]) or ""
            k = None if kind == "F" else round(float(r[iK] or 0), 2)
            key = (u, kind, pe, k)
            why = cache.get(key, 0)
            if why == 0:
                biz = _iso_ymd(r[iBiz]) if iBiz is not None else None
                fut, opt = index(u)
                if biz and pe and pe <= biz:
                    why = f"Expired on {pe[6:]}-{pe[4:6]}-{pe[:4]} (closed by the file's date)"
                elif fut is None:
                    why = "Underlying not in this SPAN file"
                else:
                    price = fut.get(pe) if kind == "F" else opt.get((pe, kind, k))
                    if price is None and iAX is not None:  # holiday-shifted expiry
                        ape = _iso_ymd(r[iAX]) or ""
                        price = fut.get(ape) if kind == "F" else opt.get((ape, kind, k))
                        if price is not None:
                            key2 = (u, kind, ape, k)
                            cache[key] = ("alias", key2)
                            contracts[key2] = (price, int(float(r[iLot] or 0)) if iLot is not None else None)
                    if price is None:
                        has_exp = pe in fut if kind == "F" else any(x[0] == pe and x[1] == kind for x in opt)
                        why = "Strike not in this SPAN file" if has_exp else "Expiry not in this SPAN file"
                    elif cache.get(key) is None:
                        why = None
                        contracts[key] = (price, int(float(r[iLot] or 0)) if iLot is not None else None)
                if why is None or isinstance(why, str):
                    cache[key] = why
                why = cache[key]
            if isinstance(why, tuple):
                key, why = why[1], None
            if why is not None:
                sk = skipped.setdefault((contract_label({"u": u, "kind": kind, "pe": pe or "00000000", "k": k}), why), [0, 0.0])
                sk[0] += 1
                sk[1] += q
                continue
            client = (r[iC].strip() if iC is not None else "") or (r[iCT].strip() if iCT is not None else "")
            g = groups.get(client)
            if g is None:
                g = groups[client] = {}
            g[key] = g.get(key, 0.0) + q
    skip = [{"raw": f"{label}  (net {_fmt_qty(qty)} over {rows:,} rows)", "status": why, "rows": rows}
            for (label, why), (rows, qty) in sorted(skipped.items(), key=lambda kv: -kv[1][0])]
    cols = {"instrument": ["TckrSymb", "FinInstrmTp", "XpryDt", "StrkPric", "OptnTp"],
            "quantity": ["PstExrcAssgndLngQty", "PstExrcAssgndShrtQty"], "client": "ClntId", "lots": "NewBrdLotQty"}
    return _book(groups, contracts, skip, path.name, "ncl", False, cols, total)


def _fmt_qty(q: float) -> str:
    return f"{q:+,.0f}" if float(q).is_integer() else f"{q:+,.2f}"


def _book(groups, contracts, skipped, name, fmt, lots_in, cols, total_rows) -> dict:
    groups = {c: {k: q for k, q in g.items() if abs(q) > 1e-9} for c, g in groups.items()}
    groups = {c: g for c, g in groups.items() if g}
    return {"groups": groups, "contracts": contracts, "skipped": skipped, "file": name, "format": fmt,
            "qtyIsLots": lots_in, "columns": cols, "rowsRead": total_rows,
            "clients": sorted(groups), "legs": sum(len(g) for g in groups.values())}


# ---------------------------------------------------------------- margins
def contract_label(p: dict) -> str:
    pe = p["pe"]
    try:
        d = f"{int(pe[6:])} {MONTHS[int(pe[4:6]) - 1]} {pe[:4]}"
    except (ValueError, IndexError):
        d = pe or "?"
    if p["kind"] == "F":
        return f"{p['u']} {d} FUT"
    k = p["k"]
    return f"{p['u']} {d} {int(k) if float(k).is_integer() else k} {'CE' if p['kind'] == 'C' else 'PE'}"


def _legs(g: dict) -> list[dict]:
    return [{"u": u, "kind": kind, "pe": pe, "qty": q, **({} if kind == "F" else {"k": k})}
            for (u, kind, pe, k), q in g.items()]


def _slim(snap: dict, opt_index: dict, g: dict) -> dict:
    """The snapshot with each underlying's options cut to this client's contracts (find_contract scans the
    option list, which runs to thousands of strikes for an index): same numbers, much faster."""
    unders = snap["underlyings"]
    mine: dict[str, list] = {}
    for (u, kind, pe, k) in g:
        if u not in mine:
            mine[u] = []
        if kind != "F":
            o = opt_index.get((u, pe, kind, k))
            if o is not None:
                mine[u].append(o)
    return {"date": snap.get("date"), "underlyings": {u: {**unders[u], "options": ops} for u, ops in mine.items()}}


def _opt_index(snap: dict) -> dict:
    return {(u, o["pe"], o["o"], round(o["k"], 2)): o for u, d in snap["underlyings"].items() for o in d["options"]}


def _cfg(market, net_option_value):
    cfg = dict(market["cfg"])
    if net_option_value is not None and market["exchange"] == "nse":
        cfg["portfolio_option_value"] = net_option_value
    return cfg


TOTAL_KEYS = ("span", "exposure", "otherMargins", "premiumPaid", "premiumReceived", "optionValueOffset", "total")
UNDER_KEYS = ("scan", "spread", "som", "premiumReceived", "longOptionValue", "spanRaw", "exposure", "premiumPaid",
              "otherMargins")


def compute(market: dict, book: dict, net_option_value: bool | None = None, progress=None) -> dict:
    """
    Margin per client (clients never offset each other) and the sum. need = total - premium paid: a bought
    option's premium is already paid, so it's shown but not part of the margin still to be blocked.
    Per client only the totals are kept: clients = [(client, legs, span, exposure, offset, premiumPaid,
    premiumReceived, otherMargins, total, need)]. Underlyings and contracts are summed over all clients;
    client_detail() gives one client's full breakdown.
    """
    cfg = _cfg(market, net_option_value)
    snap = market["snapshot"]
    clients = []
    tot = dict.fromkeys(TOTAL_KEYS, 0.0)
    by_u: dict[tuple, list] = {}
    n = len(book["groups"])
    oix = market.get("_optIndex")
    if oix is None:
        oix = market["_optIndex"] = _opt_index(snap)
    for i, (name, g) in enumerate(book["groups"].items(), 1):
        if progress and i % 2000 == 0:
            progress("Calculating margin", i / n, i)
        res = portfolio_margin(_slim(snap, oix, g), _legs(g), cfg)
        for k in TOTAL_KEYS:
            tot[k] += res[k]
        need = res["total"] - res["premiumPaid"]
        clients.append((name, len(g), res["span"], res["exposure"], res["optionValueOffset"], res["premiumPaid"],
                        res["premiumReceived"], res["otherMargins"], res["total"], need))
        for u in res["byUnderlying"]:
            a = by_u.get((u["underlying"], bool(u.get("expiringToday"))))
            if a is None:
                a = by_u[(u["underlying"], bool(u.get("expiringToday")))] = [0.0] * (len(UNDER_KEYS) + 1)
            for j, k in enumerate(UNDER_KEYS):
                a[j] += u[k]
            a[-1] += 1
    clients.sort(key=lambda c: -c[9])
    tot["need"] = tot["total"] - tot["premiumPaid"]
    under = [{"underlying": u, "expiringToday": today, **dict(zip(UNDER_KEYS, a)), "clients": int(a[-1])}
             for (u, today), a in by_u.items()]
    agg: dict[tuple, list] = {}
    for g in book["groups"].values():
        for key, q in g.items():
            a = agg.get(key)
            if a is None:
                a = agg[key] = [0.0, 0.0, 0]
            a[0 if q > 0 else 1] += abs(q)
            a[2] += 1
    contracts = []
    for key, (lng, sht, nc) in agg.items():
        price, lot = book["contracts"].get(key, (0.0, None))
        u, kind, pe, k = key
        contracts.append({"u": u, "kind": kind, "pe": pe, "k": k, "label": contract_label({"u": u, "kind": kind, "pe": pe, "k": k}),
                          "long": lng, "short": sht, "net": lng - sht, "clients": nc, "price": price, "lot": lot})
    return {"clients": clients, "total": tot, "byUnderlying": under, "contracts": contracts,
            "date": snap.get("date"), "snapshot": snap.get("snapshot"), "skipped": book["skipped"],
            "multi": any(c[0] for c in clients)}


def client_detail(market: dict, book: dict, client: str, net_option_value: bool | None = None) -> dict:
    """One client's full margin (portfolio_margin's result) and their legs with price, lots and value."""
    g = book["groups"].get(client, {})
    res = portfolio_margin(market["snapshot"], _legs(g), _cfg(market, net_option_value))
    legs = []
    for key, q in g.items():
        price, lot = book["contracts"].get(key, (0.0, None))
        u, kind, pe, k = key
        legs.append({"u": u, "kind": kind, "pe": pe, "k": k, "qty": q, "price": price, "lot": lot,
                     "label": contract_label({"u": u, "kind": kind, "pe": pe, "k": k}), "value": abs(q) * price})
    legs.sort(key=lambda x: (x["u"], x["pe"], x["kind"], x["k"] or 0))
    return {"res": res, "legs": legs, "need": res["total"] - res["premiumPaid"]}


def export_xlsx(result: dict, market: dict, book: dict, out_path, net_option_value=None, progress=None) -> None:
    """All of it to Excel (write-only, so a member file with hundreds of thousands of clients fits)."""
    from openpyxl import Workbook
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.styles import Font

    wb = Workbook(write_only=True)
    bold = Font(bold=True)

    def sheet(title, header, widths):
        ws = wb.create_sheet(title)
        for i, w in enumerate(widths):
            ws.column_dimensions[chr(65 + i)].width = w
        cells = []
        for h in header:
            c = WriteOnlyCell(ws, value=h)
            c.font = bold
            cells.append(c)
        ws.append(cells)
        return ws

    t = result["total"]
    ws = sheet("Summary", ["Item", "Value"], [48, 40])
    for row in (("SPAN file", market["file"]), ("Positions file", book["file"]), ("SPAN date", result["date"]),
                ("Rows read", book["rowsRead"]), ("Clients", len(result["clients"])), ("Positions", book["legs"]),
                *(("Note", n) for n in market["notes"])):
        ws.append(list(row))
    ws.append([])
    for label, k in (("SPAN", "span"), ("Exposure", "exposure"), ("Other margins (MCX)", "otherMargins"),
                     ("Long option value used across underlyings", "optionValueOffset"),
                     ("Premium received (short options)", "premiumReceived"),
                     ("Premium paid (bought options, already paid)", "premiumPaid"),
                     ("Margin required (SPAN + exposure)", "need")):
        ws.append([label, round(t[k], 2)])
    if result["multi"]:
        wc = sheet("Clients", ["Client", "Positions", "SPAN", "Exposure", "Long option value used", "Premium paid",
                               "Premium received", "Margin required"], [18, 10, 16, 16, 16, 16, 16, 18])
        for c in result["clients"]:
            wc.append([c[0], c[1], round(c[2], 2), round(c[3], 2), round(c[4], 2), round(c[5], 2), round(c[6], 2),
                       round(c[9], 2)])
    wu = sheet("By underlying", ["Underlying", "Expiring today", "Clients", "Scan risk", "Calendar spread",
                                 "Short option min", "Short option value", "Long option value",
                                 "SPAN (before netting)", "Exposure", "Premium paid"],
               [16, 10, 10, 16, 16, 16, 16, 16, 18, 16, 16])
    for u in sorted(result["byUnderlying"], key=lambda u: -(u["spanRaw"] + u["exposure"])):
        wu.append([u["underlying"], "yes" if u["expiringToday"] else "", u["clients"],
                   *(round(u[k], 2) for k in ("scan", "spread", "som", "premiumReceived", "longOptionValue", "spanRaw",
                                              "exposure", "premiumPaid"))])
    wk = sheet("Contracts", ["Contract", "Expiry", "Long qty", "Short qty", "Net qty", "Lot", "Clients", "Price"],
               [32, 10, 14, 14, 14, 8, 10, 12])
    for c in sorted(result["contracts"], key=lambda c: (c["u"], c["pe"], c["kind"], c["k"] or 0)):
        wk.append([c["label"], c["pe"], c["long"], c["short"], c["net"], c["lot"], c["clients"], c["price"]])
    wp = sheet("Positions", ["Client", "Contract", "Expiry", "Side", "Quantity", "Lots", "Price", "Value"],
               [18, 32, 10, 6, 12, 8, 12, 16])
    n = 0
    for client in (c[0] for c in result["clients"]):
        for key, q in book["groups"][client].items():
            price, lot = book["contracts"].get(key, (0.0, None))
            u, kind, pe, k = key
            wp.append([client, contract_label({"u": u, "kind": kind, "pe": pe, "k": k}), pe,
                       "Buy" if q > 0 else "Sell", q, q / lot if lot else None, price, round(abs(q) * price, 2)])
            n += 1
            if n >= 1_048_000:
                break
            if progress and n % 50000 == 0:
                progress("Writing Excel", n / max(1, book["legs"]), n)
        if n >= 1_048_000:
            break
    mgc = result.get("mg13")
    if mgc:
        lb = mgc.get("label", "MG13")
        wm = sheet(f"{lb} check", ["Client", "App SPAN", f"{lb} SPAN", "App exposure", f"{lb} exposure",
                                  "Difference (SPAN + exposure)"], [18, 16, 16, 16, 16, 22])
        for r in mgc["rows"]:
            wm.append([r[0], *(round(x, 2) for x in r[1:])])
    if result["skipped"]:
        wsk = sheet("Not used", ["Row / contract", "Why", "Rows"], [70, 50, 10])
        for r in result["skipped"]:
            wsk.append([r["raw"], r["status"], r.get("rows", 1)])
    if progress:
        progress("Saving Excel", None, n)
    wb.save(out_path)


# ---------------------------------------------------------------- NSE Clearing MG13 (client margin report)
MG13_COLS = ("span", "exposure", "premium", "eod", "peak")


def read_mg13(path) -> dict:
    """
    NSE Clearing's client margin report, either file:

    * Margin_NCL_FO_<...>_<member>_YYYYMMDD_F_0000.csv(.gz): header row, one client row per Lvl "P".
      SPANMrgn / LossMrgn = end-of-day positions at the end-of-day (.s) SPAN file (margin at actual parameters);
      SPANMrgnMin / XtrmLossMrgnMin = the same positions at the begin-of-day (i1) file (the figures MG13 shows).
    * F_MG13_<member>_DDMMYYYY.lis(.gz): no header: date, client, SPAN, 0, exposure, 0, net buy premium,
      end-of-day requirement, peak margin, client type. SPAN and exposure are the i1 figures above.

    Returns {"date", "clients": {client: {span, exposure, premium, eod, peak[, spanS, expS]}}, "file", "kind"}:
    span/exposure are always the i1 (begin-of-day) figures; spanS/expS, the .s ones, only from the Margin_NCL file.
    """
    path = Path(path)
    out, day, kind = {}, None, "mg13"
    with _open_text(path) as fh:
        rows = csv.reader(fh)
        first = next(rows, None)
        if first and "SPANMrgn" in first:
            kind = "ncl"
            ix = {h.strip(): i for i, h in enumerate(first)}
            need = ("Lvl", "ClntId", "BizDt", "SPANMrgn", "LossMrgn", "SPANMrgnMin", "XtrmLossMrgnMin",
                    "CnsltdCrstllsdOblgtnMrg", "EndOfDayRqrmntRptd", "AggtPeakLbltyRptd")
            miss = [c for c in need if c not in ix]
            if miss:
                raise ValueError(f"{path.name}: missing columns {', '.join(miss)}.")
            num = lambda r, c: float(r[ix[c]] or 0)  # noqa: E731
            for r in rows:
                if len(r) <= ix["AggtPeakLbltyRptd"] or r[ix["Lvl"]].strip() != "P":
                    continue
                day = day or r[ix["BizDt"]].strip()
                out[r[ix["ClntId"]].strip()] = {
                    "span": num(r, "SPANMrgnMin"), "exposure": num(r, "XtrmLossMrgnMin"),
                    "spanS": num(r, "SPANMrgn"), "expS": num(r, "LossMrgn"),
                    "premium": num(r, "CnsltdCrstllsdOblgtnMrg"), "eod": num(r, "EndOfDayRqrmntRptd"),
                    "peak": num(r, "AggtPeakLbltyRptd")}
        else:
            for r in _chain(first, rows):
                if len(r) < 9:
                    continue
                try:
                    v = [float(r[i]) for i in (2, 4, 6, 7, 8)]
                except ValueError:
                    continue  # a header line, if any
                day = day or r[0].strip()
                out[r[1].strip()] = dict(zip(MG13_COLS, v))
    if not out:
        raise ValueError(f"{path.name}: no client lines found (expected NSE Clearing's Margin_NCL or MG13 file).")
    return {"date": day, "clients": out, "file": path.name, "kind": kind}


def _chain(first, rows):
    if first:
        yield first
    yield from rows


def compare_mg13(result: dict, mg: dict) -> dict:
    """App SPAN and exposure per client against NSE Clearing's. rows: (client, app SPAN, NCL SPAN, app exposure,
    NCL exposure, difference in SPAN + exposure), largest differences first. With the Margin_NCL file the
    column compared follows the SPAN file used: the end-of-day (.s) file -> SPANMrgn/LossMrgn, otherwise
    (i1, begin-of-day) -> SPANMrgnMin/XtrmLossMrgnMin."""
    app = {c[0]: (c[2], c[3]) for c in result["clients"]}
    eod = mg.get("kind") == "ncl" and (result.get("snapshot") or "").lower() == "s"
    ks, ke = ("spanS", "expS") if eod else ("span", "exposure")
    mgc = {c: (v[ks], v[ke]) for c, v in mg["clients"].items()}
    names = {c for c, (s, e) in app.items() if s or e} | {c for c, (s, e) in mgc.items() if s or e}
    rows = []
    for c in names:
        s, e = app.get(c, (0.0, 0.0))
        ms, me = mgc.get(c, (0.0, 0.0))
        rows.append((c, s, ms, e, me, (s + e) - (ms + me)))
    rows.sort(key=lambda r: -abs(r[5]))
    bands = {"within ₹1": 0, "within ₹100": 0, "within 1%": 0, "more than 1%": 0}
    for r in rows:
        d, base = abs(r[5]), max(abs(r[2] + r[4]), 1.0)
        k = "within ₹1" if d <= 1 else "within ₹100" if d <= 100 else "within 1%" if d <= 0.01 * base else "more than 1%"
        bands[k] += 1
    if mg.get("kind") == "ncl":
        label = "NCL"
        basis = ("SPANMrgn / LossMrgn (end-of-day .s file)" if eod
                 else "SPANMrgnMin / XtrmLossMrgnMin (begin-of-day i1 file)")
    else:
        label, basis = "MG13", "MG13 (begin-of-day i1 file)"
    return {"rows": rows, "bands": bands, "file": mg["file"], "date": mg["date"], "label": label, "basis": basis,
            "kind": mg.get("kind", "mg13"),
            "appSpan": sum(r[1] for r in rows), "mgSpan": sum(r[2] for r in rows),
            "appExp": sum(r[3] for r in rows), "mgExp": sum(r[4] for r in rows),
            "onlyApp": sum(1 for r in rows if r[0] not in mgc), "onlyMg": sum(1 for r in rows if r[0] not in app)}


def find_mg13(positions_file) -> Path | None:
    """NSE Clearing's margin file for the position file's date, in the same folder: Margin_NCL_*_YYYYMMDD_*
    first (it has both the .s and i1 figures), else F_MG13_*_DDMMYYYY.lis(.gz)."""
    p = Path(positions_file)
    m = re.search(r"_(\d{4})(\d{2})(\d{2})_", p.name)
    if not m or not p.parent.exists():
        return None
    yyyymmdd, ddmmyyyy = m[1] + m[2] + m[3], m[3] + m[2] + m[1]
    files = list(p.parent.iterdir())
    for pat in (rf"Margin_NCL_.*_{yyyymmdd}_.*\.csv(\.gz)?$", rf"F_MG13_.*_{ddmmyyyy}\.lis(\.gz)?$"):
        hits = sorted(f for f in files if re.match(pat, f.name, re.I))
        if hits:
            return hits[-1]
    return None
