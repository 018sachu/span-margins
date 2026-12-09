# MCX uploader: one-time setup on the PC that downloads MCX files (Windows or Ubuntu)

MCX refuses automated downloads (HTTP 403, even from a home connection), so MCX files are downloaded in a normal
browser. After this setup that's the only manual step: every 5 minutes the uploader sends new MCX files from the
Downloads folder to the website, which updates a few minutes later. The *MCX downloads* shortcut on the desktop opens
MCX's SPAN, Daily Margin and Bhavcopy pages. It is also a backup for NSE files (below). You don't need a GitHub
account.

## 1. Install two free programs (if not already there)

- **Python 3**: https://www.python.org/downloads/ (tick *Add python.exe to PATH* during install)
- **Git for Windows**: https://git-scm.com/download/win (default options are fine)

## 2. Get the uploader

Save `mcx_upload.py` (from this folder) somewhere permanent, for example `C:\MCX\mcx_upload.py`.

## 3. Create this PC's upload key

Open **Command Prompt** and run:

```
python C:\MCX\mcx_upload.py setup
```

It prints one line starting with `ssh-ed25519`. That's the *public* half of the key, safe to share.
**Send that line to the repo owner.** (The private half stays in `%USERPROFILE%\.mcx_uploader` and is never sent.)

## Where the files go

By default the uploader sends files to the private repo `span-margins-inputs` (folder `mcx/`): the key can then touch
nothing else, which is safest when the PC is shared. If the PC is only yours, the uploader can instead put the files
straight into the website's repo, in `inputs/mcx/` (where hand uploads go today), with no extra repo or tokens. Edit
`%USERPROFILE%\.mcx_uploader\config.json` after `setup`:

```
"repo": "git@github.com:018sachu/span-margins.git",
"folder": "inputs/mcx",
```

and in step 4 add the key to `span-margins` instead of `span-margins-inputs`.

## 4. Repo owner adds the key (owner does this)

github.com/018sachu/span-margins-inputs → **Settings → Deploy keys → Add deploy key**
- Title: the person's name / PC
- Key: paste the line
- Tick **Allow write access** → **Add key**

This key works for `span-margins-inputs` only, and can be removed there at any time.

## 5. Test, then switch on the background upload

Download any MCX file into your Downloads folder, wait half a minute, then:

```
python C:\MCX\mcx_upload.py once
```

`once` should say `uploaded 1: mcxrpf-…zip`. Then open Command Prompt **as administrator** (Start, type `cmd`,
right-click *Command Prompt* → *Run as administrator*) and run:

```
python C:\MCX\mcx_upload.py install
```

It should say it runs every 5 minutes *even when nobody is logged in*. (From a normal Command Prompt it still works,
but only while you're logged in.)

## On Ubuntu (or another Linux) instead of Windows

The same uploader works; only the commands differ. No GitHub account needed here either.

1. Install what's needed (usually there already):
   ```
   sudo apt install python3 git openssh-client cron
   ```
2. Save `mcx_upload.py` somewhere permanent, for example `~/mcx/mcx_upload.py`.
3. Make this PC's key and send the printed `ssh-ed25519 …` line to the repo owner (step 4 above):
   ```
   python3 ~/mcx/mcx_upload.py setup
   ```
4. Once the owner has added the key, download any MCX file into Downloads, then test:
   ```
   python3 ~/mcx/mcx_upload.py once
   ```
5. Switch on the background upload. No `sudo` needed: it adds one line to your own crontab, and cron runs it every
   5 minutes whether or not anyone is logged in.
   ```
   python3 ~/mcx/mcx_upload.py install
   ```
   `crontab -l` shows the line; `python3 ~/mcx/mcx_upload.py uninstall` removes it; `… status` shows the last uploads.

It watches the browser's download folder (`~/Downloads`, or its local name). Settings and the log are in
`~/.mcx_uploader/`. The *Automatic MCX download through Edge* option below is for Windows only.

## Automatic MCX download through Edge (optional)

MCX refuses the uploader's own requests, but it can open **Microsoft Edge in the background** by itself every 15
minutes on weekdays, load MCX's SPAN and Daily Margin pages and save the new files, then upload them. `UPDATE-MCX.bat`
turns this on (it installs the free `playwright` helper; Edge is already on Windows). In `config.json`:
`"auto_download": true, "use_browser": true`. MCX doesn't allow automated downloads, so this goes against its wishes:
it may stop working, and MCX could block the connection. Check with `python C:\MCX\mcx_upload.py status`; if it shows
`HTTP Error 403`, set `"auto_download": false` and use the browser steps below.

## Each day: download MCX files in the browser

Open the *MCX downloads* shortcut (or the pages below) and download into the normal Downloads folder:

- **SPAN files**: https://www.mcxccl.com/risk-management/daily-span-risk-parameter-file (the day's `mcxrpf-…zip`
  files; begin of day and the intraday updates)
- **Daily Margin**: https://www.mcxccl.com/risk-management/daily-margin → *CSV* (`DailyMargin_….csv`)
- **Bhavcopy** (closing prices, after the market): https://www.mcxindia.com/market-data/bhavcopy
  (`BhavCopyDateWise_….csv`)

Keep the names MCX gives them. Within 5 minutes they're uploaded; nothing else to do.

About once an hour the uploader also checks GitHub: if a file it uploaded has gone from there, it uploads it again
(as long as the file is still in Downloads). NSE files in Downloads are ignored; the website gets those itself.

## Power cuts and days the PC was off

- Files downloaded while the uploader wasn't running are uploaded at its next run after the PC is back on (files
  up to 45 days old). Nothing is lost.
- MCX files from days nobody downloaded: download them from MCX's pages (they have a date picker) when you can.
- (If MCX ever allows automated downloads, `"auto_download": true` in config.json turns on downloading from MCX
  every 15 minutes, with a catch-up of the last `"catchup_days"` weekdays.)
- **So the PC recovers by itself:**
  1. Put the PC **and the internet router** on a UPS / inverter.
  2. In the PC's BIOS/UEFI setup, set *Restore on AC Power Loss* (or *AC Recovery* / *After Power Failure*) to
     **Power On**, so it switches itself on when power returns.
  3. Install the task from an administrator Command Prompt (step 5), so it runs without anyone logging in.
  4. Windows Settings → System → Power: *Sleep* → **Never** (when plugged in).
  5. On a laptop: Task Scheduler → *MCX upload to span-margins* → Properties → Conditions → untick
     *Start the task only if the computer is on AC power*.

## Backup for NSE (NFO) files

The website downloads NSE F&O SPAN files in the cloud by itself; this PC is only a safety net. About once an hour it
checks the last 10 weekdays: if NSE has published a SPAN file and the website still hasn't got it after 3 hours of
the cloud's working time (weekdays 07:30-19:30), the PC uploads its own copy, with that day's exposure file, to
`inputs/nse/` and the website rebuilds. While the cloud works, nothing is uploaded. Turn it off with
`"nse_backup": false` in `%USERPROFILE%\.mcx_uploader\config.json`.

## NSE (NFO) SPAN files by hand, when the website doesn't get them

The website normally downloads NSE's F&O SPAN files itself, and this PC's backup (above) fills gaps automatically.
If a file is still missing (for example NSE blocked both), download it in the browser into the same Downloads folder:

- **SPAN files**: https://www.nseindia.com/all-reports-derivatives → *NSE Clearing* → *SPAN® Risk Parameter
  File* (`nsccl.YYYYMMDD.i1.zip` … `i5`, end of day `.s.zip`)
- **Exposure file** for that day, if you can: `ael_DDMMYYYY.csv` from the same page (*Exposure Limit File*)

Keep NSE's file names. Within 5 minutes the uploader sends each `nsccl` file **the website doesn't have yet**
(it checks the website first, so downloading files it already has uploads nothing), with that day's `ael_` file,
to `inputs/nse/`. The website rebuilds a few minutes later. Turn this off with `"nse_manual": false` in
`config.json`.

## Everyday use

Download the MCX files in the browser; the rest is automatic. To check on it:

```
python C:\MCX\mcx_upload.py status
```

It only picks up MCX and NSE file names (NSE ones only when the website is missing them) (`mcxrpf-…zip`, `DailyMargin_…csv`, `BhavCopyDateWise_…csv`,
`nsccl.…zip`, `ael_….csv`) from the last 45 days, checks each file is real, uploads each once, and never touches
anything else in Downloads.
To watch a different folder, edit `watch` in `%USERPROFILE%\.mcx_uploader\config.json`.
To stop: `python C:\MCX\mcx_upload.py uninstall`.

**Already using the uploader?** Replace `C:\MCX\mcx_upload.py` with the new one and run
`python C:\MCX\mcx_upload.py once` once. Nothing else changes: same key, same background task.
