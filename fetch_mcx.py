"""
Download MCX Clearing's SPAN files and daily margin file into incoming/mcx/, for scripts/push_mcx.bat.

    python fetch_mcx.py              # new files from today's MCX pages
    python fetch_mcx.py --out raw    # somewhere else

MCX blocks downloads from cloud servers (GitHub Actions gets HTTP 403), so this runs on your own PC,
on your own connection. It reads the two MCX pages, finds the links to the SPAN zips
(MCXRPF-YYYYMMDD-HHMM-NN-I.zip) and the daily margin CSV (DailyMargin_*.csv), and downloads the ones
it doesn't have yet. A run makes 2 page requests plus one per new file.

If it says it found no links, MCX builds the page's file list in a way this script can't read. Then
send the link addresses of a SPAN zip and of the margin CSV (right-click Download -> Copy link address)
to whoever maintains this, so the script can be pointed at them; "mcx_pages" in config.local.json
can also list other pages to read links from. Until then, upload the files from a phone instead
(see incoming/mcx/README.md).
"""
from __future__ import annotations

import argparse
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date
from pathlib import Path

from span.config import load_config

ROOT = Path(__file__).resolve().parent
PAGES = [
    "https://www.mcxccl.com/risk-management/daily-span-risk-parameter-file",
    "https://www.mcxccl.com/risk-management/daily-margin",
]
WANT = re.compile(r"(mcxrpf[-_.]\d{8}[-_.]\d{4}[-_.]\d{1,2}[-_.]?[a-z]?\.(zip|spn)|dailymargin_\d{8}\d*\.csv)", re.IGNORECASE)
HREF = re.compile(r"""(?:href|data-href|data-url|url)\s*[=:]\s*["']([^"']+)["']""", re.IGNORECASE)
HEADERS = {"User-Agent": "span-margins/1.0 (personal use; https://github.com/018sachu/span-margins)"}


def get(url: str) -> bytes | None:
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=HEADERS), timeout=60) as r:
            return r.read()
    except urllib.error.HTTPError as e:
        print(f"{url}: HTTP {e.code}")
    except Exception as e:  # network errors, timeouts
        print(f"{url}: {e}")
    return None


def links_on(page: str) -> list[str]:
    html = get(page)
    if html is None:
        return []
    text = html.decode("utf-8", errors="ignore")
    found = []
    for href in HREF.findall(text):
        url = urllib.parse.urljoin(page, href.replace("&amp;", "&"))
        if WANT.search(urllib.parse.unquote(url)) and url not in found:
            found.append(url)
    return found


def name_of(url: str) -> str:
    m = WANT.search(urllib.parse.unquote(url))
    return m.group(1) if m else Path(urllib.parse.urlparse(url).path).name


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default=str(ROOT / "incoming" / "mcx"), help="folder to save into")
    a = ap.parse_args()
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    today = date.today().strftime("%Y%m%d")

    urls: list[str] = []
    for page in load_config().get("mcx_pages") or PAGES:
        urls += links_on(page)
        time.sleep(1)
    if not urls:
        print("No MCX download links found on the pages. See the note at the top of fetch_mcx.py.")
        return 1

    new = 0
    for url in urls:
        name = name_of(url)
        if today not in name.replace("-", "").replace("_", ""):
            continue  # only today's files
        dest = out / name
        if dest.exists():
            continue
        data = get(url)
        time.sleep(1)  # be polite to MCX
        if not data or len(data) < 1000 or data.lstrip()[:1] == b"<":
            print(f"{name}: not downloaded (missing, not published yet, or blocked)")
            continue
        dest.write_bytes(data)
        new += 1
        print(f"{name}: ok {len(data) / 1e6:.1f} MB")
    print(f"mcx: {new} new file(s) in {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
