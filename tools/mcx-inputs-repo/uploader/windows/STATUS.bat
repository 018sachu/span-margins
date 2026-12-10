@echo off
title MCX uploader - status
cd /d "%~dp0"
call _python.bat || exit /b 1
%PY% mcx_upload.py status
pause
