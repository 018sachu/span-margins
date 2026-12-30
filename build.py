"""
Build the site's data from a folder of SPAN files: NSE Clearing's (nsccl.*) and MCX Clearing's (MCXRPF-*).

    python build.py                      # reads raw/ (or "raw_dir" in config.json)
    python build.py --raw "D:/path/to/span/files"
    python build.py --rebuild            # re-parse everything, ignore the cache

Steps
  1. Parse every new .spn/.zip in the raw folder into a small per-underlying summary
     (cached in store/summaries/, so each file is parsed only once).
  2. For the newest snapshot, write full contract data for the margin calculator.
  3. Rebuild history, margin-change lists, CSV exports and the static API under site/api/v1/
     (MCX: site/api/v1/mcx/, history in store/mcx/summaries/).

Snapshots per day: i1 = begin day, i2..i5 = intraday, s = end of day.
MCX numbers its files 01..06 through the day: i1 = begin day, i2..i6 = intraday 1..5.
"""
from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import io
import re
import json
import shutil
import sys
import time
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from xml.etree.ElementTree import ParseError

from span import ban
from span.config import load_config, raw_dir as configured_raw_dir
from span.parser import parse_span, snapshot_from_name

ROOT = Path(__file__).resolve().parent
STORE = ROOT / "store"
SUMMARIES = STORE / "summaries"
SITE = ROOT / "site"
API = SITE / "api" / "v1"
SNAP_ORDER = {**{f"i{n}": n for n in range(1, 100)}, "s": 100}
SNAP_LABEL = {**{f"i{n}": f"Intraday {n - 1}" for n in range(2, 100)},
              "i1": "Begin day", "i10": "End of day", "s": "End of day"}
EXCHANGES = ("nse", "mcx")


def exchange_of(name: str) -> str:
    """Which clearing house a SPAN file is from, by its name."""
    return "mcx" if name.lower().startswith("mcxrpf") else "nse"


def mcx_config(cfg: dict) -> dict:
    """
    MCX settings in the engine's terms. MCX's extreme loss margin (ELM, at least 1% per its contract
    specs) plays the part of NSE's exposure margin: on futures and short options.
    """
    elm = float(cfg.get("mcx_elm_pct", 1.0))
    return {**cfg, "index_underlyings": cfg.get("mcx_index_underlyings", []),
            "exposure_index_pct": elm, "exposure_stock_pct": elm,
            "exposure_overrides_pct": dict(cfg.get("mcx_elm_overrides_pct", {})),
            # NSE's % of far-month calendar spread rule doesn't apply: MCX's SPAN file rates are used
            "calendar_spread_index_pct": None, "calendar_spread_stock_pct": None,
            # NSE nets long option value across underlyings; the MCX engine keeps each underlying apart
            "portfolio_option_value": False, "calendar_spread_file_rates": False}


# Physical units, in a common base per kind (grams for weights); others only convert to themselves.
_UNIT_BASE = {"GRMS": ("g", 1), "GRM": ("g", 1), "G": ("g", 1), "KGS": ("g", 1000), "KG": ("g", 1000),
              "MT": ("g", 1_000_000), "BBL": ("bbl", 1), "MMBTU": ("mmbtu", 1), "BALES": ("bale", 1),
              "BALE": ("bale", 1), "MWH": ("mwh", 1)}
MCX_LOT_FILE = ROOT / "data" / "mcx_lot_sizes.csv"


def _qty(text: str) -> tuple[str, float] | None:
    """'100 GRMS' -> ('g', 100.0); '1250 mmBtu' -> ('mmbtu', 1250.0)."""
    m = re.match(r"^\s*([\d.]+)\s*([A-Za-z]+)\s*$", text or "")
    if not m or m.group(2).upper() not in _UNIT_BASE:
        return None
    kind, mult = _UNIT_BASE[m.group(2).upper()]
    return kind, float(m.group(1)) * mult


def mcx_lot_table(cfg: dict, lot_file: Path = MCX_LOT_FILE) -> dict[str, float]:
    """
    Units of the quoted price in one lot, per commodity: the physical lot size from data/mcx_lot_sizes.csv
    (Dhan's "Commodities Lot Size - Futures" export: Commodity, Lot Size) divided by the price quotation
    unit in config.json (mcx_quote_units). GOLD: 1 KGS lot / price per 10 GRMS = 100.
    config.json mcx_lots (units per lot) overrides both.
    """
    table: dict[str, float] = {}
    quote = {k.upper(): v for k, v in cfg.get("mcx_quote_units", {}).items()}
    if lot_file.exists():
        with open(lot_file, newline="", encoding="utf-8-sig") as fh:
            for r in csv.DictReader(fh):
                sym = (r.get("Commodity") or "").strip().upper()
                lot, unit = _qty(r.get("Lot Size", "")), _qty(quote.get(sym, ""))
                if sym and lot and unit and lot[0] == unit[0] and unit[1]:
                    table[sym] = round(lot[1] / unit[1], 6)
                elif sym:
                    print(f"mcx lot sizes: can't convert {sym} ({r.get('Lot Size')} lot, quoted per "
                          f"{quote.get(sym, '?')}); set mcx_quote_units or mcx_lots in config.json")
    table.update({k.upper(): float(v) for k, v in cfg.get("mcx_lots", {}).items()})
    return {k: (int(v) if float(v).is_integer() else v) for k, v in table.items()}


def mcx_lots(cfg: dict, expiries: dict[str, set]) -> dict:
    """Lot sizes (units of the quoted price per lot) for every known expiry of each commodity."""
    table = mcx_lot_table(cfg)
    return {sym: {pe: table[sym] for pe in sorted(pes)} for sym, pes in expiries.items() if sym in table}


# ---------------------------------------------------------------- MCX daily margin file
# DailyMargin_YYYYMMDDHHMMSS.csv from mcxccl.com/risk-management/daily-margin: per futures contract the
# margin percentages MCX charges on top of SPAN, re-issued with each SPAN file (FileID 1, 2, ...).
MCX_MARGIN_RE = re.compile(r"^DailyMargin_(\d{8})(\d*)\.csv$", re.IGNORECASE)
MCX_MARGIN_COLS = {  # our key -> column in MCX's file
    "elmL": "ELM Long (%)", "elmS": "ELM Short (%)",
    "addL": "Additional Long Margin(%)", "addS": "Additional Short Margin(%)",
    "splL": "Special Long Margin(%)", "splS": "Special Short Margin(%)",
    "tender": "Tender Margin(%)", "delivery": "Delivery Margin(%)", "initial": "Initial Margin(%)",
}


def find_mcx_margin_file(folders: list[Path], ymd: str) -> Path | None:
    """Newest DailyMargin file for that day (YYYYMMDD)."""
    found = [p for d in folders if d.exists() for p in d.iterdir()
             if (m := MCX_MARGIN_RE.match(p.name)) and m.group(1) == ymd]
    return max(found, key=lambda p: p.name) if found else None


def load_mcx_margins(path: Path, file_no: int, include_delivery: bool = True) -> dict:
    """
    {SYMBOL: {"20261204": {"elmL": 1.25, ...}}} for the rows issued with SPAN file number `file_no`
    (or the latest issued before it; failing that, the latest in the file).
    """
    by_id: dict[int, dict] = {}
    with open(path, newline="", encoding="utf-8-sig") as fh:
        for r in csv.DictReader(fh):
            try:
                fid = int(r["FileID"])
                sym = r["Symbol"].strip().upper()
                pe = datetime.strptime(r["Expiry Date"].strip(), "%d%b%Y").strftime("%Y%m%d")
                vals = {k: float(r[col] or 0) for k, col in MCX_MARGIN_COLS.items()}
            except (KeyError, ValueError):
                continue
            if not include_delivery:
                vals["delivery"] = 0.0
            by_id.setdefault(fid, {}).setdefault(sym, {})[pe] = vals
    if not by_id:
        return {}
    ids = sorted(by_id)
    pick = file_no if file_no in by_id else max([i for i in ids if i <= file_no], default=ids[-1])
    return by_id[pick]


MCX_BHAV_RE = re.compile(r"^(?:[0-9a-f]+-)?BhavCopyDateWise_(\d{2})(\d{2})(\d{4})\.csv$", re.IGNORECASE)


def find_mcx_bhavcopy(folders: list[Path], ymd: str, same_day: bool) -> Path | None:
    """
    MCX bhavcopy (BhavCopyDateWise_DDMMYYYY.csv) whose closing prices value a SPAN file of day `ymd`: that
    day's own for the end-of-day file (`same_day`), otherwise the latest one before it (the previous close,
    the only one there is while the day trades).
    """
    found = {}
    for d in folders:
        if d.exists():
            for p in d.iterdir():
                if m := MCX_BHAV_RE.match(p.name):
                    found.setdefault(m.group(3) + m.group(2) + m.group(1), p)
    ok = [k for k in found if (k <= ymd if same_day else k < ymd)]
    return found[max(ok)] if ok else None


def load_mcx_bhavcopy(path: Path) -> dict:
    """{SYMBOL: {"20261204": close}} for the futures (FUTCOM, FUTIDX) in an MCX bhavcopy."""
    out: dict[str, dict] = {}
    with open(path, newline="", encoding="utf-8-sig") as fh:
        for r in csv.DictReader(fh):
            try:
                if not r["Instrument Name"].strip().upper().startswith("FUT"):
                    continue
                close = float(r["Close"] or 0)
                pe = datetime.strptime(r["Expiry Date"].strip(), "%d%b%Y").strftime("%Y%m%d")
            except (KeyError, ValueError):
                continue
            if close > 0:
                out.setdefault(r["Symbol"].strip().upper(), {})[pe] = close
    return out


def mcx_margin_file_ids(path: Path) -> set[int]:
    """SPAN file numbers (FileID) a DailyMargin file has rows for."""
    with open(path, newline="", encoding="utf-8-sig") as fh:
        return {int(r["FileID"]) for r in csv.DictReader(fh) if (r.get("FileID") or "").strip().isdigit()}


def mcx_extra_pct(m: dict) -> float:
    """Margin % on a short near-month future on top of SPAN and ELM: tender + additional + special + delivery."""
    return m["tender"] + m["addS"] + m["splS"] + m["delivery"]


def add_mcx_margins_to_history(summaries_dir: Path, folders: list[Path], cfg: dict) -> int:
    """
    Store each MCX snapshot's ELM % ("expPct") and other margins % ("othPct": tender + additional +
    special + delivery, short side) for its near-month future, from that day's DailyMargin file.
    Redone when a newer file for that day turns up. Returns how many summaries were updated.
    """
    incl = bool(cfg.get("mcx_include_delivery_margin", True))
    n = 0
    for sp in summaries_dir.glob("*.json"):
        s = json.loads(sp.read_text())
        f = find_mcx_margin_file(folders, s["date"].replace("-", ""))
        if f is None or s.get("marginFile") == f.name:
            continue
        m = load_mcx_margins(f, int(s["snap"][1:]) if s["snap"][1:].isdigit() else 99, incl)
        for sym, row in s["rows"].items():
            r = m.get(sym, {}).get(row.get("futExpiry"))
            if r:
                row["expPct"] = r["elmS"]
                row["othPct"] = rnd(mcx_extra_pct(r), 4)
            for expiry, future in row.get("futuresByExpiry", {}).items():
                rate = m.get(sym, {}).get(expiry)
                if rate:
                    future["expPct"] = rate["elmS"]
                    future["othPct"] = rnd(mcx_extra_pct(rate), 4)
        s["marginFile"] = f.name
        s["expFile"] = s.get("expFile")  # keep add_exposure_to_history from overwriting the file's ELM
        sp.write_text(json.dumps(s, separators=(",", ":")), encoding="utf-8")
        n += 1
    return n


def rnd(x, n=2):
    return round(float(x), n)


def snap_key(date: str, snap: str) -> tuple:
    return (date, SNAP_ORDER.get(snap, 0))


# ---------------------------------------------------------------- stocks: NSE expiries only
def is_nse_expiry(pe: str, lots: dict) -> bool:
    """
    NSE Clearing's SPAN file also lists BSE's contracts on the same stocks (e.g. Thursday 31 Dec next to NSE's
    Tuesday 29 Dec). lots: that stock's {"20270125": 425, ...} from NSE's contract file, which has NSE's exact dates
    but not those already expired: these are told apart by weekday (NSE Tuesday, BSE Thursday; one day or more
    earlier after a holiday).
    """
    exact = {k for k in lots if k.isdigit()}
    if any(k[:6] == pe[:6] for k in exact):
        return pe in exact
    return datetime.strptime(pe, "%Y%m%d").weekday() not in (2, 3)  # Wednesday, Thursday


def nse_only_stocks(snapshot: dict, lots: dict, indices: set) -> None:
    """Drop BSE expiries of stocks from a parsed SPAN file, in place, and stocks with no NSE futures left (dropped
    from NSE's F&O list, still on BSE's). Indices (SENSEX, ...) are left as they are."""
    for sym, u in list(snapshot["underlyings"].items()):
        if sym in indices:
            continue
        nse = lambda c: is_nse_expiry(c["pe"], lots.get(sym, {}))
        futures = [f for f in u["futures"] if nse(f)]
        if futures:
            u["futures"], u["options"] = futures, [o for o in u["options"] if nse(o)]
        elif u["futures"]:
            del snapshot["underlyings"][sym]


def nse_only_history(summaries: list[dict], lots: dict, indices: set, listed: set) -> None:
    """
    The same for saved summaries made before BSE expiries were dropped, in place: a stock's near-month future
    becomes its nearest NSE one. Figures the summary has only for the BSE contract (ATM IV, long-side SPAN; all
    futures figures in the oldest summaries, without futuresByExpiry) are removed, not passed off as NSE's.
    listed: the latest file's underlyings; stocks not in it any more are removed.
    """
    near_only = ("futScanLong", "futScanPct")
    iv = ("atmIv", "ivExpiry", "atmShortCallScan")
    ok = lambda sym, pe: is_nse_expiry(pe, lots.get(sym, {}))
    for s in summaries:
        s["rows"] = {sym: r for sym, r in s["rows"].items() if sym in listed or sym in indices}
        for sym, r in s["rows"].items():
            if sym in indices or not r.get("futExpiry"):
                continue
            by_expiry = r.get("futuresByExpiry")
            nse = {pe: f for pe, f in (by_expiry or {}).items() if ok(sym, pe)}
            if by_expiry:
                r["futuresByExpiry"] = nse
            if not ok(sym, r["futExpiry"]):
                for k in ("futExpiry", "fut", "futScanShort", *near_only):
                    r.pop(k, None)
                if nse:
                    pe = min(nse)
                    r.update(futExpiry=pe, **nse[pe])
            if r.get("ivExpiry") and not ok(sym, r["ivExpiry"]):
                for k in iv:
                    r.pop(k, None)


# ---------------------------------------------------------------- summaries
def summarise(snapshot: dict, include_expiries: bool = False) -> dict:
    """One small row per underlying: what the history and change pages need."""
    rows = {}
    mcx = str(snapshot.get("source", "")).upper().startswith("MCX")
    for sym, u in snapshot["underlyings"].items():
        # MCX: the "000000" physical price is not a tradable contract; use the near-month future instead
        if mcx and u["futures"]:
            spot = u["futures"][0]["p"]
        else:
            spot = u["spot"] or (u["futures"][0]["p"] if u["futures"] else 0)
        row = {
            "spot": rnd(spot),
            "priceScan": rnd(u["priceScan"]),
            "scanPct": rnd(u["priceScan"] / spot * 100, 3) if spot else None,
            "volScan": u["volScan"],
            "spreadRate": u["spreads"][0]["rate"] if u["spreads"] else None,
        }
        if u["futures"]:
            f = u["futures"][0]
            long_ = max(0.0, max(f["ra"]))
            short = max(0.0, max(-a for a in f["ra"]))
            row.update({
                "futExpiry": f["pe"],
                "fut": rnd(f["p"]),
                "futScanLong": rnd(long_),       # SPAN per unit, 1 long near-month future
                "futScanShort": rnd(short),      # SPAN per unit, 1 short near-month future
                "futScanPct": rnd(max(long_, short) / f["p"] * 100, 3) if f["p"] else None,
            })
        if include_expiries:
            row["futuresByExpiry"] = {
                f["pe"]: {"fut": rnd(f["p"]), "futScanShort": rnd(max(0.0, max(-a for a in f["ra"])))}
                for f in u["futures"]
            }
        if u["options"] and spot:
            first = u["options"][0]["pe"]
            near = [o for o in u["options"] if o["pe"] == first]
            ref = spot
            if mcx and near[0].get("upe"):      # MCX options are on a future: centre ATM on that future's price
                ref = next((f["p"] for f in u["futures"] if f["pe"] == near[0]["upe"]), spot)
            k = min({o["k"] for o in near}, key=lambda s: abs(s - ref))
            atm = [o for o in near if o["k"] == k]
            ivs = [o["v"] for o in atm if o["v"]]
            if ivs:
                row["atmIv"] = rnd(sum(ivs) / len(ivs) * 100, 2)
                row["ivExpiry"] = first
            short_call = next((o for o in atm if o["o"] == "C"), None)
            if short_call:
                row["atmShortCallScan"] = rnd(max(0.0, max(-a for a in short_call["ra"])))
        rows[sym] = row
    return {"date": snapshot["date"], "snap": snapshot["snapshot"], "created": snapshot["created"],
            "source": snapshot["source"], "rows": rows}


# site/js/margin.js has the same order. initial = MCX's Initial Margin % (floor on outright futures);
# vp = price the % margins are charged on (bhavcopy close; the SPAN file's price when there is none)
EXTRA_KEYS = ("elmL", "elmS", "addL", "addS", "splL", "splS", "tender", "delivery", "initial", "vp")


def compact_contracts(u: dict) -> dict:
    """Calculator format: small arrays instead of dicts (about 3x smaller JSON)."""
    opts: dict[str, list] = {}
    cd: dict[str, list] = {}  # composite deltas, row for row, for the margin's spread charges
    under: dict[str, str] = {}  # options on futures (MCX): option expiry -> its future's expiry
    for o in u["options"]:
        # the delta shown and used for delta checks is the contract's own (od); SPAN's composite one is in cd
        opts.setdefault(o["pe"], []).append([o["o"], o["k"], o["p"], o.get("od", o["d"]), o["v"], o["ra"]]
                                            + ([o["elm"]] if o.get("elm") is not None else []))
        cd.setdefault(o["pe"], []).append(o["d"])
        if o.get("upe"):
            under[o["pe"]] = o["upe"]
    extra = {pe: [m.get(k) for k in EXTRA_KEYS] for pe, m in u.get("extra", {}).items()}
    return {
        **({"optionUnder": under} if under else {}),
        **({"extra": extra} if extra else {}),
        "spot": u["spot"], "priceScan": u["priceScan"], "volScan": u["volScan"], "som": u["som"],
        "spreads": u["spreads"],
        "futures": [[f["pe"], f["p"], f.get("od", f["d"]), f["ra"]] + ([f["elm"]] if f.get("elm") is not None else [])
                    for f in u["futures"]],
        "fcd": [f["d"] for f in u["futures"]],
        "options": opts,
        "cd": cd,
    }


# ---------------------------------------------------------------- lot sizes
NSE_EPOCH = datetime(1980, 1, 1)  # NSE contract files count expiry in seconds from 1 Jan 1980
CONTRACT_RE = re.compile(r"FO_contract.*?(\d{8})\.csv(\.gz)?$", re.IGNORECASE)


def _lots_from_contract_file(p: Path, lots: dict) -> int:
    """NSE_FO_contract_DDMMYYYY.csv(.gz): one row per contract with TckrSymb, XpryDt, MinLot."""
    opener = gzip.open if p.suffix.lower() == ".gz" else open
    n = 0
    with opener(p, "rt", newline="", encoding="utf-8", errors="ignore") as fh:
        for r in csv.DictReader(fh):
            try:
                sym = r["TckrSymb"].strip().upper()
                lot = int(float(r["MinLot"]))
                pe = (NSE_EPOCH + timedelta(seconds=int(float(r["XpryDt"])))).strftime("%Y%m%d")
            except (KeyError, ValueError, TypeError):
                continue
            if sym and lot > 0:
                lots.setdefault(sym, {})[pe] = lot
                n += 1
    return n


def _lots_from_mktlots(p: Path, lots: dict) -> int:
    """fo_mktlots.csv: one row per symbol, one column per contract month (DEC-26, JAN-27, ...)."""
    with open(p, newline="", encoding="utf-8", errors="ignore") as fh:
        rows = list(csv.reader(fh))
    header, n = None, 0
    for r in rows:
        cells = [c.strip() for c in r]
        if len(cells) > 2 and cells[1].upper() == "SYMBOL":
            header = [c.upper() for c in cells]
            continue
        if not header or len(cells) < 3 or not cells[1]:
            continue
        m = lots.setdefault(cells[1].upper(), {})
        for h, v in zip(header[2:], cells[2:]):
            if v.isdigit() and h:
                m.setdefault(h, int(v))
                n += 1
    return n


def load_lots(folders: list[Path]) -> dict:
    """
    Lot sizes -> {SYMBOL: {"20261229": 30, "DEC-26": 30, ...}}.
    Exact expiry dates come from NSE's contract files (NSE_FO_contract_DDMMYYYY.csv.gz, and the
    NSE+BSE "interop" one if you save it e.g. as NSE_FO_contract_interop_DDMMYYYY.csv.gz).
    Month keys come from fo_mktlots.csv and are used only when the exact expiry is missing.
    """
    lots: dict[str, dict] = {}
    seen = set()
    contract_files = []
    for d in folders:
        if d.exists():
            contract_files += [p for p in d.iterdir() if CONTRACT_RE.search(p.name)]
    # newest date first; per date prefer .gz then .csv, and read each distinct file name stem once
    def ckey(p):
        ddmmyyyy = CONTRACT_RE.search(p.name).group(1)
        return ddmmyyyy[4:] + ddmmyyyy[2:4] + ddmmyyyy[:2]
    newest = max((ckey(p) for p in contract_files), default=None)
    for p in sorted(contract_files, key=lambda p: (p.suffix != ".gz", p.name)):
        if ckey(p) != newest:
            continue
        stem = p.name.lower().removesuffix(".gz")
        if stem in seen:
            continue
        seen.add(stem)
        print(f"lot sizes: {_lots_from_contract_file(p, lots):,} contracts from {p.name}")
    for d in folders:
        p = d / "fo_mktlots.csv"
        if p.exists():
            print(f"lot sizes: {_lots_from_mktlots(p, lots):,} month entries from fo_mktlots.csv")
            break
    if not lots:
        print("lot sizes: none found; calculator will work in units. Put NSE_FO_contract_DDMMYYYY.csv.gz "
              "or fo_mktlots.csv in the raw folder (python fetch_nse.py --lots).")
    return lots


# ---------------------------------------------------------------- exposure rates
EXPOSURE_RE = re.compile(r"^ael_(\d{2})(\d{2})(\d{4})\.csv$", re.IGNORECASE)


def _exposure_from_file(p: Path) -> dict:
    """ael_DDMMYYYY.csv: Sr No., Symbol, Instrument Type (OTH/OTM), Normal ELM%, Additional ELM%, Total%.
    OTH is the rate for futures and options; OTM (1.5x, for deep out-of-the-money short options) isn't
    used, because the file doesn't say which strikes count as deep OTM."""
    rates = {}
    with open(p, newline="", encoding="utf-8", errors="ignore") as fh:
        for r in csv.reader(fh):
            if len(r) < 6 or r[2].strip().upper() != "OTH":
                continue
            try:
                rates[r[1].strip().upper()] = float(r[5])
            except ValueError:
                continue
    return rates


def add_exposure_to_history(summaries_dir: Path, folders: list[Path], cfg: dict) -> int:
    """
    Record each snapshot's exposure rate per underlying ("expPct") in its saved summary, using NSE's
    exposure file for that same day (stocks, incl. additional ELM) or the index rate from config.json.
    Rates are stored, so later runs don't need old exposure files. A summary is (re)done when it has
    no rates yet, or only had an earlier day's file and that day's own file is now available.
    Returns how many summaries were updated.
    """
    files = {}
    for d in folders:
        if d.exists():
            for p in d.iterdir():
                m = EXPOSURE_RE.match(p.name)
                if m:
                    files.setdefault(f"{m.group(3)}-{m.group(2)}-{m.group(1)}", p)  # ISO date -> file
    index_set = set(cfg.get("index_underlyings", []))
    manual = cfg.get("exposure_overrides_pct", {})
    cache, n = {}, 0
    for sp in summaries_dir.glob("*.json"):
        s = json.loads(sp.read_text())
        exact = files.get(s["date"])
        if "expFile" in s and (s["expFile"] == (exact and exact.name) or not exact):
            continue  # already has that day's rates (or nothing better is available)
        src = exact or files.get(max((d for d in files if d <= s["date"]), default=""), None)
        if src is None and "expFile" in s:
            continue
        if src not in cache:
            cache[src] = _exposure_from_file(src) if src else {}
        rates = cache[src]
        for sym, row in s["rows"].items():
            row["expPct"] = manual.get(sym) or rates.get(sym) or (
                cfg.get("exposure_index_pct", 2.0) if sym in index_set else cfg.get("exposure_stock_pct", 3.5))
        s["expFile"] = src.name if src else None
        sp.write_text(json.dumps(s, separators=(",", ":")), encoding="utf-8")
        n += 1
    return n


CONTRACT_ELM_RE = re.compile(r"^F_AEL_OPT_CONTRACTS_(\d{2})(\d{2})(\d{4})\.csv(\.gz)?$", re.IGNORECASE)
MON3 = {m: i + 1 for i, m in enumerate(["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"])}


def load_contract_elm(folders: list[Path], upto: str) -> tuple[dict, str | None]:
    """
    NSE's contract-wise ELM file (F_AEL_OPT_CONTRACTS_DDMMYYYY.csv.gz, no header):
      instrument, symbol, expiry (29-DEC-2026), strike, CE/PE/XX, 0, ELM %
    It gives the exact ELM of every futures and options contract, including the higher rates for far
    out-of-the-money options and on expiry day. Uses the file for `upto` (YYYY-MM-DD) or the newest before it.
    Returns ({(symbol, YYYYMMDD, "C"|"P"|"F", strike or None): ELM %}, file name).
    """
    best = None
    for d in folders:
        if not d.exists():
            continue
        for p in d.iterdir():
            m = CONTRACT_ELM_RE.match(p.name)
            if m:
                day = f"{m.group(3)}-{m.group(2)}-{m.group(1)}"
                if day <= upto and (best is None or day > best[0]):
                    best = (day, p)
    if best is None:
        print("contract ELM: no F_AEL_OPT_CONTRACTS_DDMMYYYY.csv.gz found; options use the stock/index rate")
        return {}, None
    return contract_elm_from_file(best[1]), best[1].name


def contract_elm_from_file(p: Path) -> dict:
    """One F_AEL_OPT_CONTRACTS file -> {(symbol, YYYYMMDD, "C"|"P"|"F", strike or None): ELM %}."""
    out = {}
    opener = gzip.open if p.suffix.lower() == ".gz" else open
    with opener(p, "rt", newline="", encoding="utf-8", errors="ignore") as fh:
        for r in csv.reader(fh):
            if len(r) < 7:
                continue
            try:
                dd, mon, yyyy = r[2].strip().upper().split("-")
                pe = f"{int(yyyy):04d}{MON3[mon]:02d}{int(dd):02d}"
                elm = float(r[6])
            except (ValueError, KeyError):
                continue
            kind = {"CE": "C", "PE": "P"}.get(r[4].strip().upper(), "F")
            k = None if kind == "F" else round(float(r[3]), 2)
            out[(r[1].strip().upper(), pe, kind, k)] = elm
    return out


def load_exposure(folders: list[Path]) -> tuple[dict, str | None]:
    """Per-stock exposure % from the newest NSE exposure file -> ({SYMBOL: pct}, file name)."""
    files = [p for d in folders if d.exists() for p in d.iterdir() if EXPOSURE_RE.match(p.name)]
    if not files:
        print("exposure: no ael_DDMMYYYY.csv found; using the flat rates in config.json "
              "(python fetch_nse.py --lots downloads it)")
        return {}, None
    newest = max(files, key=lambda p: EXPOSURE_RE.match(p.name).group(3, 2, 1))
    rates = _exposure_from_file(newest)
    print(f"exposure: {len(rates)} stock rates from {newest.name}")
    return rates, newest.name


# ---------------------------------------------------------------- history window
def prune_history(summaries_dir: Path, days: int) -> int:
    """
    Keep every snapshot (begin of day, intraday, end of day) of the last `days` trading days.
    Returns how many summary files were deleted.
    """
    files = {p: p.stem.rsplit("_", 1) for p in summaries_dir.glob("*.json") if "_" in p.stem}
    dates = sorted({d for d, _ in files.values()})
    if not dates or days <= 0:
        return 0
    keep = set(dates[-days:])
    n = 0
    for p, (d, s) in files.items():
        if d not in keep:
            p.unlink()
            n += 1
    return n


# ---------------------------------------------------------------- begin of day vs begin of day
MONTHS = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]
BOD_COLS = [  # (key, CSV header)
    ("sym", "Symbol"), ("lot", "Lot size"),
    ("pricePrev", "Price prev BOD"), ("price", "Price BOD"), ("priceChgPct", "Price chg %"),
    ("spanPctPrev", "SPAN % prev BOD"), ("spanPct", "SPAN % BOD"), ("spanPctChg", "SPAN % chg (pp)"),
    ("futExpiryPrev", "Prev futures expiry"), ("futExpiry", "Futures expiry"),
    ("spanLotPrev", "Fut SPAN/lot prev BOD"), ("spanLot", "Fut SPAN/lot BOD"),
    ("expPctPrev", "Exposure % prev BOD"), ("expPct", "Exposure % BOD"),
    ("expLotPrev", "Exposure/lot prev BOD"), ("expLot", "Exposure/lot BOD"),
    ("totalPrev", "Total margin/lot prev BOD"), ("total", "Total margin/lot BOD"),
    ("totalChg", "Total margin chg (Rs)"), ("totalChgPct", "Total margin chg %"),
    ("ivPrev", "ATM IV % prev BOD"), ("iv", "ATM IV % BOD"), ("ivChg", "ATM IV chg (pp)"),
    ("ca", "Corporate action"), ("adjFactor", "Prev BOD adjustment factor"), ("pricePrevRaw", "Price prev BOD (before adjustment)"),
]

# ---------------------------------------------------------------- corporate actions
BC_RE = re.compile(r"^bc(\d{2})(\d{2})(\d{4})\.csv$", re.IGNORECASE)


def update_corporate_actions(path: Path, folders: list[Path], keep_days: int = 180) -> dict:
    """
    Merge NSE's daily corporate-action files (bcDDMMYYYY.csv: SERIES, SYMBOL, ..., EX_DT, PURPOSE) into
    store/corporate_actions.json, which is kept in git so the GitHub job doesn't need old files.
    Only equity (EQ) rows, since F&O stocks are equities. Ex-dates older than `keep_days` are dropped.
    """
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        data = {"files": [], "actions": []}
    seen = {(a["sym"], a["exDate"], a["purpose"]) for a in data["actions"]}
    files = set(data["files"])
    for d in folders:
        if not d.exists():
            continue
        for p in d.iterdir():
            m = BC_RE.match(p.name)
            if not m:
                continue
            files.add(f"{m.group(3)}-{m.group(2)}-{m.group(1)}")
            with open(p, newline="", encoding="utf-8-sig", errors="ignore") as fh:
                for r in csv.DictReader(fh):
                    sym, ex, purpose = (r.get("SYMBOL") or "").strip().upper(), (r.get("EX_DT") or "").strip(), \
                        " ".join((r.get("PURPOSE") or "").split())
                    if (r.get("SERIES") or "").strip() != "EQ" or not sym or not purpose or not re.match(r"\d{4}-\d{2}-\d{2}$", ex):
                        continue
                    if (sym, ex, purpose) not in seen:
                        seen.add((sym, ex, purpose))
                        data["actions"].append({"sym": sym, "exDate": ex, "recordDate": (r.get("RECORD_DT") or "").strip(),
                                                "purpose": purpose})
    cutoff = (datetime.now(timezone.utc) - timedelta(days=keep_days)).date().isoformat()
    data["actions"] = sorted((a for a in data["actions"] if a["exDate"] >= cutoff), key=lambda a: (a["exDate"], a["sym"]))
    data["files"] = sorted(f for f in files if f >= cutoff)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=1), encoding="utf-8")
    return data


def lot_for(lots: dict, sym: str, pe: str | None) -> int | None:
    """Lot size for an expiry: exact date, else its month (fo_mktlots), else any expiry in that month."""
    m = lots.get(sym) or {}
    if not pe:
        return None
    if pe in m:
        return m[pe]
    month = f"{MONTHS[int(pe[4:6]) - 1]}-{pe[2:4]}"
    if month in m:
        return m[month]
    return next((v for k, v in m.items() if k.isdigit() and k[:6] == pe[:6]), None)


def ca_price_factor(purposes: list[str]) -> float:
    """
    NSE's adjustment factor for F&O contracts on a corporate action (nseindia.com, "Adjustments in case of
    Corporate Actions"): prices and strikes are divided by it, the market lot multiplied.
      Bonus A:B              -> (A+B)/B          e.g. BONUS 1:1 -> 2
      Split/consolidation    -> old FV / new FV  e.g. FVSPLT FRM RS 10 TO RS 2 -> 5
    Other corporate actions are tagged using the exchange's purpose text.
    """
    f = 1.0
    for purpose in purposes:
        p = purpose.upper()
        if (m := re.search(r"BONUS\D*?(\d+)\s*:\s*(\d+)", p)):
            a, b = int(m.group(1)), int(m.group(2))
            if b:
                f *= (a + b) / b
        elif (m := re.search(r"(?:SPLT|SPLIT|CONSOL\w*)\D*?(?:RS|RE)\.?\s*([\d.]+)\D+?(?:RS|RE)\.?\s*([\d.]+)", p)):
            old, new = float(m.group(1)), float(m.group(2))
            if old > 0 and new > 0:
                f *= old / new
    return f


def history_ca_factors(dates: list[str], actions: list[dict]) -> dict[str, float]:
    """Put each historical snapshot on the share basis of the latest snapshot."""
    factors = {}
    cumulative = 1.0
    events = sorted({(a["exDate"], a["purpose"]) for a in actions}, reverse=True)
    events = iter((date, purpose) for date, purpose in events if dates and date <= dates[-1])
    event = next(events, None)
    for date in reversed(dates):
        while event and event[0] > date:
            cumulative *= ca_price_factor([event[1]])
            event = next(events, None)
        if cumulative != 1:
            factors[date] = cumulative
    return factors


def contract_scan_pct(row: dict | None, pe: str | None) -> float | None:
    """
    SPAN on one short future expiring `pe`, as % of that future's price, from a summary row (None if the row has no
    data for that contract). MCX: each expiry has its own price and price scan, so the Margin changes page compares
    the same contract across files with this, not the file's underlying-level price scan and "spot".
    """
    if not row or not pe:
        return None
    f = row if row.get("futExpiry") == pe else (row.get("futuresByExpiry") or {}).get(pe)
    if not f or not f.get("fut") or f.get("futScanShort") is None:
        return None
    return rnd(f["futScanShort"] / f["fut"] * 100, 3)


def bod_vs_bod(summaries: list[dict], lots: dict, ca_for=None, mcx: bool = False) -> dict | None:
    """
    Latest trading day's begin-of-day file (i1) against the previous trading day's begin-of-day file:
    price, SPAN %, near-month futures margin per lot (SPAN on a short future + exposure) and ATM IV.
    None until there are two days with a begin-of-day file.
    ca_for(sym, after, upto) -> purposes of corporate actions with an ex-date in (after, upto]. For a bonus,
    split or consolidation, divide the previous BOD's per-unit figures by the factor. Use the
    current contract's published market lot, which already reflects the exchange adjustment.
    mcx: price and SPAN % are the compared futures contract's own (each MCX expiry has its own price and price
    scan; the file's underlying-level "spot" and price scan can move the other way, e.g. NATURALGAS 10-11 Dec 2026:
    scanPct 15.58% -> 14.12% while the December future's SPAN rose from 17.53% to 20.85% of its price).
    """
    bods = [s for s in summaries if s["snap"] == "i1"]
    if len(bods) < 2:
        return None
    prev, cur = bods[-2], bods[-1]

    def margin(r, lot):
        span = r.get("futScanShort") * lot if r.get("futScanShort") is not None and lot else None
        exp = r["fut"] * r["expPct"] / 100 * lot if r.get("fut") and r.get("expPct") is not None and lot else None
        # MCX: tender + additional + special + delivery on the short future (0 for NSE)
        oth = r["fut"] * r.get("othPct", 0) / 100 * lot if r.get("fut") and lot else 0.0
        return span, exp, (span + exp + oth if span is not None and exp is not None else None)

    def diff(a, b, n=2):
        return rnd(b - a, n) if a is not None and b is not None else None

    def pct(a, b):
        return rnd((b - a) / a * 100, 2) if a and b is not None else None

    def contract(row, pe):
        """The row's figures for the futures contract expiring `pe`, or None if it has no data for it."""
        if row.get("futExpiry") == pe:
            return row
        same = (row.get("futuresByExpiry") or {}).get(pe)
        if not same:
            return None
        out = {**row, **{k: v for k, v in same.items() if v is not None}, "futExpiry": pe}
        if "othPct" not in same:
            out.pop("othPct", None)
        return out

    def compare_row(sym, a, b, rolled_from, unmatched):
        lot = lot_for(lots, sym, b.get("futExpiry"))
        lot_a = lot_for(lots, sym, a.get("futExpiry")) or lot
        purposes = ca_for(sym, prev["date"], cur["date"]) if ca_for else []
        factor = ca_price_factor(purposes)
        raw_prev = a.get("spot")
        if factor != 1:
            # per-unit values divided by the factor, at today's (already adjusted) lot; ratios like SPAN %,
            # exposure % and IV are unchanged
            a = {**a, **{k: a[k] / factor for k in ("spot", "fut", "futScanShort", "futScanLong", "priceScan")
                         if a.get(k) is not None}}
            lot_a = lot
        sa, ea, ta = margin(a, lot_a)
        sb, eb, tb = margin(b, lot)
        r2 = lambda x: rnd(x, 2) if x is not None else None
        if mcx:
            px = lambda r: r.get("fut") or r["spot"]
            sp = lambda r: rnd(r["futScanShort"] / r["fut"] * 100, 3) if r.get("fut") and r.get("futScanShort") is not None else None
        else:
            px, sp = (lambda r: r["spot"]), (lambda r: r.get("scanPct"))
        return {
            "sym": sym, "lot": lot,
            "pricePrev": rnd(px(a)), "price": px(b), "priceChgPct": pct(px(a), px(b)),
            "spanPctPrev": sp(a), "spanPct": sp(b),
            "spanPctChg": diff(sp(a), sp(b), 3),
            "futExpiryPrev": a.get("futExpiry"), "futExpiry": b.get("futExpiry"),
            "spanLotPrev": r2(sa), "spanLot": r2(sb),
            "expPctPrev": a.get("expPct"), "expPct": b.get("expPct"),
            "expLotPrev": r2(ea), "expLot": r2(eb),
            "totalPrev": r2(ta), "total": r2(tb), "totalChg": diff(ta, tb), "totalChgPct": pct(ta, tb),
            "ivPrev": a.get("atmIv"), "iv": b.get("atmIv"), "ivChg": diff(a.get("atmIv"), b.get("atmIv")),
            "ca": "; ".join(purposes) or None,
            "adjFactor": rnd(factor, 4) if factor != 1 else None,
            "pricePrevRaw": raw_prev if factor != 1 else None,
            "rolledFrom": rolled_from,          # prev BOD's near-month contract, replaced by today's contract
            "contractChanged": unmatched or None,
        }

    MONTHS_SHOWN = 3  # near, next and far month: the page's expiry navigator
    months: list[list] = [[] for _ in range(MONTHS_SHOWN)]
    for sym, b0 in sorted(cur["rows"].items()):
        a0 = prev["rows"].get(sym)
        if not a0:
            continue  # new underlying: nothing to compare with
        exps = sorted({b0.get("futExpiry"), *(b0.get("futuresByExpiry") or {})} - {None})
        for k, pe in enumerate(exps[:MONTHS_SHOWN]):
            b = contract(b0, pe)
            # Same contract on both days: today's k-th future against that SAME contract in the previous BOD.
            # (For the near month this also handles roll-overs: an expiring contract's delivery-period margins
            # would otherwise show up as a huge fall.)
            a = contract(a0, pe)
            rolled_from = a0.get("futExpiry") if a is not None and k == 0 and a0.get("futExpiry") != pe else None
            unmatched = a is None
            if a is None:
                if k:
                    continue  # no previous-day data for this contract (older history): not shown for this month
                a = a0  # near month, older history: compare with the previous near month, flagged on the page
            months[k].append(compare_row(sym, a, b, rolled_from, unmatched))

    return {"date": cur["date"], "prevDate": prev["date"],
            "created": cur["created"], "prevCreated": prev["created"],
            "marginFile": cur.get("marginFile"), "prevMarginFile": prev.get("marginFile"),
            "rows": months[0], "months": months}  # rows = near month (CSV); months = near, next, far


# ---------------------------------------------------------------- main build
def pm2_snapshot(day_snaps: list[dict]) -> dict | None:
    """
    The latest day's 2 PM SPAN file, whose deltas NSE uses for the F&O ban penalty: of the day's intraday files
    created 13:30-15:00, the one created nearest 14:00. None until it's out (e.g. before 2 PM).
    day_snaps: [{"snap", "created"}] of the latest day, created as YYYYMMDDHHMM.
    """
    mins = lambda c: int(c[8:10]) * 60 + int(c[10:12])
    cands = [s for s in day_snaps if s["snap"].startswith("i") and s.get("created") and len(s["created"]) >= 12
             and s["created"][:8] == s.get("date", s["created"][:8]) and 13 * 60 + 30 <= mins(s["created"]) <= 15 * 60]
    return min(cands, key=lambda s: abs(mins(s["created"]) - 14 * 60), default=None)


def ban_deltas(store_file: Path, files: list[Path], latest: dict, day_snaps: list[dict] = ()) -> dict | None:
    """
    F&O ban page: for every stock in NSE's newest ban list, each contract's SPAN delta at the end of the last day
    before the ban, at the previous day's close and in the latest day's 2 PM file (the latest ones are in
    contracts/). The end-of-day deltas are read once from the SPAN files and kept in store/ban.json; days no
    longer needed are dropped. The 2 PM file is read from raw/ each build (it's the latest day's).
    """
    store = ban.load_store(store_file)
    bans = ban.current_bans(store["lists"], latest["date"])
    if not bans:
        return None
    by_day = {d: p for p in files for d, s in [snapshot_from_name(p.name)] if s == "s"}
    for day, syms in ban.missing(store, bans).items():
        ymd = day.replace("-", "")
        if day == latest["date"] and latest["snapshot"] == "s":
            snap = latest
        elif ymd in by_day:
            snap = parse_span(by_day[ymd])
        else:
            print(f"::warning::F&O ban: no end-of-day SPAN file for {day}, so no deltas to compare with")
            continue
        for sym in syms:
            if sym in snap["underlyings"]:
                store["deltas"].setdefault(day, {})[sym] = ban.deltas_of(snap["underlyings"][sym])
    keep = ban.needed(bans)
    store["deltas"] = {d: {s: v for s, v in m.items() if s in keep[d]} for d, m in store["deltas"].items() if d in keep}
    ban.save_store(store_file, store)
    # the 2 PM file of the latest day, for the penalty
    pm = pm2_snapshot(list(day_snaps))
    pm_snap = None
    if pm and pm["snap"] == latest["snapshot"]:
        pm_snap = latest
    elif pm:
        ymd = latest["date"].replace("-", "")
        path = next((p for p in files if snapshot_from_name(p.name) == (ymd, pm["snap"])), None)
        try:
            pm_snap = parse_span(path) if path else None
        except Exception as e:  # a bad file only costs the 2 PM deltas
            print(f"::warning::F&O ban: couldn't read the 2 PM SPAN file {path.name}: {e}")
        if path is None:
            print(f"::warning::F&O ban: the 2 PM SPAN file ({pm['snap']}) isn't in raw/, so no 2 PM deltas")
    out = []
    for s in bans["scrips"]:
        u = latest["underlyings"].get(s["sym"])
        base, prev = (store["deltas"].get(s[k] or "", {}).get(s["sym"]) for k in ("base", "prev"))
        pmu = pm_snap and pm_snap["underlyings"].get(s["sym"])
        pm2 = ban.deltas_of(pmu) if pmu else None
        keys = ban.deltas_of(u)["d"] if u else {}
        out.append({"sym": s["sym"], "since": s["since"], "sinceKnown": s["sinceKnown"],
                    "base": base and {"date": s["base"], "spot": base["spot"]},
                    "prev": prev and {"date": s["prev"], "spot": prev["spot"]},
                    "pm2": pm2 and {"date": latest["date"], "snap": pm_snap["snapshot"], "created": pm_snap.get("created"),
                                    "spot": pm2["spot"]},
                    # contract -> [delta before the ban, delta at the previous close, delta in the 2 PM file];
                    # null = not listed then (or no 2 PM file yet)
                    "deltas": {k: [(base or {"d": {}})["d"].get(k), (prev or {"d": {}})["d"].get(k),
                                   (pm2 or {"d": {}})["d"].get(k)] for k in keys}})
    return {"tradeDate": bans["tradeDate"], "spanDate": latest["date"], "snap": latest["snapshot"], "scrips": out}


def write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, separators=(",", ":")), encoding="utf-8")


def file_digest(p: Path) -> str:
    """Short content hash of a file (SHA-1, first 16 hex digits)."""
    h = hashlib.sha1()
    with p.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()[:16]


def build(raw_dir: Path, rebuild: bool = False, api: Path | None = None, store: Path | None = None,
          exchange: str = "nse") -> None:
    t0 = time.time()
    mcx = exchange == "mcx"
    api = api or (API / "mcx" if mcx else API)
    store = store or (STORE / "mcx" if mcx else STORE)
    summaries_dir = store / "summaries"
    cfg = load_config()
    if mcx:
        cfg = mcx_config(cfg)
    summaries_dir.mkdir(parents=True, exist_ok=True)
    manifest_p = store / "manifest.json"
    manifest = {} if rebuild or not manifest_p.exists() else json.loads(manifest_p.read_text())

    files = sorted([p for p in raw_dir.iterdir()
                    if p.suffix.lower() in (".spn", ".zip") and snapshot_from_name(p.name)[1]
                    and exchange_of(p.name) == exchange])
    by_snap = {}
    for p in sorted(files, key=lambda p: p.suffix.lower() != ".spn"):
        by_snap.setdefault(snapshot_from_name(p.name), p)
    files = sorted(by_snap.values())
    if not files:
        if mcx:
            print(f"mcx: no MCX SPAN files (MCXRPF-YYYYMMDD-HHMM-NN-I.zip) in {raw_dir}; skipped")
            return
        sys.exit(f"No SPAN files (.spn/.zip named like nsccl.YYYYMMDD.i1.zip) in {raw_dir}")

    # NSE: lot sizes first, their exact expiry dates tell a stock's NSE contracts from its BSE ones
    indices = set(cfg.get("index_underlyings", []))
    lots = {} if mcx else load_lots([raw_dir, ROOT / "raw", ROOT])

    # newest snapshot by (date, i1<i2<..<s)
    def fkey(p):
        d, s = snapshot_from_name(p.name)
        return (d, SNAP_ORDER.get(s, 0))
    new = 0
    latest = None
    skipped = []
    for p in sorted(files, key=fkey, reverse=True):
        # v1: summaries keep every futures contract; mcx-v2: MCX price = near-month future, not the 000000 physical
        # nse-stocks-v1: NSE expiries only for stocks
        # by content, not modification time: the cloud job copies MCX and backed-up NSE files in afresh every
        # run, which gives them a new time, and they'd be parsed again each time for nothing
        stamp = f"{p.stat().st_size}-{file_digest(p)}-expiries-v1" + ("-mcx-v2" if mcx else "-nse-stocks-v1")
        # read before: skipped, unless its summary is missing (the manifest can be newer than store/summaries, when
        # an update starts before the one ahead of it has saved its history)
        d, sn = snapshot_from_name(p.name)
        saved = (summaries_dir / f"{d[:4]}-{d[4:6]}-{d[6:]}_{sn}.json").exists()
        if latest is not None and saved and manifest.get(p.name) == stamp:
            continue
        try:
            snap = parse_span(p)
            if mcx and not snap["underlyings"]:
                raise ValueError("no contracts found")
        except (ParseError, zipfile.BadZipFile, EOFError, IndexError, ValueError) as e:
            if not mcx:
                raise
            skipped.append(p.name)
            print(f"::warning::Skipping unreadable MCX SPAN file {p.name}: {e}")
            continue
        if not mcx:
            nse_only_stocks(snap, lots, indices)
        if latest is None:
            latest = snap
        summ = summarise(snap, include_expiries=True)  # every futures contract: BOD compares the same contract
        write_json(summaries_dir / f"{summ['date']}_{summ['snap']}.json", summ)
        manifest[p.name] = stamp
        new += 1
        print(f"parsed {p.name}: {len(snap['underlyings'])} underlyings")
    if latest is None:
        sys.exit(f"No readable {exchange.upper()} SPAN files in {raw_dir}")
    manifest_p.write_text(json.dumps(manifest, indent=1))

    # ---- trim the history window
    dropped = prune_history(summaries_dir, int(cfg.get("history_days", 25)))
    if dropped:
        print(f"history: dropped {dropped} snapshots older than the window")
    filled = add_exposure_to_history(summaries_dir, [] if mcx else [raw_dir, ROOT / "raw", ROOT], cfg)
    if filled:
        print(f"history: added exposure rates to {filled} snapshots")
    margin_folders = [raw_dir, ROOT / "raw"]
    if mcx:
        filled = add_mcx_margins_to_history(summaries_dir, margin_folders, cfg)
        if filled:
            print(f"history: added MCX daily margins (ELM, tender, additional, special, delivery) to {filled} snapshots")

    # ---- load all summaries, sorted oldest -> newest
    summaries = [json.loads(p.read_text()) for p in summaries_dir.glob("*.json")]
    summaries.sort(key=lambda s: snap_key(s["date"], s["snap"]))
    if not mcx:
        nse_only_history(summaries, lots, indices, set(latest["underlyings"]))
    latest_key = snap_key(latest["date"], latest["snapshot"])
    cur = next(s for s in reversed(summaries) if snap_key(s["date"], s["snap"]) == latest_key)
    summaries = [s for s in summaries if snap_key(s["date"], s["snap"]) <= latest_key]

    if api.exists():  # start clean, but keep the other exchange's folder (api/v1/mcx) when building NSE
        for p in api.iterdir():
            if not (p.name in EXCHANGES and p.is_dir()):
                shutil.rmtree(p) if p.is_dir() else p.unlink()
    api.mkdir(parents=True, exist_ok=True)

    # ---- the day's begin-of-day file (first snapshot of the latest date), for the calculator's BOD / Latest
    # switch. None when the latest file is itself the first of its day.
    day = latest["date"].replace("-", "")  # file names carry YYYYMMDD
    bod_file = min((p for p in files if snapshot_from_name(p.name)[0] == day), key=fkey, default=None)
    bod_snap = None
    if bod_file is not None and fkey(bod_file) != (day, SNAP_ORDER.get(latest["snapshot"], 0)):
        try:
            bod_snap = parse_span(bod_file)
            if not bod_snap["underlyings"]:
                raise ValueError("no contracts found")
            if not mcx:
                nse_only_stocks(bod_snap, lots, indices)
        except (ParseError, zipfile.BadZipFile, EOFError, IndexError, ValueError) as e:
            print(f"::warning::Begin-of-day file {bod_file.name} unreadable, calculator shows the latest file only: {e}")
            bod_snap = None
    bod_summary = bod_snap and next((s for s in summaries if snap_key(s["date"], s["snap"])
                                == snap_key(bod_snap["date"], bod_snap["snapshot"])), None)

    # ---- MCX: margins on top of SPAN for each future, from the day's DailyMargin file
    margin_file = None
    bhav_files: dict[str, str | None] = {}
    if mcx:
        margin_file = find_mcx_margin_file(margin_folders, cur["date"].replace("-", ""))
        if margin_file:
            incl = bool(cfg.get("mcx_include_delivery_margin", True))
            for snap in filter(None, (latest, bod_snap)):
                sn = snap["snapshot"]
                mm = load_mcx_margins(margin_file, int(sn[1:]) if sn[1:].isdigit() else 99, incl)
                eod = SNAP_LABEL.get(sn) == "End of day"
                bf = find_mcx_bhavcopy(margin_folders + [ROOT / "inputs" / "mcx"], day, eod)
                bhav = load_mcx_bhavcopy(bf) if bf else {}
                bhav_files["bod" if snap is bod_snap else "latest"] = bf.name if bf else None
                # Initial Margin % only from rows issued with this very SPAN file: an earlier file's would bring back
                # that file's SPAN % (the % is SPAN at that file's parameters), not set a floor for this one
                file_no = int(sn[1:]) if sn[1:].isdigit() else 99
                same_file = mcx_margin_file_ids(margin_file) and file_no in mcx_margin_file_ids(margin_file)
                hits = 0
                for sym, u in snap["underlyings"].items():
                    ex = {}
                    for f in u["futures"]:
                        if f["pe"] in mm.get(sym, {}):
                            vp = bhav.get(sym, {}).get(f["pe"])
                            hits += vp is not None
                            ex[f["pe"]] = {**mm[sym][f["pe"]], "vp": vp if vp is not None else f["p"]}
                            if not same_file:
                                ex[f["pe"]]["initial"] = None
                    if ex:
                        u["extra"] = ex
                if snap is latest:
                    print(f"mcx margins: {sum(len(v) for v in mm.values())} futures from {margin_file.name}")
                print(f"mcx initial margin floor ({sn}): {'on' if same_file else f'off, {margin_file.name} has no rows for SPAN file {file_no}'}")
                print(f"mcx value base ({sn}): {f'{hits} futures at the close in {bf.name}' if bf else 'no bhavcopy, the SPAN file price'}")
        else:
            print("mcx margins: no DailyMargin_YYYYMMDD*.csv for this day; ELM from config.json, no tender/"
                  "additional/special/delivery margins")

    # ---- calculator contracts (latest snapshot, and the day's begin-of-day one in contracts_bod/), with NSE's
    # contract-wise ELM % where available (one file a day, so the same for both)
    contract_elm_file = None
    if not mcx:
        elm_map, contract_elm_file = load_contract_elm([raw_dir, ROOT / "raw", ROOT], cur["date"])
        for snap in filter(None, (latest, bod_snap)):
            hits = 0
            for sym, u in snap["underlyings"].items():
                for f in u["futures"]:
                    if (e := elm_map.get((sym, f["pe"], "F", None))) is not None:
                        f["elm"] = e; hits += 1
                for o in u["options"]:
                    if (e := elm_map.get((sym, o["pe"], o["o"], round(float(o["k"]), 2)))) is not None:
                        o["elm"] = e; hits += 1
            if contract_elm_file and snap is latest:
                print(f"contract ELM: {hits:,} contracts from {contract_elm_file}")
    for sym, u in latest["underlyings"].items():
        write_json(api / "contracts" / f"{sym}.json", compact_contracts(u))
    if bod_snap:
        for sym, u in bod_snap["underlyings"].items():
            write_json(api / "contracts_bod" / f"{sym}.json", compact_contracts(u))
        print(f"calculator: begin-of-day contracts from {bod_file.name}")

    # ---- lot sizes
    if mcx:
        expiries: dict[str, set] = {}
        for sym, u in latest["underlyings"].items():
            expiries.setdefault(sym, set()).update(c["pe"] for c in u["futures"] + u["options"])
        for s in summaries:
            for sym, r in s["rows"].items():
                if r.get("futExpiry"):
                    expiries.setdefault(sym, set()).add(r["futExpiry"])
        lots = mcx_lots(cfg, expiries)
        missing = sorted(set(latest["underlyings"]) - set(lots))
        if missing:
            print(f"mcx lot sizes: not in config.json mcx_lots, so in units: {', '.join(missing)}")
    else:
        # BSE index contracts from config.json (NSE's files don't list them)
        for sym, lot in cfg.get("bse_lot_sizes", {}).items():
            u = latest["underlyings"].get(sym)
            if u:  # month keys only (DEC-26), so the site still recognises these as BSE contracts
                for pe in {f["pe"] for f in u["futures"]} | {o["pe"] for o in u["options"]}:
                    lots.setdefault(sym, {}).setdefault(f"{MONTHS[int(pe[4:6]) - 1]}-{pe[2:4]}", int(lot))
    write_json(api / "lots.json", lots)

    # ---- corporate actions (bonus, split...) of F&O stocks, from NSE's daily bcDDMMYYYY.csv (NSE only)
    corp = ({"files": [], "actions": []} if mcx
            else update_corporate_actions(store / "corporate_actions.json", [raw_dir, ROOT / "raw", ROOT]))
    fo_syms = set(latest["underlyings"])
    ca_by_sym: dict[str, list] = {}
    for a in corp["actions"]:
        if a["sym"] in fo_syms:
            ca_by_sym.setdefault(a["sym"], []).append(a)

    def ca_between(sym, after, upto):
        """Purposes of corporate actions with an ex-date in (after, upto]: they explain jumps between two files."""
        if not after or not upto:
            return None
        hits = sorted({a["purpose"] for a in ca_by_sym.get(sym, []) if after < a["exDate"] <= upto})
        return "; ".join(hits) or None

    # ---- exposure: NSE's per-stock file, then config.json overrides on top (yours win). MCX: ELM from config.
    file_rates, exposure_file = ({}, None) if mcx else load_exposure([raw_dir, ROOT / "raw", ROOT])
    cfg["exposure_overrides_pct"] = {**file_rates, **cfg.get("exposure_overrides_pct", {})}

    # ---- history per underlying
    hist: dict[str, list] = {}
    for s in summaries:
        for sym, r in s["rows"].items():
            row = {"date": s["date"], "snap": s["snap"], **r}
            ca = "; ".join(sorted({a["purpose"] for a in ca_by_sym.get(sym, []) if a["exDate"] == s["date"]}))
            if ca:
                row["ca"] = ca
            hist.setdefault(sym, []).append(row)
    for sym, rows in hist.items():
        dates = list(dict.fromkeys(row["date"] for row in rows))
        factors = history_ca_factors(dates, ca_by_sym.get(sym, []))
        for row in rows:
            if row["date"] in factors:
                row["adjFactor"] = factors[row["date"]]
        write_json(api / "history" / f"{sym}.json", rows)

    # ---- changes: latest vs previous snapshot, vs previous day's last snapshot, vs today's first
    def find(pred):
        for s in reversed(summaries[:-1]):
            if pred(s):
                return s
        return None
    prev_snap = find(lambda s: True)
    prev_day = find(lambda s: s["date"] < cur["date"])
    day_first = next((s for s in summaries if s["date"] == cur["date"]), None)
    if day_first is cur:
        day_first = None

    def delta(a, b, key="scanPct"):
        if not b:
            return None
        x, y = a.get(key), b.get(key)
        return rnd(x - y, 3) if x is not None and y is not None else None

    if mcx:
        # the near-month future's own SPAN %, against the same contract in the other file
        def delta(a, b, key="scanPct"):  # noqa: F811 - replaces the underlying-level version for MCX
            if not b:
                return None
            if key != "scanPct":
                x, y = a.get(key), b.get(key)
            else:
                x, y = contract_scan_pct(a, a.get("futExpiry")), contract_scan_pct(b, a.get("futExpiry"))
            return rnd(x - y, 3) if x is not None and y is not None else None

    change_rows = []
    for sym, r in cur["rows"].items():
        change_rows.append({
            "sym": sym,
            "spot": r["spot"],
            **({"fut": r.get("fut")} if mcx else {}),
            "scanPct": contract_scan_pct(r, r.get("futExpiry")) if mcx else r["scanPct"],
            "futScanPct": r.get("futScanPct"),
            "futExpiry": r.get("futExpiry"),
            "atmIv": r.get("atmIv"),
            "dPrevSnap": delta(r, prev_snap and prev_snap["rows"].get(sym)),
            "dPrevDay": delta(r, prev_day and prev_day["rows"].get(sym)),
            "dIntraday": delta(r, day_first and day_first["rows"].get(sym)),
            "dIvPrevDay": delta(r, prev_day and prev_day["rows"].get(sym), "atmIv"),
            "ca": ca_between(sym, prev_day and prev_day["date"], cur["date"]),
        })
    change_rows.sort(key=lambda x: -abs(x["dPrevDay"] or x["dPrevSnap"] or 0))
    ref = lambda s: s and {"date": s["date"], "snap": s["snap"]}
    changes = {"date": cur["date"], "snap": cur["snap"], "created": cur["created"],
               "prevSnap": ref(prev_snap), "prevDay": ref(prev_day), "dayFirst": ref(day_first),
               "rows": change_rows}
    write_json(api / "changes" / "latest.json", changes)

    # ---- begin of day vs previous begin of day (page + CSV)
    bod = bod_vs_bod(summaries, lots,
                     lambda sym, after, upto: sorted({a["purpose"] for a in ca_by_sym.get(sym, [])
                                                      if after < a["exDate"] <= upto}), mcx=mcx)
    if bod:
        write_json(api / "bod" / "latest.json", bod)

    # ---- F&O ban list with the deltas it's compared with (NSE only)
    day_snaps = [{"snap": s["snap"], "created": s.get("created"), "date": s["date"].replace("-", "")}
                 for s in summaries if s["date"] == latest["date"]]
    bans = None if mcx else ban_deltas(store / "ban.json", files, latest, day_snaps)
    if bans:
        write_json(api / "ban.json", bans)
        print(f"F&O ban {bans['tradeDate']}: {', '.join(s['sym'] for s in bans['scrips']) or 'none'}")

    # ---- corporate actions list: from the start of the history window, including upcoming ex-dates
    since = summaries[0]["date"]
    write_json(api / "corporate_actions.json", {
        "updated": corp["files"][-1] if corp["files"] else None,
        "actions": sorted(([a for acts in ca_by_sym.values() for a in acts if a["exDate"] >= since]),
                          key=lambda a: (a["exDate"], a["sym"]))})

    # ---- meta / index
    index_set = set(cfg.get("index_underlyings", []))
    meta = {
        "exchange": exchange,
        **({"skippedFiles": skipped} if skipped else {}),
        "generatedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "latest": {"date": cur["date"], "snap": cur["snap"], "label": SNAP_LABEL.get(cur["snap"], cur["snap"]),
                   "created": cur["created"], "source": cur["source"]},
        # the day's first file, for the calculator's BOD / Latest switch (contracts_bod/{SYMBOL}.json)
        "bod": bod_snap and {"date": bod_snap["date"], "snap": bod_snap["snapshot"],
                        "label": SNAP_LABEL.get(bod_snap["snapshot"], bod_snap["snapshot"]),
                        "created": (bod_summary or {}).get("created"), "source": bod_file.name,
                        "underlyings": sorted(bod_snap["underlyings"])},
        "snapshots": [{"date": s["date"], "snap": s["snap"]} for s in summaries],
        "historyExpiries": sorted({pe for rows in hist.values() for r in rows
                                   for pe in (r.get("futExpiry"), *r.get("futuresByExpiry", {})) if pe}),
        "underlyings": sorted(
            [{"sym": sym, "spot": r["spot"], "scanPct": r["scanPct"], "index": sym in index_set,
              "expiries": sorted({f["pe"] for f in latest["underlyings"][sym]["futures"]}
                                 | {o["pe"] for o in latest["underlyings"][sym]["options"]})}
             for sym, r in cur["rows"].items() if sym in latest["underlyings"]],
            key=lambda x: (not x["index"], x["sym"])),
        # underlyings with no NSE contract-file entry are BSE-only (SENSEX, BANKEX, ...)
        "bse": [] if mcx else sorted(sym for sym in latest["underlyings"]
                                     if any(any(k.isdigit() for k in m) for m in lots.values())
                                     and not any(k.isdigit() for k in lots.get(sym, {}))),
        "config": {**{k: cfg[k] for k in ("index_underlyings", "exposure_index_pct", "exposure_stock_pct",
                                            "exposure_overrides_pct", "calendar_spread_index_pct",
                                            "calendar_spread_stock_pct", "calendar_spread_file_rates",
                                            "portfolio_option_value")
                      if cfg.get(k) is not None},
                   "as_of": latest["date"].replace("-", "")},
        "exposureFile": exposure_file,
        "contractElmFile": contract_elm_file,
        **({"marginFile": margin_file.name if margin_file else None,
            "includeDelivery": bool(cfg.get("mcx_include_delivery_margin", True)),
            "bhavFile": bhav_files.get("latest"), "bodBhavFile": bhav_files.get("bod")} if mcx else {}),
    }
    write_json(api / "meta.json", meta)

    # ---- CSV exports
    exp = api / "exports"
    exp.mkdir(parents=True, exist_ok=True)
    cols = ["date", "snap", "sym", "spot", "priceScan", "scanPct", "volScan", "fut", "futExpiry",
            "futScanLong", "futScanShort", "futScanPct", "atmIv", "ivExpiry", "atmShortCallScan", "spreadRate"]
    with open(exp / "span_history.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(cols)
        for s in summaries:
            for sym, r in sorted(s["rows"].items()):
                w.writerow([s["date"], s["snap"], sym] + [r.get(c, "") for c in cols[3:]])

    buf = io.StringIO()
    w = csv.writer(buf)
    # delta = the contract's own delta; compositeDelta = SPAN's scenario-weighted one (margin spread charges)
    w.writerow(["sym", "type", "expiry", "strike", "price", "delta", "iv", "priceScan"] + [f"ra{i}" for i in range(1, 17)]
               + ["compositeDelta"])
    for sym, u in sorted(latest["underlyings"].items()):
        for f in u["futures"]:
            w.writerow([sym, "FUT", f["pe"], "", f["p"], f.get("od", f["d"]), "", f["ps"]] + f["ra"] + [f["d"]])
        for o in u["options"]:
            w.writerow([sym, "CE" if o["o"] == "C" else "PE", o["pe"], o["k"], o["p"], o.get("od", o["d"]), o["v"], o["ps"]] + o["ra"]
                       + [o["d"]])
    name = f"span_contracts_{cur['date']}_{cur['snap']}"
    with zipfile.ZipFile(exp / "latest_contracts.zip", "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(name + ".csv", buf.getvalue())
    index = {
        "span_history.csv": "Per underlying, per snapshot: spot, price scan %, near-month futures SPAN per unit, ATM IV",
        "latest_contracts.zip": f"Every futures and options contract in the latest snapshot ({name}) with its 16-scenario risk array",
    }
    if bod:
        # utf-8-sig so Excel opens it with the right encoding
        with open(exp / "bod_vs_bod.csv", "w", newline="", encoding="utf-8-sig") as fh:
            w = csv.writer(fh)
            w.writerow([h for _, h in BOD_COLS])
            for r in bod["rows"]:
                w.writerow(["" if r[k] is None else r[k] for k, _ in BOD_COLS])
        index["bod_vs_bod.csv"] = (f"Begin of day {bod['date']} vs begin of day {bod['prevDate']}, per underlying: price, "
                                   "SPAN %, near-month futures SPAN + exposure = total margin per lot, ATM IV, and the changes")
    write_json(exp / "index.json", index)

    print(f"built {len(summaries)} snapshots ({new} newly parsed), latest {cur['date']} {cur['snap']}, "
          f"{len(latest['underlyings'])} underlyings in {time.time() - t0:.1f}s -> {api}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--raw", help="folder with SPAN .zip/.spn files (default: config raw_dir or ./raw)")
    ap.add_argument("--rebuild", action="store_true", help="re-parse every file")
    a = ap.parse_args()
    raw = Path(a.raw).resolve() if a.raw else configured_raw_dir()
    build(raw, a.rebuild)                     # NSE first: it rebuilds api/v1 (keeping api/v1/mcx)
    build(raw, a.rebuild, exchange="mcx")     # then MCX into api/v1/mcx, if there are MCX files
