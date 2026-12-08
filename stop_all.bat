@echo off
setlocal
echo Stopping local hub, wrappers, Cloudflare tunnel, and watchdog...
powershell -NoProfile -Command "$needles = @('*uvicorn*hub.main:app*','*qwen_client.py*','*wrappers.gemini*','*wrappers.muse_code*','*wrappers.hermes*','*wrappers.copilot*','*watch_tunnel_url.py*','*watchdog.ps1*','*cloudflared*'); $procs = Get-CimInstance Win32_Process | Where-Object { $cl = $_.CommandLine; $cl -and ($needles | Where-Object { $cl -like $_ }) }; if (-not $procs) { Write-Host 'no matching processes' } else { $procs | ForEach-Object { Write-Host ('stopping pid ' + $_.ProcessId); Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue } }"
echo Done.
