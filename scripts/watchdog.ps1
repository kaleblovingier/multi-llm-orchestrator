# Restart hub / qwen / gemini / muse_code / hermes / copilot / cloudflared / ollama if they go down.
# Checks about every 60 seconds, never restart-loops a component faster than
# once per 2 minutes, and logs to logs\watchdog.log. Never prints secrets.
#
# Started hidden by start_all.bat / start_watchdog.cmd. Single-instance via mutex.

Set-StrictMode -Version Latest
$ErrorActionPreference = "Continue"

$Root = Split-Path -Parent $PSScriptRoot
if (-not $Root) { $Root = (Get-Location).Path }
Set-Location $Root

$LogDir = Join-Path $Root "logs"
if (-not (Test-Path $LogDir)) { New-Item -ItemType Directory -Path $LogDir | Out-Null }
$LogPath = Join-Path $LogDir "watchdog.log"

$MutexName = "Global\MultiLlmOrchestratorWatchdog"
$created = $false
$mutex = New-Object System.Threading.Mutex($false, $MutexName, [ref]$created)
# WaitOne(0) fails if another instance already holds it.
if (-not $mutex.WaitOne(0)) {
  exit 0
}

function Write-Log {
  param([string]$Message)
  $ts = Get-Date -Format "yyyy-MM-dd HH:mm:ss zzz"
  $line = "{0} {1}" -f $ts, $Message
  try { Add-Content -Path $LogPath -Value $line -Encoding UTF8 } catch { }
}

function Get-MatchingProcesses {
  param([string]$Needle)
  try {
    return @(Get-CimInstance Win32_Process | Where-Object {
      $_.CommandLine -and ($_.CommandLine -like $Needle)
    })
  } catch {
    return @()
  }
}

function Test-ProcessLike {
  param([string]$Needle)
  return (@(Get-MatchingProcesses $Needle).Count -gt 0)
}

function Test-HubHealth {
  try {
    $resp = Invoke-WebRequest -Uri "http://127.0.0.1:8000/health" -UseBasicParsing -TimeoutSec 4
    return ([int]$resp.StatusCode -eq 200)
  } catch {
    return $false
  }
}

function Test-GeminiKey {
  $py = Join-Path $Root ".venv\Scripts\python.exe"
  $helper = Join-Path $Root "scripts\env_key_set.py"
  if (-not (Test-Path $py) -or -not (Test-Path $helper)) { return $false }
  try {
    & $py $helper GEMINI_API_KEY | Out-Null
    return ($LASTEXITCODE -eq 0)
  } catch {
    return $false
  }
}

function Start-HiddenCmd {
  param([string]$FileName)
  $path = Join-Path $Root $FileName
  if (-not (Test-Path $path)) {
    Write-Log ("{0}: start script missing at {1}" -f $FileName, $path)
    return
  }
  $si = New-Object System.Diagnostics.ProcessStartInfo
  $si.FileName = "cmd.exe"
  $si.Arguments = "/c `"$path`""
  $si.WorkingDirectory = $Root
  $si.WindowStyle = [System.Diagnostics.ProcessWindowStyle]::Hidden
  $si.CreateNoWindow = $true
  $si.UseShellExecute = $true
  try {
    [void][System.Diagnostics.Process]::Start($si)
  } catch {
    Write-Log ("{0}: failed to start ({1})" -f $FileName, $_.Exception.Message)
  }
}


function Test-OllamaHealth {
  try {
    $resp = Invoke-WebRequest -Uri "http://127.0.0.1:11434/api/tags" -UseBasicParsing -TimeoutSec 4
    return ([int]$resp.StatusCode -eq 200)
  } catch {
    return $false
  }
}

function Start-OllamaServe {
  $exe = Join-Path $env:LOCALAPPDATA "Programs\Ollama\ollama.exe"
  if (-not (Test-Path $exe)) {
    Write-Log ("ollama: exe missing at {0}" -f $exe)
    return
  }
  $si = New-Object System.Diagnostics.ProcessStartInfo
  $si.FileName = $exe
  $si.Arguments = "serve"
  $si.WorkingDirectory = Split-Path -Parent $exe
  $si.WindowStyle = [System.Diagnostics.ProcessWindowStyle]::Hidden
  $si.CreateNoWindow = $true
  $si.UseShellExecute = $true
  try {
    [void][System.Diagnostics.Process]::Start($si)
  } catch {
    Write-Log ("ollama: failed to start ({0})" -f $_.Exception.Message)
  }
}

$lastRestart = @{
  hub = [datetime]::MinValue
  qwen = [datetime]::MinValue
  gemini = [datetime]::MinValue
  muse_code = [datetime]::MinValue
  hermes = [datetime]::MinValue
  copilot = [datetime]::MinValue
  cloudflared = [datetime]::MinValue
  ollama = [datetime]::MinValue
}
$backoff = [TimeSpan]::FromMinutes(2)
$checkSeconds = 60
$loggedGeminiSkip = $false
$hubFails = 0
$hubHangLimit = 5   # consecutive failed health checks (about 5 minutes) before a running hub is treated as hung

# Keep the log small: if it passes 1 MB, keep only the last 500 lines.
try {
  if ((Test-Path $LogPath) -and ((Get-Item $LogPath).Length -gt 1MB)) {
    $keep = Get-Content $LogPath -Tail 500
    Set-Content -Path $LogPath -Value $keep -Encoding UTF8
  }
} catch { }

Write-Log "watchdog started"

try {
  # Give start_all.bat a moment to launch siblings before the first check,
  # so we do not race a still-binding hub and launch a second copy.
  Start-Sleep -Seconds 10
  while ($true) {
    $now = Get-Date

    # Hub: only start if health is down AND no uvicorn process is already running
    # (the start script also no-ops when port 8000 is already listening).
    $hubHealth = Test-HubHealth
    $hubProc = Test-ProcessLike "*uvicorn*hub.main:app*"
    if ($hubHealth) { $hubFails = 0 }
    if (-not $hubHealth) {
      if ($hubProc) {
        $hubFails++
        Write-Log ("hub: process running but /health failed ({0} in a row)" -f $hubFails)
        if ($hubFails -ge $hubHangLimit -and (($now - $lastRestart["hub"]) -ge $backoff)) {
          # A single slow check is normal; several in a row means the hub is hung. Kill and restart it.
          Write-Log "hub: hung, stopping the hub process and restarting"
          foreach ($p in (Get-MatchingProcesses "*uvicorn*hub.main:app*")) {
            try { Stop-Process -Id $p.ProcessId -Force -ErrorAction Stop } catch { }
          }
          Start-Sleep -Seconds 3
          Start-HiddenCmd "start_hub.cmd"
          $lastRestart["hub"] = $now
          $hubFails = 0
        }
      } elseif (($now - $lastRestart["hub"]) -lt $backoff) {
        Write-Log "hub: down, backoff (min 2 minutes between restarts)"
      } else {
        Write-Log "hub: down, restarting via start_hub.cmd"
        Start-HiddenCmd "start_hub.cmd"
        $lastRestart["hub"] = $now
      }
    }

    if (-not (Test-ProcessLike "*qwen_client.py*")) {
      if (($now - $lastRestart["qwen"]) -lt $backoff) {
        Write-Log "qwen: down, backoff (min 2 minutes between restarts)"
      } else {
        Write-Log "qwen: down, restarting via start_qwen.cmd"
        Start-HiddenCmd "start_qwen.cmd"
        $lastRestart["qwen"] = $now
      }
    }

    $geminiProc = (Test-ProcessLike "*wrappers.gemini*") -or (Test-ProcessLike "*wrappers\gemini.py*") -or (Test-ProcessLike "*wrappers/gemini.py*")
    if (-not $geminiProc) {
      if (-not (Test-GeminiKey)) {
        if (-not $loggedGeminiSkip) {
          Write-Log "gemini: skipped (GEMINI_API_KEY not set)"
          $loggedGeminiSkip = $true
        }
      } elseif (($now - $lastRestart["gemini"]) -lt $backoff) {
        Write-Log "gemini: down, backoff (min 2 minutes between restarts)"
      } else {
        Write-Log "gemini: down, restarting via start_gemini.cmd"
        Start-HiddenCmd "start_gemini.cmd"
        $lastRestart["gemini"] = $now
        $loggedGeminiSkip = $false
      }
    } else {
      $loggedGeminiSkip = $false
    }

    $museInstalled = Test-Path (Join-Path $env:LOCALAPPDATA "Programs\muse\muse.cmd")
    if ($museInstalled -and -not ((Test-ProcessLike "*wrappers.muse_code*") -or (Test-ProcessLike "*wrappers\muse_code.py*"))) {
      if (($now - $lastRestart["muse_code"]) -lt $backoff) {
        Write-Log "muse_code: down, backoff (min 2 minutes between restarts)"
      } else {
        Write-Log "muse_code: down, restarting via start_muse_code.cmd"
        Start-HiddenCmd "start_muse_code.cmd"
        $lastRestart["muse_code"] = $now
      }
    }

    $hermesInstalled = Test-Path (Join-Path $env:LOCALAPPDATA "hermes\bin\hermes.exe")
    if ($hermesInstalled -and -not ((Test-ProcessLike "*wrappers.hermes*") -or (Test-ProcessLike "*wrappers\hermes.py*"))) {
      if (($now - $lastRestart["hermes"]) -lt $backoff) {
        Write-Log "hermes: down, backoff (min 2 minutes between restarts)"
      } else {
        Write-Log "hermes: down, restarting via start_hermes.cmd"
        Start-HiddenCmd "start_hermes.cmd"
        $lastRestart["hermes"] = $now
      }
    }


    $copilotInstalled = Test-Path (Join-Path $env:APPDATA "npm\copilot.cmd")
    if ($copilotInstalled -and -not ((Test-ProcessLike "*wrappers.copilot*") -or (Test-ProcessLike "*wrappers\copilot.py*"))) {
      if (($now - $lastRestart["copilot"]) -lt $backoff) {
        Write-Log "copilot: down, backoff (min 2 minutes between restarts)"
      } else {
        Write-Log "copilot: down, restarting via start_copilot.cmd"
        Start-HiddenCmd "start_copilot.cmd"
        $lastRestart["copilot"] = $now
      }
    }

    if (-not (Test-OllamaHealth)) {
      $ollamaServe = Test-ProcessLike "*ollama.exe*serve*"
      if ($ollamaServe) {
        Write-Log "ollama: serve process running but port 11434 did not answer"
      } elseif (($now - $lastRestart["ollama"]) -lt $backoff) {
        Write-Log "ollama: down, backoff (min 2 minutes between restarts)"
      } else {
        Write-Log "ollama: down, starting ollama serve"
        Start-OllamaServe
        $lastRestart["ollama"] = $now
      }
    }

    $tunnelProc = $false
    try {
      $tunnelProc = @(Get-CimInstance Win32_Process | Where-Object {
        $_.Name -match "cloudflared" -and $_.CommandLine -and ($_.CommandLine -like "*tunnel*")
      }).Count -gt 0
    } catch {
      $tunnelProc = Test-ProcessLike "*cloudflared*tunnel*"
    }
    if (-not $tunnelProc) {
      if (($now - $lastRestart["cloudflared"]) -lt $backoff) {
        Write-Log "cloudflared: down, backoff (min 2 minutes between restarts)"
      } else {
        Write-Log "cloudflared: down, restarting via start_tunnel.cmd"
        Start-HiddenCmd "start_tunnel.cmd"
        $lastRestart["cloudflared"] = $now
      }
    }

    Start-Sleep -Seconds $checkSeconds
  }
} finally {
  try { $mutex.ReleaseMutex() } catch { }
  try { $mutex.Dispose() } catch { }
  Write-Log "watchdog stopped"
}
