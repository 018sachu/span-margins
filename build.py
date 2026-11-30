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
import io
import re
import json
import shutil
import sys
import time
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from span.config import load_config, raw_dir as configured_raw_dir
from span.parser import parse_span, snapshot_from_name

ROOT = Path(__file__).resolve().parent
STORE = ROOT / "store"
SUMMARIES = STORE / "summaries"
SITE = ROOT / "site"
API = SITE / "api" / "v1"
SNAP_ORDER = {"i1": 1, "i2": 2, "i3": 3, "i4": 4, "i5": 5, "i6": 6, "s": 9}
SNAP_LABEL = {"i1": "Begin day", "i2": "Intraday 1", "i3": "Intraday 2", "i4": "Intraday 3",
              "i5": "Intraday 4", "i6": "Intraday 5", "s": "End of day"}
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
            "exposure_overrides_pct": dict(cfg.get("mcx_elm_overrides_pct", {}))}


def mcx_lots(cfg: dict, expiries: dict[str, set]) -> dict:
    """Lot sizes from config.json (mcx_lots: units of the quoted price per lot) for every known expiry."""
    table = cfg.get("mcx_lots", {})
    return {sym: {pe: table[sym] for pe in sorted(pes)} for sym, pes in expiries.items() if sym in table}


def rnd(x, n=2):
    return round(float(x), n)


def snap_key(date: str, snap: str) -> tuple:
    return (date, SNAP_ORDER.get(snap, 0))


# ---------------------------------------------------------------- summaries
def summarise(snapshot: dict) -> dict:
    """One small row per underlying: what the history and change pages need."""
    rows = {}
    for sym, u in snapshot["underlyings"].items():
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
        if u["options"] and spot:
            first = u["options"][0]["pe"]
            near = [o for o in u["options"] if o["pe"] == first]
            k = min({o["k"] for o in near}, key=lambda s: abs(s - spot))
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


def compact_contracts(u: dict) -> dict:
    """Calculator format: small arrays instead of dicts (about 3x smaller JSON)."""
    opts: dict[str, list] = {}
    under: dict[str, str] = {}  # options on futures (MCX): option expiry -> its future's expiry
    for o in u["options"]:
        opts.setdefault(o["pe"], []).append([o["o"], o["k"], o["p"], o["d"], o["v"], o["ra"]])
        if o.get("upe"):
            under[o["pe"]] = o["upe"]
    return {
        **({"optionUnder": under} if under else {}),
        "spot": u["spot"], "priceScan": u["priceScan"], "volScan": u["volScan"], "som": u["som"],
        "spreads": u["spreads"],
        "futures": [[f["pe"], f["p"], f["d"], f["ra"]] for f in u["futures"]],
        "options": opts,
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
    ("spanLotPrev", "Fut SPAN/lot prev BOD"), ("spanLot", "Fut SPAN/lot BOD"),
    ("expPctPrev", "Exposure % prev BOD"), ("expPct", "Exposure % BOD"),
    ("expLotPrev", "Exposure/lot prev BOD"), ("expLot", "Exposure/lot BOD"),
    ("totalPrev", "Total margin/lot prev BOD"), ("total", "Total margin/lot BOD"),
    ("totalChg", "Total margin chg (Rs)"), ("totalChgPct", "Total margin chg %"),
    ("ivPrev", "ATM IV % prev BOD"), ("iv", "ATM IV % BOD"), ("ivChg", "ATM IV chg (pp)"),
]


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


def bod_vs_bod(summaries: list[dict], lots: dict) -> dict | None:
    """
    Latest trading day's begin-of-day file (i1) against the previous trading day's begin-of-day file:
    price, SPAN %, near-month futures margin per lot (SPAN on a short future + exposure) and ATM IV.
    None until there are two days with a begin-of-day file.
    """
    bods = [s for s in summaries if s["snap"] == "i1"]
    if len(bods) < 2:
        return None
    prev, cur = bods[-2], bods[-1]

    def margin(r, lot):
        span = r.get("futScanShort") * lot if r.get("futScanShort") is not None and lot else None
        exp = r["fut"] * r["expPct"] / 100 * lot if r.get("fut") and r.get("expPct") is not None and lot else None
        return span, exp, (span + exp if span is not None and exp is not None else None)

    def diff(a, b, n=2):
        return rnd(b - a, n) if a is not None and b is not None else None

    def pct(a, b):
        return rnd((b - a) / a * 100, 2) if a and b is not None else None

    rows = []
    for sym, b in sorted(cur["rows"].items()):
        a = prev["rows"].get(sym)
        if not a:
            continue  # new underlying: nothing to compare with
        lot = lot_for(lots, sym, b.get("futExpiry"))
        lot_a = lot_for(lots, sym, a.get("futExpiry")) or lot
        sa, ea, ta = margin(a, lot_a)
        sb, eb, tb = margin(b, lot)
        r2 = lambda x: rnd(x, 2) if x is not None else None
        rows.append({
            "sym": sym, "lot": lot,
            "pricePrev": a["spot"], "price": b["spot"], "priceChgPct": pct(a["spot"], b["spot"]),
            "spanPctPrev": a.get("scanPct"), "spanPct": b.get("scanPct"),
            "spanPctChg": diff(a.get("scanPct"), b.get("scanPct"), 3),
            "spanLotPrev": r2(sa), "spanLot": r2(sb),
            "expPctPrev": a.get("expPct"), "expPct": b.get("expPct"),
            "expLotPrev": r2(ea), "expLot": r2(eb),
            "totalPrev": r2(ta), "total": r2(tb), "totalChg": diff(ta, tb), "totalChgPct": pct(ta, tb),
            "ivPrev": a.get("atmIv"), "iv": b.get("atmIv"), "ivChg": diff(a.get("atmIv"), b.get("atmIv")),
        })
    return {"date": cur["date"], "prevDate": prev["date"],
            "created": cur["created"], "prevCreated": prev["created"], "rows": rows}


# ---------------------------------------------------------------- main build
def write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, separators=(",", ":")), encoding="utf-8")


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

    # newest snapshot by (date, i1<i2<..<s)
    def fkey(p):
        d, s = snapshot_from_name(p.name)
        return (d, SNAP_ORDER.get(s, 0))
    latest_file = max(files, key=fkey)

    new = 0
    latest = None
    for p in files:
        stamp = f"{p.stat().st_size}-{int(p.stat().st_mtime)}"
        if manifest.get(p.name) == stamp and p != latest_file:
            continue
        snap = parse_span(p)
        summ = summarise(snap)
        write_json(summaries_dir / f"{summ['date']}_{summ['snap']}.json", summ)
        manifest[p.name] = stamp
        new += 1
        print(f"parsed {p.name}: {len(snap['underlyings'])} underlyings")
        if p == latest_file:
            latest = snap
    if latest is None:
        latest = parse_span(latest_file)
    manifest_p.write_text(json.dumps(manifest, indent=1))

    # ---- trim the history window
    dropped = prune_history(summaries_dir, int(cfg.get("history_days", 25)))
    if dropped:
        print(f"history: dropped {dropped} snapshots older than the window")
    filled = add_exposure_to_history(summaries_dir, [] if mcx else [raw_dir, ROOT / "raw", ROOT], cfg)
    if filled:
        print(f"history: added exposure rates to {filled} snapshots")

    # ---- load all summaries, sorted oldest -> newest
    summaries = [json.loads(p.read_text()) for p in summaries_dir.glob("*.json")]
    summaries.sort(key=lambda s: snap_key(s["date"], s["snap"]))
    cur = summaries[-1]

    if api.exists():  # start clean, but keep the other exchange's folder (api/v1/mcx) when building NSE
        for p in api.iterdir():
            if not (p.name in EXCHANGES and p.is_dir()):
                shutil.rmtree(p) if p.is_dir() else p.unlink()
    api.mkdir(parents=True, exist_ok=True)

    # ---- calculator contracts (latest snapshot only)
    for sym, u in latest["underlyings"].items():
        write_json(api / "contracts" / f"{sym}.json", compact_contracts(u))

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
        lots = load_lots([raw_dir, ROOT / "raw", ROOT])
    write_json(api / "lots.json", lots)

    # ---- exposure: NSE's per-stock file, then config.json overrides on top (yours win). MCX: ELM from config.
    file_rates, exposure_file = ({}, None) if mcx else load_exposure([raw_dir, ROOT / "raw", ROOT])
    cfg["exposure_overrides_pct"] = {**file_rates, **cfg.get("exposure_overrides_pct", {})}

    # ---- history per underlying
    hist: dict[str, list] = {}
    for s in summaries:
        for sym, r in s["rows"].items():
            hist.setdefault(sym, []).append({"date": s["date"], "snap": s["snap"], **r})
    for sym, rows in hist.items():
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

    change_rows = []
    for sym, r in cur["rows"].items():
        change_rows.append({
            "sym": sym,
            "spot": r["spot"],
            "scanPct": r["scanPct"],
            "futScanPct": r.get("futScanPct"),
            "atmIv": r.get("atmIv"),
            "dPrevSnap": delta(r, prev_snap and prev_snap["rows"].get(sym)),
            "dPrevDay": delta(r, prev_day and prev_day["rows"].get(sym)),
            "dIntraday": delta(r, day_first and day_first["rows"].get(sym)),
            "dIvPrevDay": delta(r, prev_day and prev_day["rows"].get(sym), "atmIv"),
        })
    change_rows.sort(key=lambda x: -abs(x["dPrevDay"] or x["dPrevSnap"] or 0))
    ref = lambda s: s and {"date": s["date"], "snap": s["snap"]}
    changes = {"date": cur["date"], "snap": cur["snap"], "created": cur["created"],
               "prevSnap": ref(prev_snap), "prevDay": ref(prev_day), "dayFirst": ref(day_first),
               "rows": change_rows}
    write_json(api / "changes" / "latest.json", changes)

    # ---- begin of day vs previous begin of day (page + CSV)
    bod = bod_vs_bod(summaries, lots)
    if bod:
        write_json(api / "bod" / "latest.json", bod)

    # ---- meta / index
    index_set = set(cfg.get("index_underlyings", []))
    meta = {
        "exchange": exchange,
        "generatedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "latest": {"date": cur["date"], "snap": cur["snap"], "label": SNAP_LABEL.get(cur["snap"], cur["snap"]),
                   "created": cur["created"], "source": cur["source"]},
        "snapshots": [{"date": s["date"], "snap": s["snap"]} for s in summaries],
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
        "config": {k: cfg[k] for k in ("index_underlyings", "exposure_index_pct", "exposure_stock_pct",
                                         "exposure_overrides_pct") if k in cfg},
        "exposureFile": exposure_file,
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
    w.writerow(["sym", "type", "expiry", "strike", "price", "delta", "iv", "priceScan"] + [f"ra{i}" for i in range(1, 17)])
    for sym, u in sorted(latest["underlyings"].items()):
        for f in u["futures"]:
            w.writerow([sym, "FUT", f["pe"], "", f["p"], f["d"], "", f["ps"]] + f["ra"])
        for o in u["options"]:
            w.writerow([sym, "CE" if o["o"] == "C" else "PE", o["pe"], o["k"], o["p"], o["d"], o["v"], o["ps"]] + o["ra"])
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
