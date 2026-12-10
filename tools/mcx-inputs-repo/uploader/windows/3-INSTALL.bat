@echo off
title MCX uploader - step 3: run every 5 minutes
rem Needs administrator rights so it also runs when nobody is logged in: ask for them if we don't have them.
net session >nul 2>nul || (
  powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
  exit /b
)
cd /d "%~dp0"
call _python.bat || exit /b 1
%PY% mcx_upload.py install
echo.
echo Done. New MCX files in Downloads are now uploaded every 5 minutes, by themselves.
pause
