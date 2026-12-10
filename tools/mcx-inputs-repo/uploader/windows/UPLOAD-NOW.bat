@echo off
title MCX uploader - upload now
cd /d "%~dp0"
call _python.bat || exit /b 1
%PY% mcx_upload.py once
pause
