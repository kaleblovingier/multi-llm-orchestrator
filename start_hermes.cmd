@echo off
setlocal
cd /d "%~dp0"
if not exist logs mkdir logs
if not exist "%LOCALAPPDATA%\hermes\bin\hermes.exe" (
  echo Hermes is not installed; skipping hermes wrapper
  exit /b 0
)
powershell -NoProfile -Command "$p = Get-CimInstance Win32_Process | Where-Object { $_.Name -match 'python' -and $_.CommandLine -and ($_.CommandLine -like '*wrappers.hermes*' -or $_.CommandLine -like '*wrappers\\hermes.py*') }; if ($p) { exit 0 } else { exit 1 }"
if %ERRORLEVEL%==0 (
  echo hermes wrapper already running
  exit /b 0
)
".venv\Scripts\python.exe" -m wrappers.hermes >> "logs\hermes.out.log" 2>> "logs\hermes.err.log"
