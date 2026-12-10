@echo off
title MCX uploader - step 1: setup
cd /d "%~dp0"
call _python.bat || exit /b 1
%PY% mcx_upload.py setup
echo.
echo ================================================================
echo  Copy the line above that starts with  ssh-ed25519  (the whole line)
echo  and send it to the owner. Then wait until they say the key is added,
echo  and run  2-TEST.bat
echo ================================================================
pause
