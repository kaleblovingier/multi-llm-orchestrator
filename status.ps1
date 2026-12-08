# Hub status: each component up/down, queue counts, last 5 tasks. Never prints tokens or API keys.
# Usage:  .\status.ps1            overview
#         .\status.ps1 -Task 12   full title + result of one task
param([int]$Task = 0)
Set-Location $PSScriptRoot
$py = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $py)) { $py = "python" }
$env:PYTHONIOENCODING = "utf-8"
if ($Task -gt 0) {
  & $py (Join-Path $PSScriptRoot "scripts\status.py") --task $Task
} else {
  & $py (Join-Path $PSScriptRoot "scripts\status.py")
}
