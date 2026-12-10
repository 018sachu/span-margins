@echo off
title MCX uploader - stop the automatic upload
cd /d "%~dp0"
call _python.bat || exit /b 1
%PY% mcx_upload.py uninstall
pause
