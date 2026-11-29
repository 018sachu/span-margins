@echo off
REM Creates a Windows scheduled task that runs scripts\run_daily.bat deploy
REM every 30 minutes from 09:00 to 19:00, Monday to Friday.
REM Remove it with:  schtasks /Delete /TN "SPAN Margins" /F
set BAT=%~dp0run_daily.bat
schtasks /Create /F /TN "SPAN Margins" /TR "\"%BAT%\" deploy" /SC WEEKLY /D MON,TUE,WED,THU,FRI /ST 09:00 /RI 30 /DU 10:00
if errorlevel 1 (echo Could not create the task.) else (echo Scheduled: weekdays every 30 min, 09:00-19:00. Logs in logs\run.log)
