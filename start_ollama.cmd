@echo off
setlocal
cd /d "%~dp0"
set "OLLAMA_EXE=%LOCALAPPDATA%\Programs\Ollama\ollama.exe"
if not exist "%OLLAMA_EXE%" (
  echo ollama: exe missing
  exit /b 0
)
powershell -NoProfile -ExecutionPolicy Bypass -Command "try { $r = Invoke-WebRequest -Uri 'http://127.0.0.1:11434/api/tags' -UseBasicParsing -TimeoutSec 3; if ([int]$r.StatusCode -eq 200) { exit 0 } else { exit 1 } } catch { exit 1 }"
if %ERRORLEVEL%==0 (
  echo ollama: already listening
  exit /b 0
)
start "ollama-serve" /MIN "%OLLAMA_EXE%" serve
echo ollama: starting serve
