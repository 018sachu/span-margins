# MCX uploader: one-time setup on the PC that downloads MCX files

After this, just download the MCX files in your browser as usual. Every 5 minutes the uploader sends new
ones to the website's upload folder. You don't need a GitHub account.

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

## Everyday use

Nothing: download the MCX files as usual. To check on it:

```
python C:\MCX\mcx_upload.py status
```

It only picks up MCX file names (`mcxrpf-…zip`, `DailyMargin_…csv`) from the last 10 days, checks each file is a
real MCX file, uploads each once, and never touches anything else in Downloads.
To watch a different folder, edit `watch` in `%USERPROFILE%\.mcx_uploader\config.json`.
To stop: `python C:\MCX\mcx_upload.py uninstall`.
