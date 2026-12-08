@echo off
setlocal
cd /d "%~dp0"

REM Optional: load a .env sitting next to this script (HUB_URL, HUB_TOKEN, OLLAMA_URL, OLLAMA_MODEL).
if exist ".env" (
  for /f "usebackq eol=# tokens=1,* delims==" %%A in (".env") do (
    if not "%%A"=="" set "%%A=%%B"
  )
)
if exist "..\.env" (
  for /f "usebackq eol=# tokens=1,* delims==" %%A in ("..\.env") do (
    if not "%%A"=="" if not defined %%A set "%%A=%%B"
  )
)

if "%HUB_URL%"=="" set "HUB_URL=https://YOUR-HUB-HOST"
if "%OLLAMA_URL%"=="" set "OLLAMA_URL=http://localhost:11434"
if "%OLLAMA_MODEL%"=="" set "OLLAMA_MODEL=qwen3.5:9b"
if "%QWEN_NUM_PREDICT%"=="" set "QWEN_NUM_PREDICT=200"

if "%HUB_TOKEN%"=="" (
  echo Set HUB_TOKEN to the laptop bearer token from the hub .env ^(HUB_CLIENTS qwen_local entry^).
  exit /b 1
)

where python >nul 2>&1
if errorlevel 1 (
  echo Python 3.11+ is required on PATH.
  exit /b 1
)

echo Starting Qwen thin client.
echo   Hub:    %HUB_URL%
echo   Ollama: %OLLAMA_URL%  model %OLLAMA_MODEL%
python qwen_client.py
