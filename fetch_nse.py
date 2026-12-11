"""
Download NSE Clearing SPAN files (and the F&O lot-size list) into raw/.

    python fetch_nse.py                    # today's files that are out so far
    python fetch_nse.py --date 2026-11-27  # one day
    python fetch_nse.py --from 2026-11-01 --to 2026-11-27
    python fetch_nse.py --latest           # today, or the last trading day if none are out yet
    python fetch_nse.py --backfill         # every SPAN file of the earlier days in the history window
                                           # (history_days in config.json, default 25); skips days already saved
    python fetch_nse.py --lots             # also get lot sizes (contract files + fo_mktlots.csv),
                                           # exposure rates (ael_DDMMYYYY.csv) and corporate actions
                                           # (bcDDMMYYYY.csv from NSE's daily PR zip), and the F&O ban lists

Files that already exist are skipped, so it is safe to run every 30 minutes
(Windows Task Scheduler or cron), followed by `python build.py`.

NOTE: NSE changes its archive addresses from time to time and rejects requests that
don't look like a browser. If downloads start failing, open the NSE "All Reports"
page in a browser, copy the link of one SPAN zip, and update URL_TEMPLATE below.
"""
from __future__ import annotations

import argparse
import json
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path

from span import ban
from span.config import load_config, raw_dir as configured_raw_dir

ROOT = Path(__file__).resolve().parent
# NSE now serves its archives from nseindia.in (nseindia.com redirects there); both are tried.
HOSTS = ["https://nsearchives.nseindia.in", "https://nsearchives.nseindia.com"]
SPAN_PATH = "/archives/nsccl/span/nsccl.{ymd}.{snap}.zip"
LOTS_PATH = "/content/fo/fo_mktlots.csv"
# Daily contract files with exact lot size per expiry ("F&O-MII - Contract File" on All Reports).
CONTRACT_PATHS = {
    "NSE_FO_contract_{dmy}.csv.gz": "/content/fo/NSE_FO_contract_{dmy}.csv.gz",                 # NSE contracts
    "NSE_FO_contract_interop_{dmy}.csv.gz": "/content/fo/interop/NSE_FO_contract_{dmy}.csv.gz",  # NSE + BSE
}
# Daily exposure (ELM) rates per stock, incl. additional ELM ("Exposure Limit File" on All Reports).
EXPOSURE_PATH = "/archives/exp_lim/ael_{dmy}.csv"
SNAPS = ["i1", "i2", "i3", "i4", "i5", "s"]
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/130.0 Safari/537.36",
    "Accept": "*/*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.nseindia.com/all-reports-derivatives",
}


def raw_dir() -> Path:
    return configured_raw_dir(create=True)


def get_any(path: str, dest: Path, timeout: int = 60) -> str:
    """Try each NSE host in turn; return the first success or the last error."""
    status = ""
    for host in HOSTS:
        status = get(host + path, dest, timeout)
        if status.startswith("ok"):
            return status
    return status


def get(url: str, dest: Path, timeout: int = 60) -> str:
    req = urllib.request.Request(url, headers=HEADERS)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = r.read()
    except urllib.error.HTTPError as e:
        return f"HTTP {e.code}"
    except Exception as e:  # network errors, timeouts
        return f"error: {e}"
    if len(data) < 1000 or (dest.suffix == ".zip" and data[:2] != b"PK") \
            or (dest.suffix == ".gz" and data[:2] != b"\x1f\x8b") \
            or (dest.suffix == ".csv" and data.lstrip()[:1] == b"<"):  # an HTML error page
        return "not a zip (not published yet, or blocked)"
    tmp = dest.with_suffix(dest.suffix + ".part")
    tmp.write_bytes(data)
    tmp.replace(dest)
    return f"ok {len(data) / 1e6:.1f} MB"


def fetch_day(d: date, out: Path) -> None:
    if d.weekday() >= 5:
        return
    ymd = d.strftime("%Y%m%d")
    for snap in SNAPS:
        dest = out / f"nsccl.{ymd}.{snap}.zip"
        if dest.exists():
            continue
        status = get_any(SPAN_PATH.format(ymd=ymd, snap=snap), dest)
        print(f"{dest.name}: {status}")
        time.sleep(1)  # be polite to NSE


SUMMARIES = ROOT / "store" / "summaries"
# Files NSE answered 404 for on an earlier day (it skipped that update), so backfill doesn't ask again
# every run. Kept with the raw-file cache; losing it only costs a few extra requests.
MISSES = ROOT / "store" / "fetch_misses.json"


# Earlier days are only filled in for the history, so they get a short wait. NSE often doesn't answer at all
# for a file it doesn't have (it times out instead of saying 404), and every run would wait for it again.
OLD_FILE_TIMEOUT = 20


def holidays() -> set[str]:
    """Market holidays (ISO dates) as the saved F&O ban lists record them: NSE has no ban list for them.
    No SPAN or PR file exists on those days, so there's nothing to ask NSE for."""
    try:
        return {d for d, v in ban.load_store(BAN_STORE)["lists"].items() if v is None}
    except Exception:
        return set()


def no_answer(status: str) -> bool:
    """NSE didn't answer (timeout, connection error), as opposed to answering 404 or a wrong file."""
    return status.startswith("error:")


def latest_span_day(out: Path) -> date | None:
    """Newest date with a SPAN file downloaded or in the saved history."""
    days = {p.name.split(".")[1] for p in out.glob("nsccl.*") if p.name.split(".")[1].isdigit()}
    days |= {p.stem.split("_")[0].replace("-", "") for p in SUMMARIES.glob("*.json")}
    return datetime.strptime(max(days), "%Y%m%d").date() if days else None


def backfill(days: int, out: Path, before: date) -> None:
    """
    Every SPAN file of the day (begin of day, intraday updates, end of day) for the `days` trading days
    before `before`. A file is skipped if it's already downloaded, already in the saved history
    (store/summaries), or NSE said earlier that it doesn't exist, so a normal run makes no requests;
    it only fills gaps. Holidays have no files, so they don't count towards `days` and aren't asked for.
    If NSE doesn't answer at all, the rest waits for the next run instead of timing out file after file.
    """
    try:
        misses = set(json.loads(MISSES.read_text()))
    except (OSError, ValueError):
        misses = set()
    closed = holidays()
    d, found, weekdays, got, stop = before - timedelta(days=1), 0, 0, 0, False
    while found < days and weekdays < days * 2 and not stop:
        if d.weekday() < 5 and d.isoformat() not in closed:
            weekdays += 1
            ymd, iso = d.strftime("%Y%m%d"), d.isoformat()
            have = lambda snap: ((SUMMARIES / f"{iso}_{snap}.json").exists()
                                 or any(out.glob(f"nsccl.{ymd}.{snap}.*")))
            for snap in SNAPS:
                name = f"nsccl.{ymd}.{snap}.zip"
                if have(snap) or name in misses:
                    continue
                status = get_any(SPAN_PATH.format(ymd=ymd, snap=snap), out / name, OLD_FILE_TIMEOUT)
                print(f"{name}: {status}")
                if no_answer(status):
                    print("backfill: NSE isn't answering, so the earlier days wait for the next run")
                    stop = True
                    break
                time.sleep(1)  # be polite to NSE
                if status.startswith("ok"):
                    got += 1
                    fetch_exposure_day(d, out)  # that day's exposure rates, for the history
                elif status == "HTTP 404" and any(have(s) for s in SNAPS):
                    misses.add(name)  # NSE has other files for this day, so this one was never published
            if any(have(s) for s in SNAPS):
                found += 1
        d -= timedelta(days=1)
    cutoff = (before - timedelta(days=days * 2 + 14)).strftime("%Y%m%d")
    misses = sorted(m for m in misses if m.split(".")[1] >= cutoff)
    MISSES.parent.mkdir(parents=True, exist_ok=True)
    MISSES.write_text(json.dumps(misses, indent=1))
    print(f"backfill: {found} earlier trading days available, {got} files downloaded")


# NSE's daily "PR" zip (Daily Report, published in the evening). We keep only bcDDMMYYYY.csv from it:
# corporate actions (bonus, split, dividend...) with their ex-dates, current and upcoming.
PR_PATH = "/archives/equities/bhavcopy/pr/PR{dmy6}.zip"
CORP_ACTIONS = ROOT / "store" / "corporate_actions.json"


def fetch_corp_actions(out: Path, weekdays: int, today: date | None = None) -> None:
    """bcDDMMYYYY.csv for the last `weekdays` weekdays, skipping days already downloaded or already
    merged into store/corporate_actions.json (so normally it's one small request a day, in the evening)."""
    import zipfile
    try:
        done = set(json.loads(CORP_ACTIONS.read_text())["files"])
    except Exception:
        done = set()
    today = today or date.today()
    closed = holidays()
    d, n = today, 0
    while n < weekdays:
        if d.weekday() < 5 and d.isoformat() not in closed:
            n += 1
            name = f"bc{d.strftime('%d%m%Y')}.csv"
            if not (out / name).exists() and d.isoformat() not in done:
                tmp = out / f"PR{d.strftime('%d%m%y')}.zip"
                st = get_any(PR_PATH.format(dmy6=d.strftime("%d%m%y")), tmp,
                             60 if d == today else OLD_FILE_TIMEOUT)
                if st.startswith("ok"):
                    try:
                        with zipfile.ZipFile(tmp) as z:
                            member = next((m for m in z.namelist() if m.lower() == name.lower()), None)
                            if member:
                                (out / name).write_bytes(z.read(member))
                        st = "ok" if member else "no bc file inside"
                    except zipfile.BadZipFile:
                        st = "bad zip"
                    tmp.unlink(missing_ok=True)
                print(f"{name} (from PR zip): {st}")
                if no_answer(st) and d < today:
                    print("corporate actions: NSE isn't answering, so the earlier days wait for the next run")
                    return
                time.sleep(1)
        d -= timedelta(days=1)


def fetch_exposure_day(d: date, out: Path) -> bool:
    """The exposure file for exactly day d, if NSE has it. True if it's available."""
    dest = out / f"ael_{d.strftime('%d%m%Y')}.csv"
    if dest.exists():
        return True
    st = get_any(EXPOSURE_PATH.format(dmy=d.strftime("%d%m%Y")), dest)
    print(f"{dest.name}: {st}")
    return st.startswith("ok")


# Contract-wise ELM ("F&O-Contract wise ELM file" on All Reports): the ELM % of every futures and options contract
CONTRACT_ELM_PATH = "/content/fo/F_AEL_OPT_CONTRACTS_{dmy}.csv.gz"


def fetch_contract_elm(d: date, out: Path) -> None:
    """Newest contract-wise ELM file: try day d, then step back over weekends/holidays."""
    for _ in range(7):
        dest = out / f"F_AEL_OPT_CONTRACTS_{d.strftime('%d%m%Y')}.csv.gz"
        if dest.exists():
            return
        if d.weekday() < 5:
            st = get_any(CONTRACT_ELM_PATH.format(dmy=d.strftime("%d%m%Y")), dest)
            print(f"{dest.name}: {st}")
            if st.startswith("ok"):
                return
        d -= timedelta(days=1)


def fetch_exposure(d: date, out: Path) -> None:
    """Newest exposure file: try day d, then step back over weekends/holidays."""
    for _ in range(7):
        dest = out / f"ael_{d.strftime('%d%m%Y')}.csv"
        if dest.exists():
            return
        if d.weekday() < 5:
            st = get_any(EXPOSURE_PATH.format(dmy=d.strftime("%d%m%Y")), dest)
            print(f"{dest.name}: {st}")
            if st.startswith("ok"):
                return
        d -= timedelta(days=1)


# F&O ban list (stocks above 95% of the market-wide limit). The undated file is the newest list: the next
# trading day's once it's out in the evening. The dated ones stay in the archive.
BAN_LATEST_PATH = "/content/fo/fo_secban.csv"
BAN_PATH = "/archives/fo/sec_ban/fo_secban_{dmy}.csv"
BAN_STORE = ROOT / "store" / "ban.json"


def get_ban_list(path: str) -> tuple[str, list[str]] | int | None:
    """(trade date, symbols); 404 if NSE has no such file; None if it couldn't be read (try again next run)."""
    res = None
    for host in HOSTS:
        try:
            with urllib.request.urlopen(urllib.request.Request(host + path, headers=HEADERS), timeout=60) as r:
                got = ban.parse_ban_list(r.read().decode("utf-8", "replace"))
            if got:
                return got
        except urllib.error.HTTPError as e:
            res = 404 if e.code == 404 else res
        except Exception:  # network errors, timeouts
            pass
    return res


def fetch_bans(days: int, out: Path, today: date | None = None) -> None:
    """Ban lists of the last `days` weekdays (only the ones not saved yet) into store/ban.json, then the
    end-of-day SPAN files whose deltas the banned stocks are compared with, if build.py hasn't saved them."""
    today = today or date.today()
    store = ban.load_store(BAN_STORE)
    lists = store["lists"]
    got = get_ban_list(BAN_LATEST_PATH)
    if isinstance(got, tuple):
        lists[got[0]] = got[1]
    d, n = today, 0
    while n < days:
        if d.weekday() < 5:
            n += 1
            iso = d.isoformat()
            if iso not in lists:
                got = get_ban_list(BAN_PATH.format(dmy=d.strftime("%d%m%Y")))
                if isinstance(got, tuple) and got[0] == iso:
                    lists[iso] = got[1]
                elif got == 404 and d < today:
                    lists[iso] = None  # holiday
                time.sleep(0.5)
        oldest = d.isoformat()
        d -= timedelta(days=1)
    store["lists"] = {k: v for k, v in lists.items() if k >= oldest}
    ban.save_store(BAN_STORE, store)
    latest = latest_span_day(out)
    bans = ban.current_bans(store["lists"], latest.isoformat()) if latest else None
    if bans:
        print(f"F&O ban list for {bans['tradeDate']}: {', '.join(s['sym'] for s in bans['scrips']) or 'none'}")
    for day in sorted(ban.missing(store, bans)):
        dest = out / f"nsccl.{day.replace('-', '')}.s.zip"
        if not any(out.glob(f"nsccl.{day.replace('-', '')}.s.*")):
            print(f"{dest.name} (deltas for the ban page): "
                  f"{get_any(SPAN_PATH.format(ymd=day.replace('-', ''), snap='s'), dest)}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--date")
    ap.add_argument("--from", dest="start")
    ap.add_argument("--to", dest="end")
    ap.add_argument("--latest", action="store_true",
                    help="today's files, or the last trading day's if none are out yet")
    ap.add_argument("--lots", action="store_true",
                    help="also download lot sizes (contract files, fo_mktlots.csv) and exposure rates (ael_*.csv)")
    ap.add_argument("--backfill", action="store_true",
                    help="also fill in every SPAN file of earlier days (history_days in config.json)")
    a = ap.parse_args()
    out = raw_dir()
    p = lambda s: datetime.strptime(s, "%Y-%m-%d").date()

    if a.start:
        d, end = p(a.start), p(a.end) if a.end else date.today()
        while d <= end:
            fetch_day(d, out)
            d += timedelta(days=1)
    elif a.latest:
        # today, or the last trading day before it (weekends, holidays, before the first file is out)
        d = date.today()
        for _ in range(7):
            fetch_day(d, out)
            if any(out.glob(f"nsccl.{d.strftime('%Y%m%d')}.*.zip")):
                break
            d -= timedelta(days=1)
    else:
        fetch_day(p(a.date) if a.date else date.today(), out)

    if a.backfill:
        # History keeps `history_days` trading days including the latest one, so fetch one fewer before
        # the latest day that has SPAN files (today once its first file is out; otherwise the last trading day).
        backfill(int(load_config().get("history_days", 25)) - 1, out, latest_span_day(out) or date.today())

    if a.backfill:
        # corporate actions for the whole history window (later runs skip days already saved)
        fetch_corp_actions(out, int(load_config().get("history_days", 25) * 1.5))
    elif a.lots:
        fetch_corp_actions(out, 5)

    if a.lots:
        fetch_bans(int(load_config().get("history_days", 25)), out)
        fetch_exposure(p(a.date) if a.date else date.today(), out)
        fetch_contract_elm(p(a.date) if a.date else date.today(), out)
        print("fo_mktlots.csv:", get_any(LOTS_PATH, out / "fo_mktlots.csv"))
        # newest contract files: try today, then step back over weekends/holidays
        d = p(a.date) if a.date else date.today()
        for _ in range(7):
            dmy = d.strftime("%d%m%Y")
            got = False
            for name, path in CONTRACT_PATHS.items():
                dest = out / name.format(dmy=dmy)
                if dest.exists():
                    got = True
                    continue
                st = get_any(path.format(dmy=dmy), dest)
                print(f"{dest.name}: {st}")
                got = got or st.startswith("ok")
            if got:
                break
            d -= timedelta(days=1)


if __name__ == "__main__":
    main()
