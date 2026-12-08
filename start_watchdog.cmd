@echo off
setlocal
cd /d "%~dp0"
if not exist logs mkdir logs
REM Single-instance guard lives in the script (named mutex); a second copy exits 0.
powershell -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "%~dp0scripts\watchdog.ps1"
