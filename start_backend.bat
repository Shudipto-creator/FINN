@echo off
setlocal
cd /d "%~dp0"

set "PYTHON=.venv\Scripts\python.exe"
if not exist "%PYTHON%" set "PYTHON=venv\Scripts\python.exe"
if not exist "%PYTHON%" set "PYTHON=banking-agent\.venv\Scripts\python.exe"
if not exist "%PYTHON%" (
  echo No project virtual environment was found. Create one and install requirements.txt.
  exit /b 1
)

rem okgate launches its bank upstream with the bare command `python`
rem (banking-agent/okgate.yaml), so the gate venv must come first on PATH.
if exist "banking-agent\.venv\Scripts\python.exe" set "PATH=%CD%\banking-agent\.venv\Scripts;%PATH%"

rem Reuse KEY_PASSPHRASE from app/.env so the encrypted signing key can be
rem decrypted; an explicit process-level value always wins.
if not defined KEY_PASSPHRASE (
  for /f "usebackq tokens=1,* delims==" %%A in ("app\.env") do (
    if "%%A"=="KEY_PASSPHRASE" set "KEY_PASSPHRASE=%%B"
  )
)
if not defined KEY_PASSPHRASE (
  echo KEY_PASSPHRASE is missing from app/.env.
  exit /b 1
)

"%PYTHON%" -m uvicorn app.main:app --host 127.0.0.1 --port 8000
