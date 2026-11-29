@echo off
REM Fetch the latest NSE files, rebuild the data, and optionally publish or preview.
REM   scripts\run_daily.bat           fetch + build
REM   scripts\run_daily.bat deploy    fetch + build + publish to Cloudflare
REM   scripts\run_daily.bat serve     fetch + build + preview on http://localhost:8000
REM Output is also appended to logs\run.log.
cd /d "%~dp0.."
if not exist logs mkdir logs
echo ==== %date% %time% ==== >> logs\run.log
python fetch_nse.py --lots >> logs\run.log 2>&1
python build.py >> logs\run.log 2>&1
if errorlevel 1 (
  echo Build failed, see logs\run.log
  exit /b 1
)
if /i "%1"=="deploy" (
  call npx wrangler deploy >> logs\run.log 2>&1
  if errorlevel 1 (
    echo Deploy FAILED, see logs\run.log. If not logged in, run: npx.cmd wrangler login
    echo ==== Deploy FAILED ==== >> logs\run.log
    exit /b 1
  )
  echo Deployed. See logs\run.log
)
if /i "%1"=="serve" (
  echo Open http://localhost:8000
  python -m http.server 8000 --directory site
)
