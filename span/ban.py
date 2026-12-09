"""
F&O ban period: which stocks are in NSE's ban list, since when, and how the SPAN deltas of their contracts moved.

store/ban.json (written by fetch_nse.py and build.py, kept in git):
  lists:  {"2026-12-08": ["AMBUJACEM", ...], "2026-12-25": null}     null = no list (market holiday)
  deltas: {"2026-12-04": {"KAYNES": {"spot": 2747.29, "d": {"F|20261229": 1.0, "C|20261229|2750": 0.5232}}}}
          end-of-day SPAN deltas, only for the days and stocks the current ban list is compared with
"""
from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path

HEAD_RE = re.compile(r"Trade Date\s+(\d{1,2}-[A-Z]{3}-\d{4})", re.IGNORECASE)


def parse_ban_list(text: str) -> tuple[str, list[str]] | None:
    """NSE's fo_secban.csv -> (trade date, symbols). None if it isn't a ban list (e.g. an HTML error page)."""
    m = HEAD_RE.search(text[:300])
    if not m:
        return None
    day = datetime.strptime(m[1].title(), "%d-%b-%Y").date().isoformat()
    syms = [r[1].strip().upper() for r in (line.split(",") for line in text.splitlines()[1:])
            if len(r) >= 2 and r[0].strip().isdigit() and r[1].strip()]
    return day, sorted(set(syms))


def load_store(path: Path) -> dict:
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        d = {}
    # deltas saved before own deltas were used (no "delta": "own") are dropped, so the days are read again
    return {"lists": d.get("lists", {}), "deltas": d.get("deltas", {}) if d.get("delta") == "own" else {}}


def save_store(path: Path, store: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"delta": "own", **{k: dict(sorted(store[k].items())) for k in ("lists", "deltas")}},
                               separators=(",", ":")) + "\n", encoding="utf-8")


def current_bans(lists: dict, span_date: str) -> dict | None:
    """
    The newest ban list, with the two days each stock's deltas are compared with:
      base  last trading day before the ban started (its end-of-day file: the position the ban starts from)
      prev  last trading day before the latest SPAN file's date
    If the stock is in every list we have, the start isn't known: sinceKnown is False and base is None.
    """
    days = sorted(d for d, s in lists.items() if s is not None)
    if not days:
        return None
    cur = days[-1]
    prev = max((d for d in days if d < span_date), default=None)
    scrips = []
    for sym in lists[cur]:
        i = len(days) - 1
        while i > 0 and sym in lists[days[i - 1]]:
            i -= 1
        scrips.append({"sym": sym, "since": days[i], "sinceKnown": i > 0, "base": days[i - 1] if i > 0 else None,
                       "prev": prev})
    return {"tradeDate": cur, "scrips": scrips}


def needed(bans: dict | None) -> dict[str, set]:
    """{day: stocks} whose end-of-day deltas the current bans are compared with."""
    out: dict[str, set] = {}
    for s in (bans or {}).get("scrips", []):
        for d in (s["base"], s["prev"]):
            if d:
                out.setdefault(d, set()).add(s["sym"])
    return out


def missing(store: dict, bans: dict | None) -> dict[str, set]:
    return {d: m for d, syms in needed(bans).items() if (m := syms - set(store["deltas"].get(d, {})))}


def contract_key(kind: str, pe: str, k=None) -> str:
    """Same text as the site's banKey() in app.js: 2750 -> "2750", 292.5 -> "292.5"."""
    if kind == "F":
        return f"F|{pe}"
    k = round(float(k), 2)
    return f"{kind}|{pe}|{int(k) if k.is_integer() else k}"


def deltas_of(u: dict) -> dict:
    """One underlying of a parsed SPAN file -> its price and every contract's own delta."""
    return {"spot": round(u["spot"], 2) if u["spot"] else None,
            "d": {**{contract_key("F", f["pe"]): f.get("od", f["d"]) for f in u["futures"]},
                  **{contract_key(o["o"], o["pe"], o["k"]): o.get("od", o["d"]) for o in u["options"]}}}
