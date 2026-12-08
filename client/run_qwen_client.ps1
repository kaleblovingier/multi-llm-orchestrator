# Qwen thin client for the Windows laptop (Dell Inspiron 5577).
# Usage:
#   $env:HUB_URL = "https://your-hub-host"
#   $env:HUB_TOKEN = "the-qwen-local-bearer-token"
#   $env:OLLAMA_URL = "http://localhost:11434"   # default
#   $env:OLLAMA_MODEL = "qwen3.5:9b"             # change if your Ollama tag differs
#   .\run_qwen_client.ps1
#
# Ollama must already be running with the model pulled, e.g.:
#   ollama serve
#   ollama pull qwen3.5:9b

$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

function Import-DotEnv([string]$Path) {
    if (-not (Test-Path $Path)) { return }
    Get-Content $Path | ForEach-Object {
        $line = $_.Trim()
        if (-not $line -or $line.StartsWith("#") -or -not $line.Contains("=")) { return }
        $i = $line.IndexOf("=")
        $k = $line.Substring(0, $i).Trim()
        $v = $line.Substring($i + 1).Trim().Trim('"').Trim("'")
        if (-not [Environment]::GetEnvironmentVariable($k)) {
            [Environment]::SetEnvironmentVariable($k, $v)
        }
    }
}

Import-DotEnv (Join-Path $PSScriptRoot ".env")
Import-DotEnv (Join-Path (Split-Path $PSScriptRoot) ".env")

if (-not $env:HUB_URL) { $env:HUB_URL = "https://YOUR-HUB-HOST" }
if (-not $env:OLLAMA_URL) { $env:OLLAMA_URL = "http://localhost:11434" }
if (-not $env:OLLAMA_MODEL) { $env:OLLAMA_MODEL = "qwen3.5:9b" }
if (-not $env:QWEN_NUM_PREDICT) { $env:QWEN_NUM_PREDICT = "200" }

if (-not $env:HUB_TOKEN) {
    Write-Error "Set HUB_TOKEN to the laptop bearer token (hub HUB_CLIENTS qwen_local entry)."
}

$python = Get-Command python -ErrorAction SilentlyContinue
if (-not $python) {
    Write-Error "Python 3.11+ is required on PATH."
}

Write-Host "Starting Qwen thin client."
Write-Host "  Hub:    $env:HUB_URL"
Write-Host "  Ollama: $env:OLLAMA_URL  model $env:OLLAMA_MODEL"
python qwen_client.py
