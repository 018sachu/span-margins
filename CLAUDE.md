# span-margins: notes for Claude

NSE F&O and MCX SPAN margin website, live at https://margins.nextsession.in (also span-margins.pages.dev).
GitHub: 018sachu/span-margins, branch `main`. README.md has the features.

## Rules
- Ask before every commit or push.
- Never use, publish or commit real client position or margin files. Test website features with public SPAN data
  and made-up positions.
- Work on the website (`site/`) unless the desktop app is asked for. Don't build an exe.
- The `manual/` folder is private. Never type passwords.

## Where things are
- `build.py`: SPAN files -> `site/api/v1/` JSON and CSV (BOD vs BOD, Margin changes, history, ban).
- `site/js/app.js` (pages), `margin.js` (margin maths), `shortfall.js` (shortfall cut suggestions), `site/css/style.css`.
- `store/` processed summaries (MCX under `store/mcx/summaries/<date>_<snap>.json`); `inputs/mcx/` uploaded MCX files.
- `tools/mcx-inputs-repo/uploader/mcx_upload.py`: the PC uploader (MCX, plus NSE backup). Config and log in
  `%USERPROFILE%\.mcx_uploader`.

## Working
- `git pull --rebase` first: bots and the MCX uploader also commit.
- Tests: `python -W ignore -m unittest discover tests`; JS syntax: `node --check site/js/app.js`.
- A push to `main` builds and deploys to Cloudflare; live in about 4 minutes. After an MCX upload, about 6 minutes.
- Don't stamp assets by hand: `tools/stamp_assets.py` runs at publish time.

## MCX facts
- Each MCX expiry has its own futures price and price scan. SPAN % is that contract's SPAN / its own price
  (not the file's underlying-level figures).
- SPAN files round to whole rupees per unit, so SPAN % can differ slightly from MCX's Daily Margin "Initial Margin %".
- MCX's last file of a day (23:59) already carries the next morning's figures, so "no change" early in a day is normal.
- In a contract's tender/delivery period the margin jumps; history skips to the next contract (`skipDelivery`).

## Keeping queries cheap
Answer checks without code changes unless asked. Read only the files the question needs.
