# MCX uploader: one-time setup on the PC that downloads MCX files

After this, nothing needs doing by hand while the PC is on: every 15 minutes on weekdays the uploader downloads
MCX's new SPAN files and Daily Margin table itself (on this PC's own internet connection, since MCX blocks cloud
servers), and every 5 minutes it sends new files to the website's upload folder. Files you download in your browser
are still picked up too. You don't need a GitHub account.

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

Then check the automatic download once:

```
python C:\MCX\mcx_upload.py download
```

It should log lines like `downloaded mcxrpf-20261203-0930-02-i.zip (1.0 MB)` and
`downloaded DailyMargin_20261203110140.csv (338 rows, FileID 1-2)`, then upload them.
If it says `couldn't download (HTTP Error 403...)`, MCX refused this PC: download in the browser as before, and the
uploader still sends those files.

## Power cuts and days the PC was off

- **Short cut, same day:** when the PC is back on, the next run (within 15 minutes) downloads all of the day's SPAN
  files it missed and the Daily Margin file, which always holds the whole day.
- **Longer, up to a month:** it also catches up the Daily Margin files of the last 22 weekdays (about 30 days), and any of those days'
  SPAN files MCX still lists on its page. Change the number of days with `"catchup_days"` in
  `%USERPROFILE%\.mcx_uploader\config.json`. Anything older: download it in the browser and the uploader sends it.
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

## Everyday use

Nothing, while the PC is on and you're logged in. To check on it:

```
python C:\MCX\mcx_upload.py status
```

It only picks up MCX file names (`mcxrpf-…zip`, `DailyMargin_…csv`) from the last 45 days, checks each file is a
real MCX file, uploads each once, and never touches anything else in Downloads.
To watch a different folder, edit `watch` in `%USERPROFILE%\.mcx_uploader\config.json`.
To stop: `python C:\MCX\mcx_upload.py uninstall`. To keep uploading but stop the automatic download, set
`"auto_download": false` in `%USERPROFILE%\.mcx_uploader\config.json`.

**Already using the uploader?** Replace `C:\MCX\mcx_upload.py` with the new one and run
`python C:\MCX\mcx_upload.py download` once. Nothing else changes: same key, same background task.
