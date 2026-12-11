"""
MCX file uploader: copies MCX Clearing files you download in your browser to the private GitHub repo
018sachu/span-margins-inputs, which updates https://span-margins.pages.dev a few minutes later.

    python mcx_upload.py setup       one time: makes this PC's upload key and prints the public half
    python mcx_upload.py once        upload any new MCX files now (shows what it did)
    python mcx_upload.py install     run "once" every 5 minutes in the background (Windows Task Scheduler;
                                     on Ubuntu/Linux, the user's crontab)
    python mcx_upload.py uninstall   stop the background task
    python mcx_upload.py status      show settings, the last uploads and the log
    python mcx_upload.py download    download new MCX files now, then upload them (normally automatic)

MCX refuses plain automated requests (HTTP 403), even from a home connection. Two ways round that:
  - download MCX's files in your browser; this script uploads them from Downloads ("auto_download": false), or
  - "auto_download": true with "use_browser": true: the script opens Microsoft Edge in the background itself
    (needs "pip install playwright"; "browser": "msedge" or "chrome") and loads MCX's pages the way you would.
    MCX may still refuse it. When on, it downloads every
15 minutes on weekdays: new SPAN zips from mcxccl.com's Daily Span Risk Parameter File page, and the Daily Margin
table as the same CSV the page's "CSV" button saves.
After the PC has been off (power cut, holiday) it catches up: the Daily Margin files of the last "catchup_days"
weekdays (default 22, about a month), and any of those days' SPAN zips MCX still lists on its page.

Uploads go to the "repo" and "folder" in config.json: by default span-margins-inputs, folder mcx. To upload straight
into the website's own repo instead, set "repo": "git@github.com:018sachu/span-margins.git" and
"folder": "inputs/mcx" (the deploy key then goes on span-margins).

Picked up from your Downloads folder (change "watch" in %USERPROFILE%\\.mcx_uploader\\config.json):
    mcxrpf-YYYYMMDD-HHMM-NN-i.zip / -e.zip   MCX SPAN risk-parameter files
    DailyMargin_YYYYMMDDhhmmss.csv           MCX daily margin file
    BhavCopyDateWise_DDMMYYYY.csv            MCX bhavcopy (closing prices)
Only files from the last 45 days, each uploaded once.

NSE backup: the website downloads NSE (NFO) SPAN files in the cloud by itself. About once an hour this PC checks
the last 10 weekdays for NSE files the website still hasn't got 3 working hours after NSE published them, and
uploads its own copy (with that day's exposure file) to "nse_folder" (default inputs/nse). While the cloud works it
uploads nothing. Turn it off with "nse_backup": false in config.json.
NSE files downloaded by hand into the watched folder (nsccl.YYYYMMDD.*.zip, ael_DDMMYYYY.csv) are uploaded too, but only
the SPAN files the website hasn't got (it checks first), with that day's ael_ file. "nse_manual": false turns it off. Files still downloading are left for the next run.

Needs only Python 3.9+ and Git for Windows (on Ubuntu: python3, git and cron, usually there already). The key it makes is a GitHub "deploy key": the repo owner adds it to
span-margins-inputs with write access, and it works for that one repo only. No GitHub account or password needed.
"""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
import zipfile
from pathlib import Path

REPO_SSH = "git@github.com:018sachu/span-margins-inputs.git"
# GitHub's published SSH host key (api.github.com/meta), pinned so the uploader only ever talks to GitHub
GITHUB_HOST_KEY = "github.com ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"
TASK_NAME = "MCX upload to span-margins"

IS_WIN = os.name == "nt"
PC_NAME = os.environ.get("COMPUTERNAME") or socket.gethostname() or "pc"
HOME = Path(os.environ.get("USERPROFILE") or Path.home()) / ".mcx_uploader"
KEY = HOME / "deploy_key"
KNOWN_HOSTS = HOME / "known_hosts"
CONFIG = HOME / "config.json"
STATE = HOME / "uploaded.json"
LOG = HOME / "upload.log"
CLONE = HOME / "repo"
FETCHED = HOME / "downloads"  # files this script downloaded from MCX itself

MCX = "https://www.mcxccl.com"
SPAN_PAGE = MCX + "/risk-management/daily-span-risk-parameter-file"
MARGIN_API = MCX + "/DailyMargin/GetDailyMargin"  # what the Daily Margin page's "Show" button reads
SPAN_LINK_RE = re.compile(r"""href=["']([^"']*?(mcxrpf-(\d{8})-\d{4}-\d{2}-[ie]\.zip))["']""", re.IGNORECASE)
# say who we are; MCX can see it's this uploader on a member of the public's own connection
UA = "span-margins MCX uploader (personal use; github.com/018sachu/span-margins)"

NAME_RE = re.compile(r"^(mcxrpf-(\d{8})-\d{4}-\d{2}-[ie]\.zip|dailymargin_(\d{8})\d{6}\.csv"
                     r"|nsccl\.(\d{8})\.(?:i[1-5]|s)\.zip|ael_(\d{2})(\d{2})(\d{4})\.csv"
                     r"|bhavcopydatewise_(\d{2})(\d{2})(\d{4})\.csv)$", re.IGNORECASE)

# NSE backup: the website gets NSE files from the cloud by itself; this PC steps in only for files the cloud missed
NSE_HOSTS = ["https://nsearchives.nseindia.in", "https://nsearchives.nseindia.com"]
NSE_SPAN = "/archives/nsccl/span/nsccl.{ymd}.{snap}.zip"
NSE_AEL = "/archives/exp_lim/ael_{dmy}.csv"
NSE_SNAPS = ["i1", "i2", "i3", "i4", "i5", "s"]
NSE_HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                             "Chrome/130.0 Safari/537.36",
               "Accept": "*/*", "Accept-Language": "en-US,en;q=0.9",
               "Referer": "https://www.nseindia.com/all-reports-derivatives"}
SITE = "https://span-margins.pages.dev"  # the website: its history says which NSE files it already has
NSE_PENDING = HOME / "nse_pending"  # published by NSE, not on the website yet: waiting to see if the cloud gets it
CLOUD_HOURS = (7.5, 19.5)  # the website's own NSE downloads run on weekdays between these hours (IST)


def file_day(name: str) -> str | None:
    """YYYYMMDD of an uploadable file name, or None if it isn't one."""
    m = NAME_RE.match(name)
    if not m:
        return None
    if m.group(5):  # ael_DDMMYYYY.csv
        return m.group(7) + m.group(6) + m.group(5)
    if m.group(8):  # BhavCopyDateWise_DDMMYYYY.csv
        return m.group(10) + m.group(9) + m.group(8)
    return m.group(2) or m.group(3) or m.group(4)


def target_folder(cfg: dict, name: str) -> str:
    """Repo folder for a file: NSE files go to nse_folder, MCX files to folder."""
    if name.lower().startswith(("nsccl.", "ael_")):
        return str(cfg.get("nse_folder") or "inputs/nse").strip("/")
    return str(cfg.get("folder") or "mcx").strip("/")
MAX_AGE_DAYS = 45  # uploads files up to this old (covers the catch-up window)
MAX_BYTES = 80 * 1024 * 1024


def log(msg: str) -> None:
    line = f"{dt.datetime.now():%Y-%m-%d %H:%M:%S}  {msg}"
    print(line)
    HOME.mkdir(parents=True, exist_ok=True)
    with open(LOG, "a", encoding="utf-8") as fh:
        fh.write(line + "\n")
    if LOG.stat().st_size > 2_000_000:  # keep the log small
        LOG.write_text("\n".join(LOG.read_text(encoding="utf-8").splitlines()[-2000:]) + "\n", encoding="utf-8")


def git_exe() -> str:
    for c in (shutil.which("git"), r"C:\Program Files\Git\cmd\git.exe", r"C:\Program Files (x86)\Git\cmd\git.exe"):
        if c and Path(c).exists():
            return c
    sys.exit("Git for Windows isn't installed. Get it from https://git-scm.com/download/win, then run this again."
             if IS_WIN else "Git isn't installed. Run:  sudo apt install git   then run this again.")


def ssh_exe() -> str:
    for c in (r"C:\Program Files\Git\usr\bin\ssh.exe", shutil.which("ssh")):
        if c and Path(c).exists():
            return c
    return "ssh"


def git(*args: str, cwd: Path | None = None, check: bool = True) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["GIT_SSH_COMMAND"] = (f'"{ssh_exe()}" -i "{KEY}" -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes '
                              f'-o UserKnownHostsFile="{KNOWN_HOSTS}" -o BatchMode=yes')
    env["GIT_TERMINAL_PROMPT"] = "0"
    # Git for Windows asks "Unlink of file ... failed. Should I try again? (y/n)" when a file is locked (antivirus
    # scanning a new folder, say) and waits for an answer nobody sees: answer "no" and never read the keyboard
    env["GIT_ASK_YESNO"] = "false"
    try:
        p = subprocess.run([git_exe(), *args], cwd=cwd, env=env, capture_output=True, text=True,
                           stdin=subprocess.DEVNULL, timeout=600,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"git {args[0]} took more than 10 minutes and was stopped: check the internet connection, "
                           "then run this again") from None
    if check and p.returncode:
        raise RuntimeError(f"git {' '.join(args)} failed: {(p.stderr or p.stdout).strip()[-400:]}")
    return p


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def downloads_dir() -> Path:
    """The browser's download folder: Downloads, or on Linux its local name (e.g. Téléchargements) from xdg-user-dir."""
    if not IS_WIN and shutil.which("xdg-user-dir"):
        try:
            d = subprocess.run(["xdg-user-dir", "DOWNLOAD"], capture_output=True, text=True, timeout=10).stdout.strip()
            if d and d != str(Path.home()) and Path(d).is_dir():
                return Path(d)
        except (OSError, subprocess.SubprocessError):
            pass
    return Path(os.environ.get("USERPROFILE") or Path.home()) / "Downloads"


def config() -> dict:
    cfg = {"watch": str(downloads_dir()), "repo": REPO_SSH,
           "folder": "mcx", "auto_download": False, "download_every_min": 15, "catchup_days": 22,
           "nse_backup": True, "nse_folder": "inputs/nse", "nse_every_min": 60, "nse_backup_days": 10,
           "nse_grace_hours": 3}
    cfg.update(load_json(CONFIG, {}))
    return cfg


# ------------------------------------------------------------------ commands
def cmd_setup() -> None:
    HOME.mkdir(parents=True, exist_ok=True)
    git_exe()
    KNOWN_HOSTS.write_text(GITHUB_HOST_KEY + "\n", encoding="utf-8")
    if not CONFIG.exists():
        CONFIG.write_text(json.dumps(config(), indent=2), encoding="utf-8")
    if not KEY.exists():
        keygen = shutil.which("ssh-keygen") or r"C:\Program Files\Git\usr\bin\ssh-keygen.exe"
        if not IS_WIN and not shutil.which("ssh-keygen"):
            sys.exit("ssh-keygen isn't installed. Run:  sudo apt install openssh-client   then run this again.")
        subprocess.run([keygen, "-t", "ed25519", "-N", "", "-C", f"mcx-uploader {PC_NAME}",
                        "-f", str(KEY)], check=True, capture_output=True)
    print("\nSetup done. Send this ONE line (the public key; it's safe to share) to the repo owner:\n")
    print(KEY.with_suffix(".pub").read_text().strip())
    repo_name = config()["repo"].rsplit("/", 1)[-1].removesuffix(".git")
    print(f"\nThey add it in GitHub: {repo_name} > Settings > Deploy keys > Add deploy key,")
    print(f"tick 'Allow write access'. Then run:  {'python' if IS_WIN else 'python3'} {Path(__file__).resolve()} once")
    print(f"\nWatching: {config()['watch']}  (change it in {CONFIG})")


# ------------------------------------------------------------------ downloading from MCX
def http_get(url: str, accept: str = "*/*", ajax: bool = False) -> bytes:
    import urllib.request
    headers = {"User-Agent": UA, "Accept": accept, "Cache-Control": "no-cache"}
    if ajax:
        headers["X-Requested-With"] = "XMLHttpRequest"  # the Daily Margin page's own data request sends this
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=60) as r:
        return r.read()


def margin_csv(rows: list[dict]) -> str:
    """The Daily Margin table as the same CSV the MCX page's CSV button saves (same columns and formatting)."""
    def pct(x):
        return f"{float(x or 0):.2f}"

    def raw(x):  # MCX writes ELM as the plain number (1.25, 1)
        return "0.00" if x is None else (str(int(x)) if float(x).is_integer() else str(x))

    def when(s):
        m = re.search(r"/Date\((\d+)\)/", s or "")
        if not m:
            return ""
        d = dt.datetime.fromtimestamp(int(m.group(1)) / 1000)
        return f"{d.month}/{d.day}/{d.year} {d.hour % 12 or 12}:{d.minute:02d}:{d.second:02d} {'AM' if d.hour < 12 else 'PM'}"

    head = ["Date", "FileID", "InstrumentID", "Symbol", "Expiry Date", "Initial Margin(%)", "Tender Margin(%)",
            "Total Margin(%)", "Additional Long Margin(%)", "Additional Short Margin(%)", "Special Long Margin(%)",
            "Special Short Margin(%)", "ELM Long (%)", "ELM Short (%)", "Delivery Margin(%)", "Daily Volatility",
            "Annualized Volatility"]
    out = [",".join(head)]
    for r in rows:
        vals = [when(r.get("date")), r.get("fileID") or "", r.get("instrumentID") or "", r.get("symbol") or "",
                r.get("expiryDate") or "", pct(r.get("initialMargin")), pct(r.get("tenderMargin")),
                pct(r.get("totalMargin")), pct(r.get("additionalLongMargin")), pct(r.get("additionalShortMargin")),
                pct(r.get("specialLongMargin")), pct(r.get("specialShortMargin")), raw(r.get("elmLong")),
                raw(r.get("elmShort")), pct(r.get("deliveryMargin")), f"{float(r.get('dailyVolatility') or 0):.6f}",
                f"{float(r.get('annualizedVolatility') or 0):.6f}"]
        out.append(",".join('"' + str(v).replace('"', '""') + '"' for v in vals))
    return "\n".join(out)


def catchup_dates(now: dt.datetime, n: int) -> list[dt.datetime]:
    """Today and the n weekdays before it, newest first (MCX doesn't trade on Saturdays and Sundays)."""
    out, d = [now], now
    while len(out) <= max(0, n):
        d -= dt.timedelta(days=1)
        if d.weekday() < 5:
            out.append(d)
    return out


class BrowserGet:
    """
    Fetches MCX pages and files through Microsoft Edge (or Chrome) running in the background, the way the pages
    themselves load them, for when MCX refuses plain requests. Needs "pip install playwright"; it uses the browser
    already on the PC ("browser": "msedge" or "chrome" in config.json), so no browser download.
    """

    def __init__(self, cfg: dict):
        self.cfg = cfg

    def __enter__(self):
        from playwright.sync_api import sync_playwright
        self.pw = sync_playwright().start()
        try:
            opts = {"headless": bool(self.cfg.get("browser_headless", True))}
            if self.cfg.get("browser_path"):  # a specific browser program
                opts["executable_path"] = self.cfg["browser_path"]
            else:
                opts["channel"] = self.cfg.get("browser", "msedge")
            self.browser = self.pw.chromium.launch(**opts)
            self.page = self.browser.new_page(accept_downloads=False)
            self.page.goto(MCX + "/", wait_until="domcontentloaded", timeout=90_000)
        except Exception:
            self.pw.stop()
            raise
        return self

    def __exit__(self, *exc):
        try:
            self.browser.close()
        finally:
            self.pw.stop()

    def get(self, url: str, accept: str = "*/*", ajax: bool = False) -> bytes:
        if accept.startswith("text/html"):
            r = self.page.goto(url, wait_until="domcontentloaded", timeout=90_000)
            if r is not None and r.status >= 400:
                raise RuntimeError(f"HTTP Error {r.status}")
            return self.page.content().encode("utf-8")
        b64 = self.page.evaluate(
            """async ([u, ajax]) => {
                const r = await fetch(u, {headers: ajax ? {"X-Requested-With": "XMLHttpRequest"} : {},
                                          credentials: "include"});
                if (!r.ok) throw new Error("HTTP Error " + r.status);
                const b = new Uint8Array(await r.arrayBuffer());
                let s = "";
                for (let i = 0; i < b.length; i += 0x8000) s += String.fromCharCode.apply(null, b.subarray(i, i + 0x8000));
                return btoa(s);
            }""", [url, ajax])
        time.sleep(1)  # be polite to MCX
        return base64.b64decode(b64)


def download_from_mcx(cfg: dict, state: dict, force: bool = False) -> int:
    """
    Fetch new MCX files into FETCHED, where the upload step picks them up. Runs at most every
    download_every_min minutes, on weekdays. Covers today and the catchup_days weekdays before it, so a PC that was
    off (power cut, holiday) fills the gap when it's back. Returns how many new files it saved.
    """
    if not cfg.get("auto_download", False):
        return 0
    now = dt.datetime.now()
    last = float(state.get("_last_download", 0))
    if not force and (now.weekday() >= 5 or time.time() - last < 60 * float(cfg.get("download_every_min", 15)) - 30):
        return 0
    state["_last_download"] = time.time()
    FETCHED.mkdir(parents=True, exist_ok=True)
    if cfg.get("use_browser", False):
        try:
            with BrowserGet(cfg) as b:
                return _download_from_mcx(cfg, state, now, b.get)
        except ImportError:
            log("MCX: the browser helper isn't installed (pip install playwright); run UPDATE-MCX.bat again")
            return 0
        except Exception as e:  # noqa: BLE001 - logged; the next run tries again
            log(f"MCX: couldn't start the browser ({e})")
            return 0
    return _download_from_mcx(cfg, state, now, http_get)


def _download_from_mcx(cfg: dict, state: dict, now: dt.datetime, get) -> int:
    saved = 0
    ymd = now.strftime("%Y%m%d")
    days = catchup_dates(now, int(cfg.get("catchup_days", 22)))  # newest first, today included

    # 1. SPAN zips: plain links on the Daily Span Risk Parameter File page (today's, plus any earlier days in the
    #    catch-up window that MCX still lists there)
    try:
        page = get(SPAN_PAGE, "text/html").decode("utf-8", "ignore")
        wanted = {d.strftime("%Y%m%d") for d in days}
        links = {m.group(2).lower(): m.group(1) for m in SPAN_LINK_RE.finditer(page) if m.group(3) in wanted}
        for name, href in sorted(links.items()):
            if (FETCHED / name).exists() or name in state:
                continue
            data = get(href if href.startswith("http") else MCX + href, "application/zip,*/*")
            tmp = FETCHED / (name + ".part")
            tmp.write_bytes(data)
            tmp.replace(FETCHED / name)
            os.utime(FETCHED / name, (time.time() - 60, time.time() - 60))  # complete: no need to wait a run
            saved += 1
            log(f"downloaded {name} ({len(data) / 1e6:.1f} MB)")
            time.sleep(1)  # be polite to MCX
        if not any(n.split("-")[1] == ymd for n in links):
            log("MCX SPAN page: no files for today yet")
    except Exception as e:  # noqa: BLE001 - logged; the next run tries again
        log(f"MCX SPAN page: couldn't download ({e})")

    # 2. Daily Margin: the page's data for each day, saved as its CSV when MCX has issued a new FileID. Earlier
    #    days in the catch-up window are fetched once each, after that day is over.
    sigs = state.setdefault("_margin_sigs", {})
    if "_margin_sig" in state:  # older versions kept only today's signature
        old = state.pop("_margin_sig")
        sigs.setdefault(old.split(":")[0], old)
    for d in days:
        dymd = d.strftime("%Y%m%d")
        if dymd != ymd and dymd in sigs:
            continue  # a finished day we already have
        try:
            js = json.loads(get(f"{MARGIN_API}?fromDate={d:%d/%m/%Y}&_={int(time.time() * 1000)}",
                                     "application/json", ajax=True))
            rows = js.get("Data") or []
            ids = sorted({int(r.get("fileID") or 0) for r in rows})
            sig = f"{dymd}:{len(rows)}:{ids}"
            if rows and sigs.get(dymd) != sig:
                stamp = now if dymd == ymd else d.replace(hour=23, minute=59, second=59)
                name = f"DailyMargin_{stamp:%Y%m%d%H%M%S}.csv"
                (FETCHED / name).write_text(margin_csv(rows), encoding="utf-8")
                os.utime(FETCHED / name, (time.time() - 60, time.time() - 60))
                saved += 1
                log(f"downloaded {name} ({len(rows)} rows, FileID {ids[0]}-{ids[-1]})"
                    + ("" if dymd == ymd else " (catch-up)"))
            if rows:
                sigs[dymd] = sig
            elif (now.date() - d.date()).days >= 2:
                sigs[dymd] = "none"  # a holiday: nothing to fetch, don't ask again
            time.sleep(1)  # be polite to MCX
        except Exception as e:  # noqa: BLE001 - logged; the next run tries again
            log(f"MCX Daily Margin {d:%d-%m-%Y}: couldn't download ({e})")
    for k in sorted(sigs)[:-30]:  # keep the state file small
        del sigs[k]
    return saved


def nse_get(path: str) -> bytes | None:
    """An NSE archive file, or None if it isn't published (yet) or NSE refused."""
    for host in NSE_HOSTS:
        try:
            with urllib.request.urlopen(urllib.request.Request(host + path, headers=NSE_HEADERS), timeout=60) as r:
                data = r.read()
        except Exception:  # noqa: BLE001 - 404 (not published), blocked or network: try the other host
            continue
        if len(data) >= 1000 and (data[:2] == b"PK" if path.endswith(".zip") else data.lstrip()[:1] != b"<"):
            return data
    return None


def backup_due(seen: float, grace_hours: float) -> bool:
    """
    True once a file has been missing from the website for grace_hours of the cloud's working time (weekdays,
    CLOUD_HOURS), so a file NSE publishes in the evening isn't backed up before the cloud's next morning run.
    """
    t, left, now = dt.datetime.fromtimestamp(seen), grace_hours * 3600, dt.datetime.now()
    while t < now:
        start = t.replace(hour=int(CLOUD_HOURS[0]), minute=int(CLOUD_HOURS[0] % 1 * 60), second=0, microsecond=0)
        end = t.replace(hour=int(CLOUD_HOURS[1]), minute=int(CLOUD_HOURS[1] % 1 * 60), second=0, microsecond=0)
        if t.weekday() < 5 and t < end:
            a, b = max(t, start), min(end, now)
            if b > a:
                left -= (b - a).total_seconds()
                if left <= 0:
                    return True
        t = (t + dt.timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return False


def website_snaps(cfg: dict) -> set[str] | None:
    """
    "YYYY-MM-DD_snap" of every NSE SPAN file the website has processed, or None if that can't be found out now.
    Uploading into the website's own repo: its store/summaries. Into span-margins-inputs: the public website's
    NIFTY history (every NSE SPAN file has NIFTY in it).
    """
    if cfg["repo"].rstrip("/").removesuffix(".git").endswith("/span-margins"):
        ensure_clone(cfg["repo"])
        git("fetch", "-q", "--depth", "1", "origin", "main", cwd=CLONE)
        out = git("ls-tree", "--name-only", "origin/main", "store/summaries/", cwd=CLONE, check=False).stdout
        return {line.rsplit("/", 1)[-1].removesuffix(".json") for line in out.splitlines()} or None
    url = str(cfg.get("site") or SITE).rstrip("/") + "/api/v1/history/NIFTY.json"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Cache-Control": "no-cache"})
        with urllib.request.urlopen(req, timeout=60) as r:
            rows = json.loads(r.read())
        return {f"{x['date']}_{x['snap']}" for x in rows} or None
    except Exception as e:  # noqa: BLE001 - offline, or the site is down: decide next run
        log(f"couldn't check which NSE files the website has: {e}")
        return None


MCX_TIMES = {1: "begin of day", 2: "09:30", 3: "11:00", 4: "13:00", 5: "15:00", 6: "17:00", 7: "19:00", 8: "20:30",
             9: "22:30", 10: "end of day"}


def mcx_check(cfg: dict, watch: Path) -> list[str]:
    """
    Fallback check, in plain words: MCX SPAN files in the watch folder that MCX served cut off, and today's MCX
    SPAN files the website is missing (a gap before its latest one). Empty when all is well or the site can't be
    reached.
    """
    out = []
    ymd = dt.date.today().strftime("%Y%m%d")
    for p in candidates(watch):
        if p.name.lower().startswith("mcxrpf-") and file_day(p.name) == ymd and valid(p):
            seq = int(p.name.split("-")[3])
            out.append(f"INCOMPLETE: {p.name} ({MCX_TIMES.get(seq, 'file ' + str(seq))}) - MCX served this file cut off. "
                       "Delete it from Downloads and download it again later. If MCX keeps serving it cut off, "
                       "nothing more can be done: the website uses the next file.")
    url = str(cfg.get("site") or SITE).rstrip("/") + "/api/v1/mcx/history/GOLD.json"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Cache-Control": "no-cache"})
        with urllib.request.urlopen(req, timeout=60) as r:
            rows = json.loads(r.read())
    except Exception:  # noqa: BLE001 - offline, or the site is down: check next time
        return out
    today = dt.date.today().isoformat()
    have = {int(str(x["snap"]).lstrip("i") or 0) for x in rows if x.get("date") == today and str(x.get("snap", "")).startswith("i")}
    if have:
        for seq in range(1, max(have)):
            if seq not in have and not any(f"-{seq:02d}-i.zip" in line for line in out):
                out.append(f"MISSING on the website: today's MCX file {seq:02d} ({MCX_TIMES.get(seq, '')}), "
                           f"mcxrpf-{today.replace('-', '')}-....-{seq:02d}-i.zip. Download it from MCX into "
                           f"{watch.name}; it is uploaded on the next run.")
    return out


def nse_backup(cfg: dict, state: dict, force: bool = False) -> int:
    """
    Back up the website's NSE downloads: about once an hour, for the last nse_backup_days weekdays, find NSE SPAN
    files that NSE has published but the website hasn't processed (no store/summaries/<day>_<snap>.json in the
    repo). Once one has been missing for nse_grace_hours of the cloud's working time, hand it, with that day's
    exposure file, to the upload step (folder nse_folder). While the cloud works, this uploads nothing.
    """
    if not cfg.get("nse_backup", True):
        return 0
    last = float(state.get("_nse_last", 0))
    if not force and time.time() - last < 60 * float(cfg.get("nse_every_min", 60)) - 30:
        return 0
    state["_nse_last"] = time.time()
    have = website_snaps(cfg)
    if have is None:
        return 0  # can't tell what the website has: don't upload blindly
    done = state.setdefault("_nse_done", {})  # name -> "cloud" | "backup"
    seen = state.setdefault("_nse_seen", {})  # name -> when it was first found published but not on the website
    FETCHED.mkdir(parents=True, exist_ok=True)
    NSE_PENDING.mkdir(parents=True, exist_ok=True)
    saved = 0
    for d in catchup_dates(dt.datetime.now(), int(cfg.get("nse_backup_days", 10))):
        ymd, iso, dmy = d.strftime("%Y%m%d"), d.strftime("%Y-%m-%d"), d.strftime("%d%m%Y")
        for snap in NSE_SNAPS:
            name = f"nsccl.{ymd}.{snap}.zip"
            if name in done:
                continue
            if f"{iso}_{snap}" in have:
                done[name] = "cloud"
                seen.pop(name, None)
                (NSE_PENDING / name).unlink(missing_ok=True)
                continue
            pend = NSE_PENDING / name
            if not pend.exists():
                data = nse_get(NSE_SPAN.format(ymd=ymd, snap=snap))
                time.sleep(1)  # be polite to NSE
                if data is None:
                    continue  # not published (yet), or a holiday
                pend.write_bytes(data)
                seen[name] = time.time()
                log(f"NSE {name}: published, not on the website yet; backing it up if the cloud doesn't get it")
                continue
            if not backup_due(float(seen.get(name, time.time())), float(cfg.get("nse_grace_hours", 3))):
                continue
            shutil.move(str(pend), FETCHED / name)
            os.utime(FETCHED / name, (time.time() - 60, time.time() - 60))
            done[name] = "backup"
            seen.pop(name, None)
            saved += 1
            log(f"NSE {name}: the cloud missed it, uploading this PC's copy")
            ael = f"ael_{dmy}.csv"
            if ael not in done and not (FETCHED / ael).exists():
                data = nse_get(NSE_AEL.format(dmy=dmy))
                if data is not None:
                    (FETCHED / ael).write_bytes(data)
                    os.utime(FETCHED / ael, (time.time() - 60, time.time() - 60))
                    done[ael] = "backup"
    cutoff = (dt.date.today() - dt.timedelta(days=45)).strftime("%Y%m%d")
    for k in [k for k in done if (file_day(k) or "0") < cutoff]:
        del done[k]
    for p in NSE_PENDING.glob("*"):
        if (file_day(p.name) or "0") < cutoff:
            p.unlink(missing_ok=True)
    return saved


def manual_nse(cfg: dict, files: list[Path]) -> list[Path]:
    """
    NSE files someone downloaded by hand (from NSE's site) into the watched folder: an nsccl SPAN file goes up only
    if the website hasn't got that file, with the same day's ael_ exposure file if it's there too. Normally the
    website downloads NSE files itself, so this uploads nothing; it's for days the cloud couldn't get them.
    """
    if not cfg.get("nse_manual", True) or not files:
        return []
    have = website_snaps(cfg)
    if have is None:
        return []
    out = []
    for p in files:
        m = re.match(r"nsccl\.(\d{4})(\d{2})(\d{2})\.(i[1-5]|s)\.zip$", p.name, re.IGNORECASE)
        if m and f"{m[1]}-{m[2]}-{m[3]}_{m[4].lower()}" not in have:
            out.append(p)
    days = {file_day(p.name) for p in out}
    out += [p for p in files if p.name.lower().startswith("ael_") and file_day(p.name) in days]
    return out


def candidates(watch: Path, nse: bool = False) -> list[Path]:
    """Uploadable files in watch from the last MAX_AGE_DAYS days. NSE files only if nse (picked out by the caller)."""
    today = dt.date.today()
    out = []
    for p in watch.iterdir() if watch.exists() else []:
        day = file_day(p.name)
        if not day or not p.is_file():
            continue
        if nse != p.name.lower().startswith(("nsccl.", "ael_")):
            continue  # NSE files and MCX files are picked separately
        try:
            age = (today - dt.datetime.strptime(day, "%Y%m%d").date()).days
        except ValueError:
            continue
        if not -1 <= age <= MAX_AGE_DAYS:
            continue
        if time.time() - p.stat().st_mtime < 20 or Path(str(p) + ".crdownload").exists():
            continue  # still downloading
        out.append(p)
    return sorted(out, key=lambda p: p.name.lower())


def valid(p: Path) -> str | None:
    """None if the file looks like a real MCX file, otherwise why not."""
    size = p.stat().st_size
    if size == 0 or size > MAX_BYTES:
        return f"size {size:,} bytes"
    if p.suffix.lower() == ".zip":
        try:
            with zipfile.ZipFile(p) as z:
                if z.testzip() is not None:
                    return "damaged zip"
                spans = [n for n in z.namelist() if n.lower().endswith((".spn", ".xml"))]
                if not spans:
                    return "zip has no SPAN (.spn/.xml) file inside"
                # MCX sometimes serves a file cut off part-way (a valid zip around half a SPAN file): it must end properly
                for n in spans:
                    if b"</spanFile>" not in z.read(n)[-256:]:
                        return "incomplete SPAN file from MCX (it stops part-way): download it again in a few minutes"
        except zipfile.BadZipFile:
            return "not a zip file"
    else:
        head = p.read_bytes()[:4096].decode("utf-8", "ignore")
        if "," not in head or "<" in head[:200]:
            return "doesn't look like the expected CSV file"
    return None


def ensure_clone(repo: str) -> None:
    if (CLONE / ".git").exists():
        # config.json's "repo" may have changed since the first run
        if git("remote", "get-url", "origin", cwd=CLONE, check=False).stdout.strip() != repo:
            git("remote", "set-url", "origin", repo, cwd=CLONE)
        return
    if not KEY.exists():
        sys.exit("Run 'python mcx_upload.py setup' first.")
    # shallow, no file contents downloaded: the uploader only adds files, it never needs the old ones
    git("clone", "-q", "--depth", "1", "--filter=blob:none", "--no-checkout", repo, str(CLONE))
    git("sparse-checkout", "init", "--no-cone", cwd=CLONE)
    git("sparse-checkout", "set", "--no-cone", "/README.md", cwd=CLONE)
    git("checkout", "-q", "main", cwd=CLONE)
    git("config", "core.autocrlf", "false", cwd=CLONE)  # upload files byte for byte as MCX published them
    git("config", "user.name", "MCX uploader", cwd=CLONE)
    git("config", "user.email", f"mcx-uploader@{re.sub(r'[^a-z0-9-]', '-', PC_NAME.lower())}.invalid", cwd=CLONE)


def cmd_once(force_download: bool = False) -> int:
    cfg = config()
    state = load_json(STATE, {})
    download_from_mcx(cfg, state, force=force_download)
    STATE.write_text(json.dumps(state, indent=1), encoding="utf-8")
    try:
        nse_backup(cfg, state, force=force_download)
    except Exception as e:  # noqa: BLE001 - the MCX upload below still runs
        log(f"NSE backup: {e}")
    STATE.write_text(json.dumps(state, indent=1), encoding="utf-8")
    todo = []
    files = candidates(Path(cfg["watch"])) + candidates(FETCHED) + candidates(FETCHED, nse=True)
    # NSE files downloaded by hand: only those not yet uploaded and missing from the website
    hand = [p for p in candidates(Path(cfg["watch"]), nse=True)
            if not str(state.get(p.name, "")).startswith(("skipped:", hashlib.sha256(p.read_bytes()).hexdigest()))]
    try:
        picked = manual_nse(cfg, hand)
    except Exception as e:  # noqa: BLE001 - the MCX upload still runs
        log(f"NSE files in {cfg['watch']}: {e}")
        picked = []
    for p in picked:
        log(f"NSE {p.name}: in {Path(cfg['watch']).name}, not on the website: uploading it")
    files += picked
    present = repo_files(cfg, state, files)
    for p in files:
        digest = hashlib.sha256(p.read_bytes()).hexdigest()
        # sent before: skip it, unless it's today's and turns out cut off (then say so below instead of nothing)
        if state.get(p.name) == digest and (file_day(p.name) != dt.date.today().strftime("%Y%m%d") or not valid(p)):
            if present is None or p.name in present:
                continue
            log(f"re-uploading {p.name}: it's no longer on GitHub")
        why = valid(p)
        if why:
            if state.get(p.name) != "skipped:" + digest:
                log(f"skipped {p.name}: {why}")
                state[p.name] = "skipped:" + digest
            continue
        todo.append((p, digest))
    if not todo:
        STATE.write_text(json.dumps(state, indent=1), encoding="utf-8")
        print("Nothing new to upload.")
        report_check(cfg)
        return 0

    ensure_clone(cfg["repo"])
    git("fetch", "-q", "--depth", "1", "origin", "main", cwd=CLONE)
    # start from the latest commit (index = its files, so nothing uploaded elsewhere is lost); the working
    # folder holds only README.md because of the sparse checkout
    if git("reset", "-q", "origin/main", cwd=CLONE, check=False).returncode:
        time.sleep(5)                                   # a file was locked (antivirus, say): try once more
        git("reset", "-q", "origin/main", cwd=CLONE)
    added = []
    for p, digest in todo:
        rel = f"{target_folder(cfg, p.name)}/{p.name}"
        # already in the repo (uploaded from another PC or the website)? The same file: skip it. A different one
        # (an earlier copy was incomplete, say): this one, checked above, replaces it.
        there = git("rev-parse", "-q", "--verify", f"origin/main:{rel}", cwd=CLONE, check=False).stdout.strip()
        if there:
            mine = git("hash-object", "--", str(p), cwd=CLONE).stdout.strip()
            if mine == there:
                state[p.name] = digest
                log(f"already in the repo: {p.name}")
                continue
            log(f"replacing {p.name} in the repo: this copy is different (the earlier one may have been incomplete)")
        (CLONE / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(p, CLONE / rel)
        git("sparse-checkout", "add", "/" + rel, cwd=CLONE, check=False)
        git("add", "--sparse", "--", rel, cwd=CLONE)
        added.append((p, digest))
    if added:
        names = ", ".join(p.name for p, _ in added)
        git("commit", "-q", "-m", f"Upload from PC: {names}"[:250], cwd=CLONE)
        for attempt in range(3):
            if git("push", "-q", "origin", "HEAD:main", cwd=CLONE, check=False).returncode == 0:
                break
            git("fetch", "-q", "--depth", "1", "origin", "main", cwd=CLONE)
            git("rebase", "-q", "origin/main", cwd=CLONE)
        else:
            raise RuntimeError("push failed 3 times; will retry on the next run")
        for p, digest in added:
            state[p.name] = digest
        log(f"uploaded {len(added)}: {names}")
        # keep the local working folder small: drop the copies, they're on GitHub now
        for p, _ in added:
            (CLONE / f"{target_folder(cfg, p.name)}/{p.name}").unlink(missing_ok=True)
        git("sparse-checkout", "set", "--no-cone", "/README.md", cwd=CLONE, check=False)
    STATE.write_text(json.dumps(state, indent=1), encoding="utf-8")
    report_check(cfg)
    return len(added)


def repo_files(cfg: dict, state: dict, files: list[Path]) -> set[str] | None:
    """
    About once an hour (resync_every_min), the names of the files now in the repo's upload folders, so files this PC
    uploaded that have since gone from GitHub are sent again. None when it isn't time to check.
    """
    if not files or time.time() - float(state.get("_resync_last", 0)) < 60 * float(cfg.get("resync_every_min", 60)):
        return None
    try:
        ensure_clone(cfg["repo"])
        git("fetch", "-q", "--depth", "1", "origin", "main", cwd=CLONE)
        names: set[str] = set()
        for folder in {target_folder(cfg, p.name) for p in files}:
            out = git("ls-tree", "--name-only", "origin/main", folder + "/", cwd=CLONE, check=False).stdout
            names |= {line.rsplit("/", 1)[-1] for line in out.splitlines()}
    except Exception as e:  # noqa: BLE001 - try again next run
        log(f"couldn't check GitHub for missing files: {e}")
        return None
    state["_resync_last"] = time.time()
    return names


CRON_TAG = "# mcx-uploader (span-margins)"


def crontab_lines() -> list[str]:
    if not shutil.which("crontab"):
        sys.exit("cron isn't installed. Run:  sudo apt install cron   then run this again.")
    p = subprocess.run(["crontab", "-l"], capture_output=True, text=True)
    return p.stdout.splitlines() if p.returncode == 0 else []  # no crontab yet: "no crontab for user"


def write_crontab(lines: list[str]) -> None:
    subprocess.run(["crontab", "-"], input="".join(line + "\n" for line in lines), text=True, check=True)


def cmd_install() -> None:
    """
    Run "once" every 5 minutes. From an administrator Command Prompt the task runs whether or not anyone is logged
    in (after a power cut the PC only has to switch back on); otherwise only while you're logged in.
    On Linux: a line in this user's crontab, which cron runs whether or not anyone is logged in.
    """
    if not IS_WIN:
        HOME.mkdir(parents=True, exist_ok=True)
        # flock: a run still busy (a big catch-up) makes the next one skip instead of running twice
        run = f'"{sys.executable}" "{Path(__file__).resolve()}" once'
        flock = shutil.which("flock")
        cmd = f'"{flock}" -n "{HOME / "lock"}" {run}' if flock else run
        lines = [line for line in crontab_lines() if CRON_TAG not in line]
        write_crontab(lines + [f"*/5 * * * * {cmd} >/dev/null 2>&1 {CRON_TAG}"])
        print("Runs every 5 minutes (cron), whether or not anyone is logged in. Log: " + str(LOG))
        print("Check it with:  crontab -l")
        return
    pyw = Path(sys.executable).with_name("pythonw.exe")
    exe = pyw if pyw.exists() else Path(sys.executable)
    tr = f'"{exe}" "{Path(__file__).resolve()}" once'
    base = ["schtasks", "/Create", "/F", "/TN", TASK_NAME, "/SC", "MINUTE", "/MO", "5", "/TR", tr]
    user = os.environ.get("USERDOMAIN", "") + "\\" + os.environ.get("USERNAME", "")
    # /NP: run as this user without storing a password ("whether user is logged on or not"); needs admin rights
    p = subprocess.run(base + ["/RU", user, "/NP"], capture_output=True, text=True)
    if p.returncode == 0:
        print(p.stdout)
        print("Runs every 5 minutes, even when nobody is logged in (for example after a power cut). Log: " + str(LOG))
        return
    p = subprocess.run(base, capture_output=True, text=True)
    print(p.stdout or p.stderr)
    if p.returncode == 0:
        print("Runs every 5 minutes while you're logged in. Log: " + str(LOG))
        print("To keep it running when nobody is logged in: open Command Prompt as administrator (Start, type cmd,\n"
              "right-click Command Prompt, Run as administrator) and run this install command again.")


def cmd_uninstall() -> None:
    if not IS_WIN:
        lines = crontab_lines()
        keep = [line for line in lines if CRON_TAG not in line]
        write_crontab(keep)
        print("Stopped: removed from crontab." if len(keep) < len(lines) else "It wasn't installed.")
        return
    p = subprocess.run(["schtasks", "/Delete", "/F", "/TN", TASK_NAME], capture_output=True, text=True)
    print(p.stdout or p.stderr)


def report_check(cfg: dict) -> None:
    """Print the fallback check (missing or cut-off MCX files) after a run, and log it once per change."""
    try:
        lines = mcx_check(cfg, Path(cfg["watch"]))
    except Exception as e:  # noqa: BLE001 - the check is a help, never a failure
        lines = [f"couldn't check for missing files: {e}"]
    print("\nCheck: " + ("all of today's MCX files are on the website." if not lines else ""))
    for line in lines:
        print("  " + line)
    state = load_json(STATE, {})
    sig = hashlib.sha256("\n".join(lines).encode()).hexdigest()[:12]
    if lines and state.get("_check_sig") != sig:
        for line in lines:
            log(line)
    state["_check_sig"] = sig
    STATE.write_text(json.dumps(state, indent=1), encoding="utf-8")


def cmd_status() -> None:
    cfg = config()
    print(f"Watching: {cfg['watch']}\nRepo:     {cfg['repo']}\nKey:      {'ready' if KEY.exists() else 'missing - run setup'}")
    state = load_json(STATE, {})
    done = sorted(k for k, v in state.items() if not str(v).startswith("skipped:") and not k.startswith("_"))
    print(f"Auto-download from MCX: {'on, every ' + str(cfg['download_every_min']) + ' min on weekdays' + (' through the browser' if cfg.get('use_browser') else '') if cfg.get('auto_download', False) else 'off (download MCX files in the browser)'}"
          f" -> {FETCHED}")
    print(f"Uploaded so far: {len(done)}" + (f" (latest: {done[-1]})" if done else ""))
    report_check(cfg)
    if LOG.exists():
        print("\nLast log lines:\n" + "\n".join(LOG.read_text(encoding="utf-8").splitlines()[-10:]))


def main() -> None:
    cmd = (sys.argv[1:] or ["once"])[0]
    try:
        {"setup": cmd_setup, "once": cmd_once, "install": cmd_install, "uninstall": cmd_uninstall,
         "status": cmd_status, "download": lambda: cmd_once(force_download=True)}[cmd]()
    except KeyError:
        sys.exit(__doc__)
    except Exception as e:  # noqa: BLE001 - logged for the background task, which has no window
        log(f"ERROR: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
