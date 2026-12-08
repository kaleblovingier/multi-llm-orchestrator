@echo off
cd /d "%~dp0"
if not exist logs mkdir logs
".venv\Scripts\python.exe" scripts\backup_db.py >> logs\maintenance.log 2>&1
".venv\Scripts\python.exe" scripts\rotate_logs.py >> logs\maintenance.log 2>&1

