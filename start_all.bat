@echo off
rem Double-click launcher for the full CASHFLOW stack.
rem Usage: start_all.bat [--status | --stop]
setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
  echo ERROR: .venv is missing.
  echo Create it with Python 3.11 and install requirements-base.txt first.
  pause
  exit /b 1
)

".venv\Scripts\python.exe" start_all.py %*
if errorlevel 1 (
  echo.
  echo One or more services failed to start. Check the logs\ directory.
  pause
)
