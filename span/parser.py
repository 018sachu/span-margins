"""
Parse a SPAN risk-parameter file (.spn XML, format 4.00) from NSE Clearing (NSCCL) or MCX Clearing (MCXCCL).

Works on a plain .spn file or on the .zip the clearing house publishes
(nsccl.YYYYMMDD.i1.zip ..., mcxrpf-YYYYMMDD-HHMM-NN-i.zip).
Uses streaming parsing, so the 50 MB files never sit in memory as one big tree.

Output (a plain dict, JSON-ready):

{
  "date": "2026-11-27",          # business date the parameters apply to
  "created": "202611262339",     # when NSE generated the file
  "snapshot": "i1",              # i1..i5 = begin-day / intraday, s = end of day
  "isSetl": 0,
  "underlyings": {
    "RELIANCE": {
      "spot": 1396.23,           # underlying price used by SPAN
      "priceScan": 198.26,       # price scan range (rupees per unit)
      "volScan": 0.10,
      "spreads": [ {"rate": 32.0, "legs": [{"pe": "20261229", "rs": "A", "i": 1.0}, ...]} ],
                                 # MCX names expiry ranges ("tiers") instead: {"sPe": "20261204", "ePe": "20270205", "rs", "i"}
      "som": 0.0,                # short option minimum per unit
      "futures": [ {"pe": "20261229", "p": 1401.2, "d": 1.0, "od": 1.0, "ps": 198.26, "ra": [16 floats]} ],
      "options": [ {"pe": "20261229", "o": "C", "k": 1400.0, "p": 31.5, "d": 0.52, "od": 0.49, "v": 0.24, "ps": 198.26, "ra": [16 floats]} ]
    d is the composite delta in <ra> (SPAN's scenario-weighted one, used for the margin's spread charges);
    od is the contract's own delta (its <d> element: what brokers and the F&O ban rules use).
                                 # options on futures (MCX) also carry "upe": the underlying future's expiry
    }
  }
}

Risk-array convention (standard SPAN): each value is the LOSS for one LONG unit in
that scenario. Positive = loss, negative = gain. A short position multiplies by -1.
"""
from __future__ import annotations

import io
import re
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path

SNAP_RE = re.compile(r"(\d{8})[._-]?(i0?[1-9]|s)\b", re.IGNORECASE)
# MCX: MCXRPF-20261130-0300-01-I.spn = 1st file of the day (begin of day), made at 03:00
MCX_RE = re.compile(r"mcxrpf[._-](\d{8})[._-]\d{4}[._-](\d{1,2})[._-]?([a-z]?)", re.IGNORECASE)


def snapshot_from_name(name: str) -> tuple[str | None, str | None]:
    """
    'nsccl.20261127.i1.zip' -> ('20261127', 'i1'); 'nsccl_20261127_i01.spn' -> ('20261127', 'i1');
    'MCXRPF-20261130-0300-01-I.spn' -> ('20261130', 'i1') (MCX numbers its files 01, 02, ... through the day).
    """
    m = MCX_RE.search(Path(name).name)
    if m:
        return m.group(1), "i" + str(int(m.group(2)))
    m = SNAP_RE.search(Path(name).name)
    if not m:
        return None, None
    snap = m.group(2).lower()
    if snap.startswith("i"):
        snap = "i" + str(int(snap[1:]))
    return m.group(1), snap


def _open(path: Path):
    """Return a binary file object for the .spn content (unzipping if needed)."""
    if path.suffix.lower() == ".zip":
        zf = zipfile.ZipFile(path)
        names = [n for n in zf.namelist() if n.lower().endswith(".spn")] or zf.namelist()
        return io.BufferedReader(zf.open(names[0])), names[0]
    return open(path, "rb"), path.name


def _f(el, tag, default=0.0):
    x = el.find(tag)
    if x is None or x.text is None or not x.text.strip():
        return default
    return float(x.text)


def _s(el, tag, default=""):
    x = el.find(tag)
    return x.text.strip() if x is not None and x.text else default


def _ra(el):
    ra = el.find("ra")
    if ra is None:
        return [0.0] * 16, 0.0
    vals = [float(a.text) for a in ra.findall("a")]
    return vals, _f(ra, "d", 0.0)


def _own_d(el, composite: float) -> float:
    """A contract's own delta: its <d> element (not the one inside <ra>); the composite one if it has none."""
    x = el.find("d")
    try:
        # all 6 decimals of the file: 0.000042 x 50,000 is +2 units, enough to change a net delta's sign (F&O ban)
        return round(float(x.text), 6) if x is not None and x.text and x.text.strip() else composite
    except ValueError:
        return composite


def parse_span(path: str | Path) -> dict:
    path = Path(path)
    fh, inner_name = _open(path)
    date, snap = snapshot_from_name(path.name)
    if not snap:
        date, snap = snapshot_from_name(inner_name)

    phy: dict[str, dict] = {}       # pfId -> {...}
    fut: dict[str, dict] = {}
    oop: dict[str, dict] = {}
    oof: dict[str, dict] = {}       # options on futures (MCX)
    cc_defs: list[dict] = []
    created = None
    pit_date = None
    is_setl = 0

    with fh:
        ctx = ET.iterparse(fh, events=("end",))
        for _, el in ctx:
            tag = el.tag
            if tag == "created" and created is None:
                created = (el.text or "").strip()
            elif tag == "pointInTime":
                pass
            elif tag == "date" and pit_date is None:
                pit_date = (el.text or "").strip()
            elif tag == "isSetl":
                is_setl = int((el.text or "0").strip() or 0)

            elif tag == "phyPf":
                p = el.find("phy")
                sr = p.find("scanRate") if p is not None else None
                phy[_s(el, "pfId")] = {
                    "code": _s(el, "pfCode"),
                    "spot": _f(p, "p") if p is not None else 0.0,
                    "priceScan": _f(sr, "priceScan") if sr is not None else 0.0,
                    "volScan": _f(sr, "volScan") if sr is not None else 0.0,
                }
                el.clear()

            elif tag == "futPf":
                rows = []
                for c in el.findall("fut"):
                    ra, d = _ra(c)
                    sr = c.find("scanRate")
                    rows.append({
                        "cId": _s(c, "cId"),
                        "pe": _s(c, "pe"),
                        "p": _f(c, "p"),
                        "d": d,
                        "od": _own_d(c, d),
                        "ps": _f(sr, "priceScan") if sr is not None else 0.0,
                        "ra": ra,
                    })
                fut[_s(el, "pfId")] = {"code": _s(el, "pfCode"), "rows": rows}
                el.clear()

            elif tag in ("oopPf", "oofPf"):
                rows = []
                und = el.find("undPf")
                und_pf = _s(und, "pfId") if und is not None else ""
                for series in el.findall("series"):
                    pe = _s(series, "pe")
                    uc = series.find("undC")
                    und_c = (und_pf, _s(uc, "cId")) if uc is not None else None
                    sr = series.find("scanRate")
                    ps = _f(sr, "priceScan") if sr is not None else 0.0
                    for o in series.findall("opt"):
                        ra, d = _ra(o)
                        rows.append({
                            "pe": pe,
                            "o": _s(o, "o"),
                            "k": _f(o, "k"),
                            "p": _f(o, "p"),
                            "d": d,
                            "od": _own_d(o, d),
                            "v": _f(o, "v"),
                            "ps": ps,
                            "ra": ra,
                            **({"_und": und_c} if tag == "oofPf" and und_c else {}),
                        })
                (oop if tag == "oopPf" else oof)[_s(el, "pfId")] = {"code": _s(el, "pfCode"), "rows": rows}
                el.clear()

            elif tag == "ccDef":
                links = [(_s(l, "pfType"), _s(l, "pfId")) for l in el.findall("pfLink")]
                tiers = {}
                it = el.find("intraTiers")
                for tr in (it.findall("tier") if it is not None else []):
                    if _s(tr, "sPe") and _s(tr, "ePe"):
                        tiers[_s(tr, "tn")] = (_s(tr, "sPe"), _s(tr, "ePe"))
                spreads = []
                for ds in el.findall("dSpread"):
                    rate_el = ds.find("rate")
                    legs = [{"pe": _s(l, "pe"), "rs": _s(l, "rs"), "i": _f(l, "i", 1.0)}
                            for l in ds.findall("pLeg")]
                    for l in ds.findall("tLeg"):  # MCX: a leg is an expiry range ("tier")
                        if _s(l, "cc", cc := _s(el, "cc")) != cc or _s(l, "tn") not in tiers:
                            legs = []  # another commodity's tier, or an unknown one: not supported, skip
                            break
                        s_pe, e_pe = tiers[_s(l, "tn")]
                        legs.append({"sPe": s_pe, "ePe": e_pe, "rs": _s(l, "rs"), "i": _f(l, "i", 1.0)})
                    if legs:
                        spreads.append({"rate": _f(rate_el, "val") if rate_el is not None else 0.0,
                                        "legs": legs})
                som = 0.0
                st = el.find("somTiers")
                if st is not None:
                    v = st.find("tier/rate/val")
                    if v is not None and v.text:
                        som = float(v.text)
                cc_defs.append({"cc": _s(el, "cc"), "links": links, "spreads": spreads, "som": som})
                el.clear()

    # options on futures: record which future each option series is on ("upe")
    fut_pe = {(pf_id, r["cId"]): r["pe"] for pf_id, f in fut.items() for r in f["rows"]}
    for f in oof.values():
        for r in f["rows"]:
            r["upe"] = fut_pe.get(r.pop("_und", None), r["pe"])
    for f in fut.values():
        for r in f["rows"]:
            r.pop("cId", None)

    unders = {}
    for cd in cc_defs:
        u = {"spot": 0.0, "priceScan": 0.0, "volScan": 0.0,
             "spreads": cd["spreads"], "som": cd["som"], "futures": [], "options": []}
        for pf_type, pf_id in cd["links"]:
            if pf_type == "PHY" and pf_id in phy:
                u.update({k: phy[pf_id][k] for k in ("spot", "priceScan", "volScan")})
            elif pf_type == "FUT" and pf_id in fut:
                u["futures"].extend(fut[pf_id]["rows"])
            elif pf_type == "OOP" and pf_id in oop:
                u["options"].extend(oop[pf_id]["rows"])
            elif pf_type == "OOF" and pf_id in oof:
                u["options"].extend(oof[pf_id]["rows"])
        if not u["futures"] and not u["options"]:
            continue
        # NSE ships dummy "...NSETEST" portfolios; skip them
        if cd["cc"].endswith("NSETEST"):
            continue
        u["futures"].sort(key=lambda r: r["pe"])
        u["options"].sort(key=lambda r: (r["pe"], r["k"], r["o"]))
        # MCX files carry <d>0</d> for every contract (no own delta): use the composite one instead
        for rows in (u["futures"], u["options"]):
            if rows and not any(r["od"] for r in rows) and any(r["d"] for r in rows):
                for r in rows:
                    r["od"] = r["d"]
        unders[cd["cc"]] = u

    pd = pit_date or date or ""
    return {
        "date": f"{pd[:4]}-{pd[4:6]}-{pd[6:8]}" if len(pd) == 8 else pd,
        "created": created,
        "snapshot": snap or "?",
        "isSetl": is_setl,
        "source": path.name,
        "underlyings": unders,
    }


if __name__ == "__main__":
    import json
    import sys
    import time

    t = time.time()
    snap = parse_span(sys.argv[1])
    u = snap["underlyings"]
    print(f"{snap['date']} {snap['snapshot']} created {snap['created']}: "
          f"{len(u)} underlyings, {sum(len(x['futures']) for x in u.values())} futures, "
          f"{sum(len(x['options']) for x in u.values())} options in {time.time() - t:.1f}s")
    if len(sys.argv) > 2:
        name = sys.argv[2]
        x = dict(u[name])
        x["options"] = x["options"][:3]
        print(json.dumps(x, indent=1)[:3000])
