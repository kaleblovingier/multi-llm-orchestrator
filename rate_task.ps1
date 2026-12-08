# Rate a finished task 1-5 so the router learns which models do well. Reads the admin token from .env, never prints it.
# Usage:  .\rate_task.ps1 13 5
#         .\rate_task.ps1 13 2 -Note "wrong answer"
# Needs the accuracy-feedback hub (POST /tasks/{id}/feedback). On an older hub you'll see a 404/405.
param(
  [Parameter(Mandatory = $true, Position = 0)][int]$Task,
  [Parameter(Mandatory = $true, Position = 1)][ValidateRange(1,5)][int]$Rating,
  [string]$Note = ""
)
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
$admin = $null
foreach ($line in Get-Content ".\.env") {
  $l = $line.Trim()
  if ($l.StartsWith("HUB_CLIENTS=")) {
    foreach ($part in $l.Substring(12).Split(",")) { if ($part.Trim().StartsWith("admin:")) { $admin = $part.Trim().Substring(6) } }
  }
}
if (-not $admin) { throw "admin token not found in .env" }
$body = @{ rating = $Rating }
if ($Note) { $body["note"] = $Note }
try {
  $resp = Invoke-RestMethod -Uri "http://127.0.0.1:8000/tasks/$Task/feedback" -Method POST -Headers @{ Authorization = "Bearer $admin" } -ContentType "application/json" -Body ($body | ConvertTo-Json -Compress)
  $resp | ConvertTo-Json -Depth 6
} catch {
  $code = $_.Exception.Response.StatusCode.value__
  switch ($code) {
    404 { Write-Host "Task $Task not found (or the hub doesn't have the feedback endpoint yet)." }
    405 { Write-Host "This hub doesn't have the feedback endpoint yet; restart after C's change lands." }
    409 { Write-Host "Task $Task isn't finished yet; rate it once it's done or failed." }
    422 { Write-Host "Rating must be 1-5." }
    default { Write-Host "Feedback failed: HTTP $code" }
  }
  exit 1
}
