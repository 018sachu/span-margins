# SPAN Margins

**A free NSE F&O and MCX commodity margin calculator, margin history and margin-change tracker, built from NSE Clearing's and MCX Clearing's official SPAN® risk files.**

**Live: https://margins.nextsession.in** (also https://span-margins.pages.dev). Part of [nextsession.in](https://nextsession.in).

[![tests](https://github.com/018sachu/span-margins/actions/workflows/tests.yml/badge.svg)](https://github.com/018sachu/span-margins/actions/workflows/tests.yml)
![Python](https://img.shields.io/badge/python-3.10%2B-blue)
![Dependencies](https://img.shields.io/badge/dependencies-none-brightgreen)
![License](https://img.shields.io/badge/license-MIT-lightgrey)

![Margin calculator](docs/calculator.png)

## Features

| | |
|---|---|
| **Margin calculator** | SPAN + exposure margin for any mix of futures and options, with the hedge benefit NSE gives. Runs entirely in the browser. A **BOD / Latest** switch picks the day's begin-of-day SPAN file or the latest one. |
| **Margin changes** | Which underlyings' margin rose or fell vs the previous file, the start of the day and the previous day. |
| **BOD vs BOD** | Latest begin-of-day SPAN file vs the previous day's: price, SPAN %, futures SPAN + exposure margin per lot and ATM IV, with the changes. Also as `bod_vs_bod.csv`. |
| **F&O ban** | Stocks in NSE's F&O ban list, since when, and each option's SPAN delta before the ban, at the previous close and now, with every change highlighted. The calculator shows each position's delta and the net delta per underlying, and highlights how it moved for a stock in the ban. Ban lists and the deltas compared with are kept in `store/ban.json`. |
| **History** | Charts of each underlying's SPAN %, futures margin per lot and price over the last 25 trading days, from every SPAN file of each day (begin of day, intraday updates, end of day). |
| **Desktop app** | Load a SPAN file and a positions file (broker or exchange) and see SPAN + exposure margin overall, per client, per underlying and per position. Export to Excel. |
| **Data & API** | CSV / JSON downloads and static JSON endpoints, CORS open. |

Covers all 229 underlyings in NSE's SPAN file (NSE and BSE contracts), with exact lot sizes per expiry, and the
commodities in MCX's SPAN file (31 with futures, including GOLD, SILVER, CRUDEOIL and NATURALGAS). An **NSE | MCX**
switch at the top of every page picks the exchange.

![Margin changes](docs/margin-changes.png)

## Quick start

Needs Python 3.10+. No packages to install.

```bash
git clone https://github.com/018sachu/span-margins.git
cd span-margins

python fetch_nse.py --lots      # today's SPAN files + lot sizes + exposure rates from NSE, into raw/
python build.py                 # raw/ -> site/api/v1/
python -m http.server 8000 --directory site
```

Open http://localhost:8000.

Already have SPAN files somewhere else? Copy `config.local.example.json` to `config.local.json` and set
`raw_dir` to that folder (it's git-ignored, so it stays on your machine).

## Desktop app: SPAN Margin Checker

A Windows window for checking a whole positions file against one SPAN file, offline:

```bash
python margin_gui.py            # or double-click "SPAN Margin Checker.bat"
```

1. **SPAN file**: NSE `nsccl.YYYYMMDD.*.zip` / `.spn` (begin of day, intraday or end of day), or MCX `MCXRPF-*.spn`.
   When you pick it, the exposure (`ael_DDMMYYYY.csv`), contract ELM (`F_AEL_OPT_CONTRACTS_DDMMYYYY.csv.gz`) and
   lot size (`NSE_FO_contract_DDMMYYYY.csv.gz` or `fo_mktlots.csv`) files for that date are filled in from the same
   folder. They're optional; without them exposure uses the flat rates in `config.json`.
2. **Positions file**: CSV (also `.gz` / `.zip`), TXT or Excel. Any of:
   - NSE Clearing's member position file, `Position_NCL_FO_0_TM_<member>_<date>_F_0000.csv.gz`, as it comes:
     net quantity = `PstExrcAssgndLngQty` − `PstExrcAssgndShrtQty` (columns AF and AH), per `ClntId`, with the
     lot size from `NewBrdLotQty`. Contracts that expired on or before the file's `BizDt` are listed as expired and
     not margined. A file of 1.9 million rows / 200,000 clients takes about 40 s (reading, then every client's
     margin), and 70 s more to export to Excel.
   - a broker export: an instrument column (`NIFTY26DEC26000CE`, `NIFTY26D0825000PE`) and a quantity column
   - the website's template: Symbol, Type, Expiry, Strike, Qty
   - an exchange / clearing position file: Instrument Type, Symbol, Expiry Date, Strike Price, Option Type with a
     net quantity or long and short quantity columns (post exercise/assignment ones are used when present), and an
     optional client code column. Each client is margined on their own and the total is their sum.

   Quantities are in units unless the quantity column says lots (or you choose Lots). The same contract on several
   rows is added up.
3. **Calculate margin**. With many clients, the Clients tab lists the top 1,000 by margin required (all of them go to
   the export); double-click one, or type an ID in **Find client**, for that client's own breakdown. For all clients
   the By underlying and Contracts tabs are summed over clients. Cards show margin required (SPAN + exposure), SPAN, exposure, the long option value netted
   across underlyings (NSE), premium received, and premium paid (shown only: it's already paid). Tabs show clients,
   each underlying (scan risk, calendar spread, short option minimum, option values, exposure rate), each position,
   and rows that couldn't be used with the reason. **Export to Excel** saves all of it.

4. **NCL check** (optional). Add NSE Clearing's client margin file, `Margin_NCL_FO_0_CM_<member>_YYYYMMDD_F_0000.csv(.gz)`
   (or the older `F_MG13_<member>_DDMMYYYY.lis(.gz)`); it's filled in when it sits next to the position file. The tab
   compares every client's SPAN and exposure with NSE Clearing's (client rows, `Lvl` = P), largest differences first.
   Which columns depends on the SPAN file you load:
   - end-of-day file `nsccl.YYYYMMDD.s` → `SPANMrgn` / `LossMrgn` (margin at actual parameters, what's blocked);
   - begin-of-day file `nsccl.YYYYMMDD.i1` → `SPANMrgnMin` / `XtrmLossMrgnMin` (the figures MG13 shows: end-of-day
     positions at that same day's begin-of-day parameters).

   Checked on 4 Dec 2026 for a member with ~85,000 margined clients, on both bases: every client within ₹100
   (SPAN + exposure), totals equal. The exposure (ael) and contract ELM files must be the same date as the SPAN file.

   MG13 columns: date, client, SPAN, 0, exposure, 0, net buy premium, end-of-day requirement, peak margin, client type.

5. **Sharing as a program.** `python tools/build_exe.py` (needs `pip install pyinstaller openpyxl`) builds
   `dist/SPAN Margin Checker.exe`, one file that runs without Python. It isn't signed, so Windows shows
   "Windows protected your PC" → **More info → Run anyway**. A `config.json` next to the .exe overrides the bundled one.
   `"SPAN Margin Checker.exe" --check SPAN POSITIONS [NCL] OUT.txt` runs everything without the window (a self-test).

The calculation is the same engine as the website (`span/margin.py`, via `span/portfolio.py`). Reading Excel
positions files and exporting to Excel need `pip install openpyxl`; CSV works without it.

## How it works

```
NSE files (raw/)                     build.py                         site/ (static)
─────────────────                    ────────                         ──────────────
nsccl.YYYYMMDD.i1..i5, s   ──►  parse each SPAN file once  ──►   api/v1/contracts/*.json  (calculator)
NSE_FO_contract_*.csv.gz   ──►  summarise per underlying   ──►   api/v1/history/*.json
fo_mktlots.csv                  diff against earlier files ──►   api/v1/changes/latest.json
ael_DDMMYYYY.csv (exposure)                                       api/v1/meta.json
                                                                  api/v1/exports/*.csv|zip
```

NSE Clearing publishes six SPAN files a day: begin-of-day (`i1`), four intraday updates (`i2`–`i5`) and
end-of-day (`s`). Each one gives, for every contract, the profit or loss of one unit in 16 market scenarios
(price up/down ⅓, ⅔ and the full scan range, volatility up/down, two extreme moves).

**Margin per underlying:**

1. **Scan risk.** Add up qty × risk array across all positions, then take the worst of the 16 scenarios. Hedges offset here.
2. **Calendar spread charge.** For futures across expiries, at the flat rate in the file (NSE Clearing uses the
   file's rates too: `calendar_spread_file_rates: true`). The `calendar_spread_*_pct` settings switch on NSE's
   calendar rules: futures calendar spreads pay a third of the far leg's exposure and none on the near leg (legs
   paired closest expiry first), and on expiry day the expiring contracts get no offset from other expiries.
3. **SPAN** = max(scan risk + spread charge, short-option minimum) + value of short options − value of long options (floored at 0) per underlying. An underlying holding only bought options has scan risk + spread charge capped at their value, so they never need margin. NSE (`portfolio_option_value: true`) nets this across the whole portfolio: total SPAN = max(0, Σ underlyings before the floor), so spare long option value in one underlying cuts the SPAN of others. MCX floors each underlying.
4. **Exposure margin.** Rate × notional on futures and short options. Stocks use NSE's daily exposure file
   (`ael_DDMMYYYY.csv`, including additional ELM); indices use `exposure_index_pct` (2%). Without the file,
   stocks fall back to `exposure_stock_pct` (3.5%).
5. **Premium.** Paid on long options.

The same engine is written in Python (`span/margin.py`) and JavaScript (`site/js/margin.js`). The tests
check that both give the same answer to the paisa.

## MCX

MCX Clearing's SPAN files (`MCXRPF-YYYYMMDD-HHMM-NN-I.zip`, six a day: begin of day `01` and five intraday updates) use
the same SPAN XML format and go into the same `raw/` folder; `build.py` builds them into `site/api/v1/mcx/`, with
history in `store/mcx/summaries/`. Differences from NSE that the engine handles:

- **Options on futures.** MCX options sit on a futures contract, so an option's delta counts in its future's month, and
  ELM on a short option is charged on that future's price.
- **Calendar spreads over expiry ranges.** MCX names expiry ranges ("tiers"); long and short deltas within a range
  offset each other at the file's flat rate.
- **MCX's daily margin file** (`DailyMargin_YYYYMMDDHHMMSS.csv` from mcxccl.com → Risk Management → Daily Margin,
  put in `raw/`): per futures contract, ELM (long/short), tender, additional (long/short), special (long/short) and
  delivery margin %. Each is charged on contract value by the position's side and added to the total; short options get
  their future's ELM, additional and special short rates. Rows are matched to the SPAN file by `FileID`. Without the file,
  ELM falls back to `mcx_elm_pct` in `config.json` and the others are left out. `mcx_include_delivery_margin: false`
  leaves delivery margin out.
- **MCX's bhavcopy** (`BhavCopyDateWise_DDMMYYYY.csv` from mcxindia.com → Market Data → Bhavcopy, put in `inputs/mcx/`
  or `raw/`): the daily margin file's % margins are charged on each future's closing price from it, not the SPAN
  file's price. The end-of-day SPAN file uses that day's bhavcopy; every other file the previous day's close. Without
  one, the SPAN file's price.
- **Initial Margin % floor.** An outright future (not paired long against short in another month, no options on that
  commodity) pays at least the daily margin file's Initial Margin % of its value. Only when the file has rows for that
  same SPAN file number (`FileID`): an earlier file's % is just that file's SPAN.
- **Lot sizes aren't in the SPAN file.** `data/mcx_lot_sizes.csv` (Dhan's "Commodities Lot Size - Futures" export) gives
  the physical lot, and `mcx_quote_units` in `config.json` the price quotation unit, so GOLD = 1 KGS ÷ 10 GRMS = 100 units
  per lot. Replace the CSV when MCX changes a lot size; `mcx_lots` in `config.json` overrides single commodities.

Not included yet: credits between related commodities (e.g. ALUMINI vs ALUMINIUM). MCX refuses automated downloads, so MCX
files are downloaded in a browser and `tools/mcx-inputs-repo/uploader/mcx_upload.py`, running on that PC, uploads them
from the Downloads folder to `inputs/mcx/` (or the private repo `018sachu/span-margins-inputs`); see its `SETUP.md`.
You can also update the supplied SPAN ZIPs and Daily Margin CSVs in `inputs/mcx/` by hand. The same PC uploader is a backup for NSE: if the
cloud's NSE download misses a SPAN file for 3 working hours, it uploads its own copy to `inputs/nse/`. GitHub copies them into `raw/` before building. For local builds, place the exchange files in `raw/`.

## Project layout

```
span-margins/
├── build.py                  raw files -> site data
├── fetch_nse.py              downloads SPAN files and lot sizes from NSE
├── margin_gui.py             desktop app: positions file + SPAN file -> margin
├── config.json               exposure rates, index list, raw folder
├── config.local.example.json template for your own machine's settings
├── span/
│   ├── parser.py             streaming SPAN XML parser (~3 s per 50 MB file)
│   ├── margin.py             margin engine
│   ├── portfolio.py          reads positions files, margins them (desktop app)
│   └── config.py             settings loader
├── site/                     the website: plain HTML/CSS/JS + Lightweight Charts
│   ├── index.html
│   ├── css/style.css
│   └── js/{app.js, margin.js}
├── tests/                    unit tests on a small slice of a real SPAN file
├── scripts/                  run_daily.bat (fetch, build, deploy), schedule_task.bat
├── .github/workflows/        update.yml (scheduled cloud run), tests.yml
├── wrangler.jsonc            Cloudflare deploy settings
└── docs/                     screenshots
```

## Deploying and automating

The site is static and runs free on Cloudflare (Workers static assets).

### In the cloud (GitHub Actions, no PC needed)

`.github/workflows/update.yml` fetches, builds and deploys every 15 minutes around each NSE SPAN file, Mon–Fri
(IST 06:00–08:00, 10:45–11:45, 12:15–13:15, 13:45–14:45, 15:15–16:15 and 17:45–19:00: 15 minutes before each
file's usual time to 45 minutes after it; an end-of-day file NSE publishes after 19:00 is picked up by the
next morning's 06:00 run). From 19:15 to 23:45 the timed runs go ahead only when a new MCX file was
uploaded to `span-margins-inputs`.
Once today's end-of-day SPAN file is in, the timed runs stop checking NSE for the rest of the day (the next
trading day's F&O ban list then comes with the 06:00 run), unless someone uploads a new MCX file to `span-margins-inputs` (a push or a manual
*Run workflow* still runs in full). A timed run that finds nothing new since the last published update
skips the build and deploy.
Each run gets all of today's SPAN files and fills in any SPAN file of an earlier day missing
from the history window (`history_days` in `config.json`, 25 trading days). Market holidays are skipped,
and if NSE doesn't answer for an earlier day's file, the rest waits for the next run.
The margin history (`store/summaries/`) is committed back to the repo after each run, which also keeps
GitHub from pausing the schedule for inactivity. One-time setup:

1. Push this repo to GitHub.
2. Cloudflare → My Profile → API Tokens → Create Token → **Edit Cloudflare Workers** template.
   Under *Account Resources* pick only your account; under *Zone Resources* pick *All zones from an account*
   (or remove the zone rows if you don't use a custom domain). Set an expiry date if you like.
3. GitHub repo → Settings → Secrets and variables → Actions → add `CLOUDFLARE_API_TOKEN` (the token) and
   `CLOUDFLARE_ACCOUNT_ID` (the ID in your dashboard URL).
4. Actions → **update** → *Run workflow* once to check it works.

**Reliable timing: the Cloudflare trigger.** GitHub's own schedule drops most runs (here it fired once in two
weekdays), so a tiny second Worker, `trigger/` (`span-margins-trigger`), starts the update job in those windows
with a Cloudflare Cron Trigger (the windows are `WINDOWS` in `trigger/worker.js`), the same as pressing *Run workflow*. One-time setup:

1. github.com → Settings → Developer settings → **Fine-grained personal access tokens** → Generate new token.
   Repository access: *Only select repositories* → `span-margins`. Permissions → **Actions: Read and write**.
2. This repo → Settings → Secrets and variables → Actions → add `GH_DISPATCH_TOKEN` (that token).
3. Actions → **trigger** → *Run workflow*. It deploys the Worker, gives it the token and checks the token works.

When the token expires, make a new one and repeat steps 2 and 3. The Worker's log (Cloudflare → Workers →
span-margins-trigger → Logs) shows each start.

GitHub emails you when a run fails (for example if NSE starts blocking downloads from GitHub's servers).

### On your own PC (Windows)

With [Node.js](https://nodejs.org) installed:

```bat
npx.cmd wrangler login
scripts\run_daily.bat deploy        :: fetch + build + publish (uses wrangler.jsonc)
scripts\schedule_task.bat           :: run that every 30 min, 09:00-19:00, Mon-Fri
```

Logs go to `logs/run.log`. The PC has to be on for the task to run. Use one or the other, not both.

### Security

The site has no server code, logins or user data: the calculator runs in the visitor's browser.
`site/_headers` sets a strict Content-Security-Policy (scripts only from the site itself), blocks framing,
and forces HTTPS. The chart library is served from `site/vendor/` rather than a CDN.

## Run the tests

```bash
python -m unittest discover tests -v
```

The browser-engine check needs Node.js and is skipped without it. The tests also run on every push via GitHub Actions.

## Caveats

- Margins are **estimates**. Brokers may add expiry-day ELM, ad-hoc margins or their own buffers, so compare with your broker before relying on a number.
- Exposure rates aren't in the SPAN file; they come from NSE's `ael_DDMMYYYY.csv` (`fetch_nse.py --lots` gets it).
  Rates you set in `config.json` → `exposure_overrides_pct` win over the file. The file's higher `OTM` rate for
  deep out-of-the-money short options isn't applied, because the file doesn't say which strikes it covers.
- Lot sizes for BSE contracts need NSE's "NSE and BSE Exclusive Contract" file (`fetch_nse.py --lots` gets it).
- NSE changes its download addresses from time to time. If `fetch_nse.py` starts failing, see the note at the top of the file.

## Disclaimer

Not investment advice. Data © NSE Clearing Ltd / NSE. SPAN® is a registered trademark of CME Group; this
project is not affiliated with CME, NSE or BSE.

## License

[MIT](LICENSE)
