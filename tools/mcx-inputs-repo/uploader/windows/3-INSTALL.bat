@echo off
title MCX uploader - step 3: run every 5 minutes
cd /d "%~dp0"
call _python.bat || exit /b 1
%PY% mcx_upload.py install
echo.
echo Done. New MCX files in Downloads are now uploaded every 5 minutes, by themselves.
pause
