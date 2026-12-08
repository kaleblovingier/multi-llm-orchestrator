@echo off
setlocal
cd /d "%~dp0"
if not exist logs mkdir logs

set "CF="
where cloudflared >nul 2>&1 && set "CF=cloudflared"
if not defined CF if exist "bin\cloudflared.exe" set "CF=%~dp0bin\cloudflared.exe"
if not defined CF (
  echo cloudflared not found. Install with winget or place bin\cloudflared.exe
  exit /b 1
)

powershell -NoProfile -Command "$p = Get-CimInstance Win32_Process | Where-Object { $_.Name -match 'cloudflared' -and $_.CommandLine -and ($_.CommandLine -like '*tunnel*') }; if ($p) { exit 0 } else { exit 1 }"
if %ERRORLEVEL%==0 (
  echo cloudflared tunnel already running
  exit /b 0
)

type nul > "logs\tunnel.out.log"
type nul > "logs\tunnel.err.log"

REM Permanent named tunnel (hub.lovingier.com) when a token is present.
if exist "tunnel_token.txt" (
  set /p TUNNEL_TOKEN=<"tunnel_token.txt"
  >"hub_url.txt" echo https://hub.lovingier.com
  "%CF%" tunnel --no-autoupdate run >> "logs\tunnel.out.log" 2>> "logs\tunnel.err.log"
  exit /b
)

REM Fallback: temporary quick tunnel, URL captured by the watcher.
powershell -NoProfile -Command "$p = Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -and ($_.CommandLine -like '*watch_tunnel_url.py*') }; if ($p) { exit 0 } else { exit 1 }"
if %ERRORLEVEL% neq 0 (
  start "multi-llm-tunnel-url" /MIN "%~dp0.venv\Scripts\python.exe" "%~dp0scripts\watch_tunnel_url.py"
)
"%CF%" tunnel --url http://127.0.0.1:8000 --no-autoupdate >> "logs\tunnel.out.log" 2>> "logs\tunnel.err.log"
