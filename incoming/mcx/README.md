# MCX files go here

MCX blocks downloads from cloud servers (GitHub, Cloudflare), so MCX's files reach the site through this folder.
Every upload here rebuilds and republishes the site within a couple of minutes.

**From a phone:** open this folder on github.com → **Add file → Upload files** → pick the files → **Commit changes**.

Files (from mcxccl.com → Risk Management):

- **Daily Span Risk Parameter File**: the zip, e.g. `mcxrpf-20261130-0300-01-i.zip` (begin of day is `-01-`)
- **Daily Margin**: the CSV, e.g. `DailyMargin_20261130140456.csv` (tender, additional, special, ELM and delivery margins)

Upload the newest of each; earlier files don't need to be re-uploaded. Keep the names MCX gives them.
Files from earlier days are removed automatically after each build (their history is kept in `store/mcx/summaries`).

**From a PC, automatically:** `scripts\push_mcx.bat` downloads them from your connection and pushes them here;
`scripts\schedule_mcx.bat` runs that every 30 minutes on weekdays.
