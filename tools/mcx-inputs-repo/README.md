# span-margins-inputs

Drop box for MCX Clearing files used by https://span-margins.pages.dev (repo `018sachu/span-margins`).
MCX doesn't allow automated downloads, so a person downloads the files in a browser and they land here.

**What goes in `mcx/`** (exactly as MCX names them):

- `mcxrpf-YYYYMMDD-HHMM-NN-i.zip` / `-e.zip`: SPAN risk-parameter files (about 9 a day)
- `DailyMargin_YYYYMMDDhhmmss.csv`: the daily margin file (tender, additional, special, delivery margins)

**What goes in `inputs/nse/`**: NSE (NFO) SPAN files `nsccl.YYYYMMDD.*.zip` and exposure files `ael_DDMMYYYY.csv`,
only when the website couldn't download them itself. The uploader puts them there (its automatic backup, or files
downloaded by hand from NSE); files the website already has are never sent.

Every upload to `mcx/` or `inputs/nse/` starts the site's update job (`.github/workflows/notify.yml`); the site shows the new data a
few minutes later. Old files can stay: the job only reads the last 40 days.

## Ways to upload

1. **Automatic, from the PC that downloads them** (recommended): `uploader/` watches the Downloads folder and
   uploads new MCX files every 5 minutes. See `uploader/SETUP.md`. Needs no GitHub account: it uses a deploy key
   that works for this repo only.
2. **By hand on github.com**: open `mcx/`, *Add file → Upload files*. Needs a GitHub account added as a
   collaborator on this repo (Settings → Collaborators), which gives access to this repo only.

Nothing here can change the website's code or settings, or see its Cloudflare token.
