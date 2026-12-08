@echo off
setlocal
cd /d "%~dp0"
if not exist logs mkdir logs
powershell -NoProfile -Command "$p = Get-CimInstance Win32_Process | Where-Object { $_.Name -match 'python' -and $_.CommandLine -and ($_.CommandLine -like '*qwen_client.py*') }; if ($p) { exit 0 } else { exit 1 }"
if %ERRORLEVEL%==0 (
  echo qwen client already running
  exit /b 0
)
".venv\Scripts\python.exe" client\qwen_client.py >> "logs\qwen.out.log" 2>> "logs\qwen.err.log"
