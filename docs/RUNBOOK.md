# Multi-LLM Orchestrator — Troubleshooting Runbook

One-page recovery guide for Kaleb on the Dell (`C:\path\to\multi-llm-orchestrator`). All commands run in PowerShell from the repo root unless noted. Never print or commit tokens from `.env`.

---

## 1. Quick Triage

```powershell
.\status.ps1              # hub/tunnel/ollama health, queue counts, wrappers, models, last 5 tasks
.\status.ps1 -Task 12     # full title, status, claimed_by, and result for task #12
```

- Local health URL: `http://127.0.0.1:8000/health` (expects `{"status":"ok"}`)
- Local dashboard: `http://127.0.0.1:8000/dashboard` (enter the `admin` token from `.env` in the browser)
- Public health URL: `https://hub.lovingier.com/health`

---

## 2. Hub Is Down

1. Check `http://127.0.0.1:8000/health` and inspect `logs\hub.err.log`:
   ```powershell
   Get-Content logs\hub.err.log -Tail 40
   ```
2. Start only the hub (if already listening, it exits cleanly):
   ```powershell
   .\start_hub.cmd
   ```
3. If multiple components are stuck or you need a clean restart after backend code edits:
   ```cmd
   stop_all.bat
   start_all.bat
   ```
4. Confirm recovery with `.\status.ps1`.

---

## 3. Public URL Returns 403 or 502

- **502 Bad Gateway:** The Cloudflare tunnel (`cloudflared`) is up, but the local hub on `127.0.0.1:8000` is down or still starting. Check `.\status.ps1` and `logs\hub.err.log`, then start the hub (`.\start_hub.cmd` or `stop_all.bat` then `start_all.bat`).
- **Tunnel disconnected / unreachable:** Check `hub_url.txt`, `logs\tunnel.err.log`, and `logs\tunnel.out.log`:
  ```powershell
  Get-Content logs\tunnel.err.log -Tail 40
  .\start_tunnel.cmd
  ```
- **403 Forbidden from scripts/clients:** Cloudflare blocks Python's default `User-Agent` (`Python-urllib/...`). Built-in repo scripts (`scripts\bridge_cli.py`, `scripts\status.py`, `wrappers\base.py`) already send a custom `User-Agent`. Never remove that header or probe with bare `urllib` without `User-Agent`. Also verify the bearer token in `Authorization: Bearer <token>` matches `.env` (`HUB_CLIENTS`).

---

## 4. A Model Is Stuck or Failing

1. Check `.\status.ps1` for `available`, `failures`, `daily_calls`, and `effective` accuracy, then check that model's logs:
   ```powershell
   Get-Content logs\qwen.err.log -Tail 40
   Get-Content logs\gemini.err.log -Tail 40
   Get-Content logs\muse_code.err.log -Tail 40
   ```
2. **Router penalty:** 3 or more failures halves a model's score (`hub/router.py`).
3. **Daily call cap hit:** `GEMINI_DAILY_CALL_CAP` (default `200`) or `SPEND_CAP_MUSE_CODE_CALLS` (default `50`) locks the model (`available=0`) until the next UTC day.
4. **Qwen (`qwen_local`) down:** Make sure local Ollama is running and has the configured model (`ollama list`), then run `.\start_qwen.cmd`.
5. **Gemini (`gemini`) or Muse Code (`muse_code`) down:** Restart the wrapper (`.\start_gemini.cmd` or `.\start_muse_code.cmd`). Note that `muse_code` only claims tasks created by the `admin` client.

---

## 5. A Task Is Stuck Open

1. Inspect the task:
   ```powershell
   .\status.ps1 -Task <id>
   ```
2. **Normal wrappers:** If `qwen_local`, `gemini`, or `muse_code` are down or capped, start the wrapper (`start_all.bat` or the specific `start_*.cmd`) or post a fresh task targeted with `-Only <model>`:
   ```powershell
   .\post_task.ps1 "Retry question" -Only qwen_local
   ```
3. **Bridge models (`muse`, `copilot`, `claude_duet`, `perplexity`):** Manual bridge models stay `available=0` until claimed via `bridge.ps1` or `scripts\bridge_cli.py`. `perplexity` runs through the Comet browser (no API or wrapper) and is **pinned-only** (`08a4ed5`, `ec6d6bf`): normal tasks never route to it, so reach it with `-Only perplexity` and claim via:
   ```powershell
   .\bridge.ps1 -Model muse        # or -Model claude_duet / -Model perplexity
   .\bridge.ps1 -Submit
   # or return it to open without failure:
   .\bridge.ps1 -Release
   ```
   (`perplexity` and `unavailable_reason` on `GET /status` (`a9f7b11`) load into the live `/status` list on the next hub restart after the 2026-12-03 6:41 PM PT start.)
4. **Stale claims:** Wrapper claims without a heartbeat for `120` seconds (or `1800` seconds for bridge claims) are automatically reopened by the hub reaper (up to `MAX_ATTEMPTS=3`).
5. **Rate finished tasks** (`1`–`5`) so the router learns from outcomes:
   ```powershell
   .\rate_task.ps1 <id> 5 -Note "accurate"
   ```

---

## 6. Restoring the Database from `backups\`

1. **Stop all processes** so nothing writes to SQLite during restore:
   ```cmd
   stop_all.bat
   ```
2. List available backups (newest last/first by timestamp):
   ```powershell
   Get-ChildItem backups\blackboard-*.db | Sort-Object Name -Descending
   ```
3. Copy the chosen backup over `blackboard.db` and clear any old WAL sidecar files:
   ```powershell
   Copy-Item backups\blackboard-YYYYMMDD-HHMM.db blackboard.db -Force
   Remove-Item blackboard.db-wal, blackboard.db-shm -ErrorAction SilentlyContinue
   ```
4. Start everything back up and verify:
   ```cmd
   start_all.bat
   ```
   ```powershell
   .\status.ps1
   ```

---

## 7. Where the Logs Are

| File | Contents |
|---|---|
| `logs\hub.out.log` / `logs\hub.err.log` | FastAPI / uvicorn hub stdout & errors |
| `logs\qwen.out.log` / `logs\qwen.err.log` | Local Qwen thin client (`client\qwen_client.py`) |
| `logs\gemini.out.log` / `logs\gemini.err.log` | Free-tier Gemini wrapper (`wrappers\gemini.py`) |
| `logs\muse_code.out.log` / `logs\muse_code.err.log` | Headless Muse Code wrapper (`wrappers\muse_code.py`) |
| `logs\tunnel.out.log` / `logs\tunnel.err.log` | `cloudflared` tunnel + URL watcher |
| `logs\watchdog.log` | Watchdog checks and automatic component restarts |
| `logs\maintenance.log` | Nightly DB backup & log rotation output |
| `logs\archive\*.log` | Rotated log archives (kept 7 days) |

---

## 8. What Watchdog & Nightly Maintenance Do

- **Watchdog (`MLO Watchdog` / `scripts\watchdog.ps1`):** Launched by `start_watchdog.cmd` / `start_all.bat`, at logon, and every 5 minutes via Windows Task Scheduler. Roughly every 60 seconds it checks hub health, `qwen_client.py`, `wrappers.gemini` (when `GEMINI_API_KEY` is set), `wrappers.muse_code`, and `cloudflared`, restarting crashed components at most once every 2 minutes and logging to `logs\watchdog.log`.
- **Nightly Maintenance (`MLO Nightly Maintenance` / `maintenance.cmd`):** Runs daily at `03:30` and logs to `logs\maintenance.log`:
  1. `scripts\backup_db.py`: uses Python's `sqlite3` `.backup()` API (safe in WAL mode) to write `backups\blackboard-YYYYMMDD-HHMM.db` and keeps the newest `14`.
  2. `scripts\rotate_logs.py`: truncates `logs\*.log` over `5 MB` in place (keeping `1 MB` live and appending older bytes to `logs\archive\<stem>-YYYYMMDD.log`, pruned after `7` days). Locked files held open by running wrappers are skipped with a warning and rotated on the next run after a restart.

---

## 9. Crew Tab

- **Where it is:** `http://127.0.0.1:8000/dashboard` → **Crew** tab (sign in with the `admin` bearer token from `.env`; it stays in browser memory only and is never stored on disk or displayed).
- **Leaving a lounge note:** Use **Leave a Lounge Note** (author defaults to `Kaleb`) to append a dated entry to `docs\LOUNGE.md` via `POST /lounge` and refresh the **Crew Feed** (shows `n/a` until the hub is restarted with `/lounge` live).
- **Sending a crew task:** Use **Send a Task to a Board Model** (`qwen_local`, `gemini`, `muse_code`, `hermes`, etc.) to post a task tagged `["crew"]` with `needs.only` pinned to that model; its reply appears on that model's card and in the merged **Crew Feed**.
