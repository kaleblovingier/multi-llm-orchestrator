# Post a task to the local hub. Reads the admin token from .env and does not print it.
# Usage:  .\post_task.ps1 "Your task title here"
#         .\post_task.ps1 "Your task" -NeedsContext 0.9
#         .\post_task.ps1 "Your task" -Only qwen_local
param(
  [Parameter(Mandatory = $true, Position = 0)]
  [string]$Title,
  [string]$NeedsContext = "0.2",
  [string]$Only = ""
)
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
$envMap = @{}
Get-Content ".\.env" | ForEach-Object {
  $line = $_.Trim()
  if (-not $line -or $line.StartsWith("#") -or -not $line.Contains("=")) { return }
  $i = $line.IndexOf("=")
  $envMap[$line.Substring(0, $i).Trim()] = $line.Substring($i + 1).Trim()
}
$admin = $null
foreach ($part in $envMap["HUB_CLIENTS"].Split(",")) {
  if ($part.StartsWith("admin:")) { $admin = $part.Substring(6); break }
}
if (-not $admin) { throw "admin token not found in .env" }
$needs = @{ context = [double]$NeedsContext }
if ($Only) { $needs["only"] = @($Only) }
$body = @{ title = $Title; tags = @("manual"); needs = $needs } | ConvertTo-Json -Compress
$resp = Invoke-RestMethod -Uri "http://127.0.0.1:8000/tasks" -Method POST -Headers @{ Authorization = "Bearer $admin" } -ContentType "application/json" -Body $body
$resp | ConvertTo-Json -Depth 6
