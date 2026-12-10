@echo off
setlocal
cd /d "%~dp0"
title StockPulse

rem ---- find Python ----
set "PY="
where py >nul 2>nul && set "PY=py -3"
if not defined PY ( where python >nul 2>nul && set "PY=python" )
if not defined PY (
  echo.
  echo Python is not installed. Get it from https://www.python.org/downloads/
  echo During install, tick "Add python.exe to PATH", then run this file again.
  pause
  exit /b 1
)

rem ---- create the environment and install packages (repeats until it succeeds) ----
if not exist ".venv\Scripts\python.exe" (
  echo Creating a Python environment...
  %PY% -m venv .venv || ( echo Could not create the environment. & pause & exit /b 1 )
)
if not exist ".venv\installed.ok" (
  echo Installing packages, this takes a minute the first time...
  ".venv\Scripts\python.exe" -m pip install --upgrade pip >nul
  ".venv\Scripts\python.exe" -m pip install -r requirements.txt || ( echo Package install failed, see the message above. & pause & exit /b 1 )
  echo ok> ".venv\installed.ok"
)
if not exist ".env" copy ".env.example" ".env" >nul

if /i "%~1"=="check" (
  ".venv\Scripts\python.exe" check.py
  pause
  exit /b
)

".venv\Scripts\python.exe" main.py %*
echo.
echo StockPulse stopped. If you saw an error above, send it over.
pause
