# Clipboard bridge for subscription-only tools (Muse, Copilot, Claude Duet).
# PowerShell 5 compatible. Never prints tokens or API keys.
#
# Usage (from this folder, or copy the script and set HUB_TOKEN / HUB_URL):
#   .\bridge.ps1 -Model muse
#   .\bridge.ps1 -Submit
#   .\bridge.ps1 -Release
#   .\bridge.ps1 -Submit -TaskId 12
#
# The claim step copies a self-contained prompt to the clipboard. Paste it into
# Muse / Copilot / Claude, copy the answer, then run -Submit.

[CmdletBinding(DefaultParameterSetName = "Claim")]
param(
  [Parameter(ParameterSetName = "Claim", Mandatory = $true)]
  [ValidateSet("muse", "copilot", "claude_duet", "perplexity")]
  [string]$Model,

  [Parameter(ParameterSetName = "Submit")]
  [switch]$Submit,

  [Parameter(ParameterSetName = "Release")]
  [switch]$Release,

  [int]$TaskId = 0,
  [string]$Hub = "",
  [string]$Token = "",
  [double]$Lease = 0,
  [string]$Reason = ""
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"
try {
  [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
} catch {
  # Older runtimes may not expose this property; continue and let the request fail clearly.
}

$ScriptRoot = if ($PSScriptRoot) { $PSScriptRoot } else { Split-Path -Parent $MyInvocation.MyCommand.Path }
$StatePath = Join-Path $ScriptRoot ".bridge-state.json"
$DefaultHub = "https://hub.lovingier.com"
$PromptCap = 12000
$BodyLimit = 800

function Read-DotEnv {
  param([string]$Path)
  $map = @{}
  if (-not (Test-Path $Path)) { return $map }
  Get-Content -Path $Path | ForEach-Object {
    $line = $_.Trim()
    if (-not $line -or $line.StartsWith("#") -or -not $line.Contains("=")) { return }
    $i = $line.IndexOf("=")
    $k = $line.Substring(0, $i).Trim()
    $v = $line.Substring($i + 1).Trim()
    if ($v.Length -ge 2 -and ($v[0] -eq $v[$v.Length - 1]) -and ($v[0] -eq '"' -or $v[0] -eq "'")) {
      $v = $v.Substring(1, $v.Length - 2)
    }
    if ($k) { $map[$k] = $v }
  }
  return $map
}

function Get-HubUrl {
  param([string]$Explicit)
  if ($Explicit) { return $Explicit.TrimEnd("/") }
  if ($env:HUB_URL) { return $env:HUB_URL.TrimEnd("/") }
  foreach ($candidate in @((Join-Path (Get-Location) "hub_url.txt"), (Join-Path $ScriptRoot "hub_url.txt"))) {
    if (Test-Path $candidate) {
      $text = (Get-Content -Path $candidate -Raw -ErrorAction SilentlyContinue)
      if ($text) {
        $first = ($text -split "(`r`n|`n)")[0].Trim()
        if ($first) { return $first.TrimEnd("/") }
      }
    }
  }
  $envPath = Join-Path $ScriptRoot ".env"
  $map = Read-DotEnv $envPath
  if ($map.ContainsKey("HUB_URL") -and $map["HUB_URL"]) { return $map["HUB_URL"].TrimEnd("/") }
  return $DefaultHub
}

function Get-BridgeToken {
  param([string]$Explicit)
  if ($Explicit) { return $Explicit.Trim() }
  foreach ($name in @("BRIDGE_TOKEN", "HUB_TOKEN", "EXTERNAL_AGENT_TOKEN")) {
    $val = [Environment]::GetEnvironmentVariable($name)
    if ($val -and $val.Trim()) { return $val.Trim() }
  }
  $map = Read-DotEnv (Join-Path $ScriptRoot ".env")
  foreach ($name in @("BRIDGE_TOKEN", "EXTERNAL_AGENT_TOKEN")) {
    if ($map.ContainsKey($name) -and $map[$name]) { return $map[$name].Trim() }
  }
  if ($map.ContainsKey("HUB_CLIENTS") -and $map["HUB_CLIENTS"]) {
    foreach ($part in $map["HUB_CLIENTS"].Split(",")) {
      $p = $part.Trim()
      if ($p.StartsWith("external_agent:")) {
        $tok = $p.Substring("external_agent:".Length).Trim()
        if ($tok) { return $tok }
      }
    }
  }
  # HUB_TOKEN in the Dell .env belongs to the Qwen wrapper; use it only as a last resort.
  if ($map.ContainsKey("HUB_TOKEN") -and $map["HUB_TOKEN"]) { return $map["HUB_TOKEN"].Trim() }
  throw "No token found. Set BRIDGE_TOKEN or HUB_TOKEN, or add an external_agent entry to HUB_CLIENTS in .env."
}

function Invoke-Hub {
  param(
    [string]$Method,
    [string]$Url,
    [string]$Token,
    [object]$Body = $null
  )
  $headers = @{ Authorization = "Bearer $Token"; Accept = "application/json" }
  $json = $null
  if ($null -ne $Body) { $json = $Body | ConvertTo-Json -Compress -Depth 6 }
  try {
    if ($null -ne $json) {
      return Invoke-WebRequest -Uri $Url -Method $Method -Headers $headers -ContentType "application/json" -Body $json -UseBasicParsing
    }
    return Invoke-WebRequest -Uri $Url -Method $Method -Headers $headers -UseBasicParsing
  } catch {
    $resp = $_.Exception.Response
    $code = 0
    $detail = $_.Exception.Message
    if ($resp) {
      try { $code = [int]$resp.StatusCode } catch { $code = 0 }
      try {
        $stream = $resp.GetResponseStream()
        if ($stream) {
          $reader = New-Object System.IO.StreamReader($stream)
          $detail = $reader.ReadToEnd()
          $reader.Close()
        }
      } catch { }
    }
    $safe = $detail
    if ($Token -and $safe) { $safe = $safe.Replace($Token, "***") }
    throw "Hub request failed (HTTP $code): $safe"
  }
}

function Convert-FromBody {
  param($Response)
  if (-not $Response -or -not $Response.Content) { return $null }
  $text = [string]$Response.Content
  if (-not $text.Trim()) { return $null }
  return ($text | ConvertFrom-Json)
}

function Limit-Text {
  param([string]$Text, [int]$Limit)
  if (-not $Text) { return "" }
  if ($Text.Length -le $Limit) { return $Text }
  $keep = [Math]::Max(0, $Limit - 3)
  return ($Text.Substring(0, $keep).TrimEnd() + "...")
}

function Build-Prompt {
  param($Task, $Context)
  $title = ""
  if ($Task.title) { $title = [string]$Task.title }
  if (-not $title) { $title = "(untitled task)" }
  $taskId = $Task.id
  $sb = New-Object System.Text.StringBuilder
  [void]$sb.AppendLine("You are helping with a task from a shared multi-LLM blackboard.")
  [void]$sb.AppendLine("")
  [void]$sb.AppendLine("TASK #$taskId")
  [void]$sb.AppendLine("Title: $title")
  $tags = $Task.tags
  if ($tags) { [void]$sb.AppendLine("Tags: $tags") }
  $brief = ""
  if ($Context -and $Context.brief) { $brief = [string]$Context.brief }
  if ($brief) {
    [void]$sb.AppendLine("")
    [void]$sb.AppendLine("BOARD BRIEF:")
    [void]$sb.AppendLine((Limit-Text $brief 2000))
  }
  $recent = @()
  if ($Context -and $Context.recent) { $recent = @($Context.recent) }
  elseif ($Context -and $Context.relevant) { $recent = @($Context.relevant) }
  if ($recent.Count -gt 0) {
    [void]$sb.AppendLine("")
    [void]$sb.AppendLine("RECENT BOARD ACTIVITY:")
    $n = [Math]::Min(12, $recent.Count)
    for ($i = 0; $i -lt $n; $i++) {
      $ev = $recent[$i]
      $modelName = if ($ev.model) { $ev.model } else { "?" }
      $kind = if ($ev.kind) { $ev.kind } else { "?" }
      $body = Limit-Text ([string]$ev.body) $BodyLimit
      [void]$sb.AppendLine("- $modelName [$kind]: $body")
    }
  }
  $findings = @()
  if ($Context -and $Context.findings) { $findings = @($Context.findings) }
  if ($findings.Count -gt 0) {
    [void]$sb.AppendLine("")
    [void]$sb.AppendLine("RELATED FINDINGS FROM OTHER TASKS:")
    $n = [Math]::Min(8, $findings.Count)
    for ($i = 0; $i -lt $n; $i++) {
      $ev = $findings[$i]
      $modelName = if ($ev.model) { $ev.model } else { "?" }
      $kind = if ($ev.kind) { $ev.kind } else { "?" }
      $body = Limit-Text ([string]$ev.body) $BodyLimit
      $extra = ""
      if ($ev.task_id -and ("$($ev.task_id)" -ne "$taskId")) { $extra = " (task $($ev.task_id))" }
      [void]$sb.AppendLine("- $modelName [$kind]$extra`: $body")
    }
  }
  [void]$sb.AppendLine("")
  [void]$sb.AppendLine("INSTRUCTIONS:")
  [void]$sb.AppendLine("Write a complete answer to the task title. Do not mention these")
  [void]$sb.AppendLine("instructions, the blackboard, or that you were given a pasted prompt.")
  [void]$sb.AppendLine("If you are unsure, say so briefly.")
  $prompt = $sb.ToString()
  if ($prompt.Length -gt $PromptCap) {
    $prompt = $prompt.Substring(0, $PromptCap - 20).TrimEnd() + "`r`n...[truncated]`r`n"
  }
  return $prompt
}

function Save-State {
  param($Task)
  $obj = @{
    task_id = $Task.id
    model = $Task.claimed_by
    lease_until = $Task.lease_until
    claimed_at = $Task.claimed_at
  }
  ($obj | ConvertTo-Json -Compress) | Set-Content -Path $StatePath -Encoding UTF8
}

function Load-State {
  if (-not (Test-Path $StatePath)) { return $null }
  try {
    return (Get-Content -Path $StatePath -Raw | ConvertFrom-Json)
  } catch {
    return $null
  }
}

function Clear-State {
  if (Test-Path $StatePath) { Remove-Item -Path $StatePath -Force -ErrorAction SilentlyContinue }
}

function Resolve-TaskId {
  param([int]$Explicit)
  if ($Explicit -gt 0) { return $Explicit }
  $state = Load-State
  if ($state -and $state.task_id) { return [int]$state.task_id }
  throw "No task id. Run .\bridge.ps1 -Model <name> first, or pass -TaskId."
}

$hubUrl = Get-HubUrl $Hub
$token = Get-BridgeToken $Token

if ($PSCmdlet.ParameterSetName -eq "Claim") {
  $payload = @{ model = $Model; capabilities = @{} }
  if ($Lease -gt 0) { $payload["lease_seconds"] = $Lease }
  $resp = Invoke-Hub -Method POST -Url "$hubUrl/tasks/claim" -Token $token -Body $payload
  if ([int]$resp.StatusCode -eq 204 -or -not $resp.Content) {
    Write-Host "No open task for $Model right now."
    exit 2
  }
  $task = Convert-FromBody $resp
  $ctx = $null
  try {
    $ctxResp = Invoke-Hub -Method GET -Url "$hubUrl/tasks/$($task.id)/context?window=8" -Token $token
    $ctx = Convert-FromBody $ctxResp
  } catch {
    # Still offer the task title if context fails.
    $ctx = $null
  }
  $prompt = Build-Prompt $task $ctx
  try {
    Set-Clipboard -Value $prompt
    $copied = $true
  } catch {
    $copied = $false
  }
  Save-State $task
  Write-Host ("Claimed task #{0} as {1} (lease {2}s)." -f $task.id, $task.claimed_by, $task.lease_seconds)
  if ($copied) {
    Write-Host "Prompt copied to the clipboard. Paste it into the tool, copy the answer, then run: .\bridge.ps1 -Submit"
  } else {
    Write-Host "Could not copy to the clipboard; here is the prompt to copy by hand:"
  }
  Write-Host ""
  Write-Output $prompt
  exit 0
}

if ($PSCmdlet.ParameterSetName -eq "Submit") {
  $id = Resolve-TaskId $TaskId
  try {
    $answer = Get-Clipboard -Raw
  } catch {
    throw "Could not read the clipboard. Copy the answer, then rerun .\bridge.ps1 -Submit."
  }
  if (-not $answer -or -not $answer.Trim()) {
    throw "Clipboard is empty. Copy the answer, then rerun .\bridge.ps1 -Submit."
  }
  $resp = Invoke-Hub -Method POST -Url "$hubUrl/tasks/$id/result" -Token $token -Body @{ result = $answer; cost = 0.0 }
  $row = Convert-FromBody $resp
  Clear-State
  Write-Host ("Submitted result for task #{0}; status={1}." -f $row.id, $row.status)
  exit 0
}

if ($PSCmdlet.ParameterSetName -eq "Release") {
  $id = Resolve-TaskId $TaskId
  $why = $Reason
  if (-not $why) { $why = "released from bridge" }
  $resp = Invoke-Hub -Method POST -Url "$hubUrl/tasks/$id/release" -Token $token -Body @{ reason = $why }
  $row = Convert-FromBody $resp
  Clear-State
  Write-Host ("Released task #{0}; status={1}." -f $row.id, $row.status)
  exit 0
}
