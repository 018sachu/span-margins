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

## The Next Session suite (nextsession.in)
Four sites share one look and one theme. Changes to the shared parts go in all four.
- nextsession.in: homepage, a Cloudflare Worker `nextsession-home`, not in any repo. The owner deploys it by uploading a
  zip (index.html, theme.js, _headers, favicons, robots.txt, sitemap.xml) in Workers & Pages -> nextsession-home.
  To change it, ask the owner for the current files or the zip.
- brief.nextsession.in: 018sachu/nextsession (generated `index.html`; edit `template.html` or `data/`, then `python3 build.py`).
- margins.nextsession.in: this repo. scanner.nextsession.in: 018sachu/pump-dump-scanner.
- Look: white `#ffffff`, warm grey `#faf8f5`, ink `#16140f`, hairlines `#ece8e1`, accent orange `#e8590c` / `#c2410c`.
  Dark: `#0c0b0a`, ink `#efece6`, accent `#fb8a3c`. Serif headings, system sans body, mono labels, no Google Fonts.
- Header: Next Session logo (lime tile, green line, coral dot) linking to https://nextsession.in/, then the tool's own
  logo ("S." here) and a round moon/sun theme button on the right.
- Theme: one choice for all sites in the `ns-theme` cookie on `.nextsession.in` (default light), set in `site/js/theme.js`.
  Keep the cookie name and logic identical in all four sites.
- After a CSS change, bump `style.css?v=N` in `site/index.html` (Cloudflare and browsers cache it).
- Each repo has its own CLAUDE.md with its rules.

## Keeping queries cheap
Answer checks without code changes unless asked. Read only the files the question needs.
