@echo off
REM Atom - paper trading on this PC (Windows). Double-click to start; Ctrl+C to stop.
setlocal
cd /d "%~dp0"

set "PY="
where py >nul 2>nul && set "PY=py -3"
if not defined PY (where python >nul 2>nul && set "PY=python")
if not defined PY (
  echo Python 3.12 or newer is required: https://www.python.org/downloads/
  echo During installation tick "Add python.exe to PATH".
  pause
  exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
  echo Creating the Python environment in .venv ...
  %PY% -m venv .venv || (echo Could not create .venv & pause & exit /b 1)
)

REM Install or update dependencies when pyproject.toml changed since the last install.
for /f %%H in ('certutil -hashfile pyproject.toml SHA256 ^| findstr /v ":"') do set "HASH=%%H"
set "STAMP="
if exist ".venv\atom_installed.txt" set /p STAMP=<".venv\atom_installed.txt"
if not "%HASH%"=="%STAMP%" (
  echo Installing dependencies ...
  ".venv\Scripts\python.exe" -m pip install --upgrade pip >nul
  ".venv\Scripts\python.exe" -m pip install -e ".[dashboard]" || (echo Dependency installation failed & pause & exit /b 1)
  > ".venv\atom_installed.txt" echo %HASH%
)

".venv\Scripts\python.exe" -m atomtrader.local %*
pause
