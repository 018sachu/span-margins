@echo off
title MCX uploader - stop the automatic upload
net session >nul 2>nul || (
  powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
  exit /b
)
cd /d "%~dp0"
call _python.bat || exit /b 1
%PY% mcx_upload.py uninstall
pause
