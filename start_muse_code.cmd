@echo off
setlocal
cd /d "%~dp0"
if not exist logs mkdir logs
if not exist "%LOCALAPPDATA%\Programs\muse\muse.cmd" (
  echo Muse is not installed; skipping muse_code wrapper
  exit /b 0
)
powershell -NoProfile -Command "$p = Get-CimInstance Win32_Process | Where-Object { $_.Name -match 'python' -and $_.CommandLine -and ($_.CommandLine -like '*wrappers.muse_code*' -or $_.CommandLine -like '*wrappers\\muse_code.py*') }; if ($p) { exit 0 } else { exit 1 }"
if %ERRORLEVEL%==0 (
  echo muse_code wrapper already running
  exit /b 0
)
".venv\Scripts\python.exe" -m wrappers.muse_code >> "logs\muse_code.out.log" 2>> "logs\muse_code.err.log"
