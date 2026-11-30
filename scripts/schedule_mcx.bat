@echo off
REM Creates a Windows scheduled task that runs scripts\push_mcx.bat every 30 minutes,
REM 08:00 to 23:30, Monday to Friday (MCX trades until late evening).
REM Remove it with:  schtasks /Delete /TN "SPAN Margins MCX" /F
set BAT=%~dp0push_mcx.bat
schtasks /Create /F /TN "SPAN Margins MCX" /TR "\"%BAT%\"" /SC WEEKLY /D MON,TUE,WED,THU,FRI /ST 08:00 /RI 30 /DU 15:30
if errorlevel 1 (echo Could not create the task.) else (echo Scheduled: weekdays every 30 min, 08:00-23:30. Logs in logs\mcx.log)
