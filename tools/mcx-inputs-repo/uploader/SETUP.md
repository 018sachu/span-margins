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
python C:\MCX\mcx_upload.py install
```

`once` should say `uploaded 1: mcxrpf-…zip`. `install` makes it run every 5 minutes while you're logged in.

Then check the automatic download once:

```
python C:\MCX\mcx_upload.py download
```

It should log lines like `downloaded mcxrpf-20261203-0930-02-i.zip (1.0 MB)` and
`downloaded DailyMargin_20261203110140.csv (338 rows, FileID 1-2)`, then upload them.
If it says `couldn't download (HTTP Error 403...)`, MCX refused this PC: download in the browser as before, and the
uploader still sends those files.

## Everyday use

Nothing, while the PC is on and you're logged in. To check on it:

```
python C:\MCX\mcx_upload.py status
```

It only picks up MCX file names (`mcxrpf-…zip`, `DailyMargin_…csv`) from the last 10 days, checks each file is a
real MCX file, uploads each once, and never touches anything else in Downloads.
To watch a different folder, edit `watch` in `%USERPROFILE%\.mcx_uploader\config.json`.
To stop: `python C:\MCX\mcx_upload.py uninstall`. To keep uploading but stop the automatic download, set
`"auto_download": false` in `%USERPROFILE%\.mcx_uploader\config.json`.

**Already using the uploader?** Replace `C:\MCX\mcx_upload.py` with the new one and run
`python C:\MCX\mcx_upload.py download` once. Nothing else changes: same key, same background task.
