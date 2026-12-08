@echo off
setlocal
cd /d "%~dp0"
if not exist logs mkdir logs
".venv\Scripts\python.exe" scripts\env_key_set.py GEMINI_API_KEY
if %ERRORLEVEL% neq 0 (
  echo GEMINI_API_KEY not set; skipping gemini wrapper
  exit /b 0
)
powershell -NoProfile -Command "$p = Get-CimInstance Win32_Process | Where-Object { $_.Name -match 'python' -and $_.CommandLine -and ($_.CommandLine -like '*wrappers.gemini*' -or $_.CommandLine -like '*wrappers\\gemini.py*') }; if ($p) { exit 0 } else { exit 1 }"
if %ERRORLEVEL%==0 (
  echo gemini wrapper already running
  exit /b 0
)
".venv\Scripts\python.exe" -m wrappers.gemini >> "logs\gemini.out.log" 2>> "logs\gemini.err.log"
