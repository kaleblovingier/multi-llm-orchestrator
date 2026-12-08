@echo off
setlocal
cd /d "%~dp0"
if not exist logs mkdir logs
if not exist "%APPDATA%\npm\copilot.cmd" (
  echo Copilot CLI is not installed; skipping copilot wrapper
  exit /b 0
)
powershell -NoProfile -Command "$p = Get-CimInstance Win32_Process | Where-Object { $_.Name -match 'python' -and $_.CommandLine -and ($_.CommandLine -like '*wrappers.copilot*' -or $_.CommandLine -like '*wrappers\\copilot.py*') }; if ($p) { exit 0 } else { exit 1 }"
if %ERRORLEVEL%==0 (
  echo copilot wrapper already running
  exit /b 0
)
".venv\Scripts\python.exe" -m wrappers.copilot >> "logs\copilot.out.log" 2>> "logs\copilot.err.log"
