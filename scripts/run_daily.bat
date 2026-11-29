@echo off
REM Download the latest SPAN and lot-size files, then rebuild the site data.
REM   scripts\run_daily.bat          fetch + build
REM   scripts\run_daily.bat serve    fetch + build, then preview on http://localhost:8000
cd /d "%~dp0.."
python fetch_nse.py --lots
python build.py
if /i "%1"=="serve" (
  echo Open http://localhost:8000
  python -m http.server 8000 --directory site
)
