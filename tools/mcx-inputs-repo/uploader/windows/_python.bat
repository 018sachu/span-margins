@echo off
rem Finds Python: "py" launcher first, then "python". Sets PY, or explains what to install.
set PY=
where py >nul 2>nul && set PY=py -3
if not defined PY where python >nul 2>nul && set PY=python
if not defined PY (
  echo.
  echo Python is not installed. Install it from https://www.python.org/downloads/
  echo During install, tick "Add python.exe to PATH". Then run this file again.
  echo.
  pause
  exit /b 1
)
set GITOK=
where git >nul 2>nul && set GITOK=1
if exist "C:\Program Files\Git\cmd\git.exe" set GITOK=1
if exist "C:\Program Files (x86)\Git\cmd\git.exe" set GITOK=1
if not defined GITOK (
  echo.
  echo Git is not installed. Install Git for Windows from https://git-scm.com/download/win
  echo The default options are fine. Then run this file again.
  echo.
  pause
  exit /b 1
)
exit /b 0
