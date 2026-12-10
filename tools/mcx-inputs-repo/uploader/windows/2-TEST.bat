@echo off
title MCX uploader - step 2: test upload
cd /d "%~dp0"
call _python.bat || exit /b 1
echo Download any MCX SPAN file into your Downloads folder first.
echo.
%PY% mcx_upload.py once
echo.
echo If it says "uploaded", it works: run 3-INSTALL.bat next.
pause
