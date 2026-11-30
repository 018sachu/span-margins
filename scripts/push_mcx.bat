@echo off
REM Download today's MCX files on this PC and push them to GitHub (incoming\mcx), which rebuilds the site.
REM MCX blocks cloud servers, so this has to run on your own connection.
REM Needs Python and Git, and this folder cloned from GitHub with push access (git push works without a prompt).
REM Output is appended to logs\mcx.log.
cd /d "%~dp0.."
if not exist logs mkdir logs
echo ==== %date% %time% ==== >> logs\mcx.log
git pull --rebase --quiet >> logs\mcx.log 2>&1
python fetch_mcx.py >> logs\mcx.log 2>&1
git add incoming/mcx
git diff --cached --quiet
if not errorlevel 1 (
  echo No new MCX files. >> logs\mcx.log
  exit /b 0
)
git commit -q -m "mcx: new files %date% %time%" >> logs\mcx.log 2>&1
git push -q >> logs\mcx.log 2>&1
if errorlevel 1 (
  echo Push FAILED, see logs\mcx.log
  exit /b 1
)
echo Pushed new MCX files; the site rebuilds in a couple of minutes.
