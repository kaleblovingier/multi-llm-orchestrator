@echo off
setlocal
cd /d "%~dp0"
if not exist logs mkdir logs
powershell -NoProfile -Command "try { $c = New-Object Net.Sockets.TcpClient; $iar = $c.BeginConnect('127.0.0.1',8000,$null,$null); $ok = $iar.AsyncWaitHandle.WaitOne(400); if ($ok) { $c.EndConnect($iar) | Out-Null; $c.Close(); exit 0 } else { $c.Close(); exit 1 } } catch { exit 1 }"
if %ERRORLEVEL%==0 (
  echo hub already listening on 127.0.0.1:8000
  exit /b 0
)
".venv\Scripts\python.exe" -m uvicorn hub.main:app --host 127.0.0.1 --port 8000 --log-level info >> "logs\hub.out.log" 2>> "logs\hub.err.log"
