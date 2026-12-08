#!/usr/bin/env python3
"""Print hub health, tunnel URL, running wrappers, model availability, and recent tasks.

Never prints tokens, API keys, or other .env secrets.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import urllib.error
import urllib.request
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))



def _ssl_context():
    import ssl
    try:
        import certifi  # type: ignore
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()

def _env_value(key: str, default: str = "") -> str:
    """Read one .env key without printing it. Process env wins."""
    val = os.environ.get(key)
    if val:
        return val
    path = _ROOT / ".env"
    if not path.is_file():
        return default
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        if k.strip() == key:
            return v.strip().strip('"').strip("'")
    return default


def _admin_token() -> str:
    """Return the admin bearer token from env / .env / HUB_TOKENS_FILE, or empty string."""
    raw = _env_value("HUB_CLIENTS")
    for part in raw.split(","):
        part = part.strip()
        if not part or ":" not in part:
            continue
        client_id, token = part.split(":", 1)
        if client_id.strip() == "admin" and token.strip():
            return token.strip()
    tokens_file = _env_value("HUB_TOKENS_FILE")
    if tokens_file:
        path = Path(tokens_file)
        if not path.is_absolute():
            path = _ROOT / path
        if path.is_file():
            for line in path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                if ":" in line:
                    client_id, token = line.split(":", 1)
                else:
                    parts = line.split(None, 1)
                    if len(parts) < 2:
                        continue
                    client_id, token = parts
                if client_id.strip() == "admin" and token.strip():
                    return token.strip()
    return ""


def _local_hub_base() -> str:
    port = _env_value("HUB_PORT", "8000") or "8000"
    return f"http://127.0.0.1:{port}"


def _hub_api_get(path: str, timeout: float = 3.0) -> tuple[int | None, dict | None]:
    """GET a JSON endpoint on the local hub using the admin bearer token."""
    token = _admin_token()
    if not token:
        return None, None
    url = _local_hub_base() + path
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "User-Agent": "multi-llm-status/1.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            payload = json.loads(raw) if raw else {}
            if isinstance(payload, dict):
                return resp.status, payload
            return resp.status, None
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(raw) if raw else None
        except ValueError:
            payload = None
        return exc.code, payload if isinstance(payload, dict) else None
    except (OSError, ValueError):
        return None, None


def _health() -> str:
    url = _local_hub_base() + "/health"
    try:
        with urllib.request.urlopen(url, timeout=3) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return raw.strip() or f"HTTP {resp.status}"
    except OSError as exc:
        return f"unreachable ({exc.__class__.__name__})"


def _get(url: str, timeout: float = 5.0) -> tuple[bool, str]:
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "multi-llm-status/1.0"}), timeout=timeout, context=_ssl_context()) as resp:
            return resp.status == 200, resp.read().decode("utf-8", errors="replace")
    except Exception as exc:  # network errors, TLS, timeouts: report, never raise
        return False, exc.__class__.__name__


def _public_health() -> str:
    url = _hub_url()
    if not url.startswith("http"):
        return "unknown (no hub_url.txt)"
    ok, body = _get(url.rstrip("/") + "/health")
    return "UP" if ok else f"DOWN ({body})"


def _ollama() -> str:
    base = (_env_value("OLLAMA_URL", "http://127.0.0.1:11434") or "http://127.0.0.1:11434").rstrip("/")
    ok, body = _get(base + "/api/tags", timeout=3)
    if not ok:
        return f"DOWN ({body})"
    try:
        names = [m.get("name", "?") for m in json.loads(body).get("models", [])]
    except ValueError:
        names = []
    return "UP models=" + (", ".join(names) if names else "(none)")


def _gemini_key() -> str:
    return "set" if _env_value("GEMINI_API_KEY") else "NOT set (gemini wrapper idle)"


def _hub_url() -> str:
    path = _ROOT / "hub_url.txt"
    if not path.is_file():
        return "(no hub_url.txt yet)"
    text = path.read_text(encoding="utf-8", errors="replace").strip()
    return text or "(empty)"


def _classify(command: str | None, name: str | None) -> str | None:
    cl = command or ""
    nm = (name or "").lower()
    if "uvicorn" in cl and "hub.main:app" in cl:
        return "hub"
    if "qwen_client.py" in cl:
        return "qwen"
    if "wrappers.gemini" in cl or "wrappers\\gemini.py" in cl or "wrappers/gemini.py" in cl:
        return "gemini"
    if "watch_tunnel_url.py" in cl:
        return "tunnel-url-watch"
    if "watchdog.ps1" in cl or "watchdog.py" in cl:
        return "watchdog"
    if "cloudflared" in nm or "cloudflared" in cl:
        if "tunnel" in cl or "cloudflared" in nm:
            return "cloudflared"
    return None


def _running() -> list[str]:
    found: dict[str, int] = {}
    if os.name == "nt":
        try:
            import subprocess

            raw = subprocess.check_output(
                [
                    "powershell",
                    "-NoProfile",
                    "-Command",
                    "Get-CimInstance Win32_Process | "
                    "Select-Object ProcessId, Name, CommandLine | ConvertTo-Json -Compress",
                ],
                timeout=15,
            )
            data = json.loads(raw.decode("utf-8", errors="replace") or "[]")
            if isinstance(data, dict):
                data = [data]
            for row in data or []:
                label = _classify(row.get("CommandLine"), row.get("Name"))
                if label:
                    found[label] = int(row.get("ProcessId") or 0)
        except Exception as exc:
            return [f"(could not list processes: {exc.__class__.__name__})"]
    else:
        try:
            import subprocess

            raw = subprocess.check_output(["ps", "-eo", "pid,args"], timeout=10)
            for line in raw.decode("utf-8", errors="replace").splitlines():
                parts = line.strip().split(None, 1)
                if len(parts) < 2:
                    continue
                label = _classify(parts[1], parts[1].split()[0] if parts[1] else "")
                if label:
                    found[label] = int(parts[0])
        except Exception as exc:
            return [f"(could not list processes: {exc.__class__.__name__})"]
    order = ["hub", "qwen", "gemini", "cloudflared", "tunnel-url-watch", "watchdog"]
    lines = []
    for name in order:
        if name in found:
            lines.append(f"{name}: running pid={found[name]}")
        else:
            lines.append(f"{name}: not running")
    return lines


def _db_path() -> Path:
    raw = _env_value("DB_PATH", "blackboard.db") or "blackboard.db"
    path = Path(raw)
    if not path.is_absolute():
        path = _ROOT / path
    return path


def _format_queue_counts(counts: dict[str, int]) -> str:
    remaining = {str(k): int(v) for k, v in counts.items()}
    order = ["open", "claimed", "done", "failed"]
    parts = [f"{k}={remaining.pop(k, 0)}" for k in order]
    parts += [f"{k}={v}" for k, v in sorted(remaining.items())]
    return " ".join(parts)


def _is_num(val: object) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool)


def _format_accuracy_fields(acc: object) -> str:
    if not isinstance(acc, dict):
        return "samples=n/a success=n/a avg_rating=n/a effective=n/a"
    samples = acc.get("samples")
    success_rate = acc.get("success_rate")
    avg_rating = acc.get("avg_rating")
    effective = acc.get("effective")
    samples_s = str(int(samples)) if _is_num(samples) else "n/a"
    success_s = f"{float(success_rate) * 100:.0f}%" if _is_num(success_rate) else "n/a"
    rating_s = f"{float(avg_rating):.2f}" if _is_num(avg_rating) else "n/a"
    eff_s = f"{float(effective):.2f}" if _is_num(effective) else "n/a"
    return f"samples={samples_s} success={success_s} avg_rating={rating_s} effective={eff_s}"


def _format_models(models_map: dict[str, dict]) -> list[str]:
    lines = [
        (
            f"{name}: available={stats.get('available', 0)} failures={stats.get('failures', 0)} "
            f"{_format_accuracy_fields(stats.get('accuracy'))}"
        )
        for name, stats in sorted(models_map.items())
    ]
    return lines or ["(no model_stats rows)"]


def _format_task_rows(rows: list[dict]) -> list[str]:
    tasks = []
    for r in rows:
        result = (r.get("result") or "").replace("\n", " ").strip()
        if len(result) > 80:
            result = result[:77] + "..."
        who = r.get("claimed_by") or "-"
        tasks.append(f"#{r['id']} {r.get('status')} claimed_by={who} result={result or '-'}")
    return tasks or ["(no tasks yet)"]


def _format_single_task(row: dict) -> str:
    return (
        f"task #{row['id']}  status={row.get('status')}  claimed_by={row.get('claimed_by') or '-'}\n"
        f"title: {row.get('title')}\n"
        f"result:\n{row.get('result') or '(none yet)'}\n"
    )


def _queue_counts() -> str:
    path = _db_path()
    if not path.is_file():
        return "(no database)"
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
        try:
            rows = con.execute("SELECT status, COUNT(*) FROM tasks GROUP BY status").fetchall()
        finally:
            con.close()
    except sqlite3.Error as exc:
        return f"(cannot read: {exc.__class__.__name__})"
    return _format_queue_counts({str(k): int(v) for k, v in rows if k is not None})


def _models_and_tasks() -> tuple[list[str], list[str]]:
    path = _db_path()
    if not path.is_file():
        return [f"(no database at {path.name})"], []
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
        con.row_factory = sqlite3.Row
    except sqlite3.Error as exc:
        return [f"(cannot open database: {exc.__class__.__name__})"], []
    try:
        models_map = {
            str(r["model"]): {"available": r["available"], "failures": r["failures"]}
            for r in con.execute(
                "SELECT model, available, failures FROM model_stats ORDER BY model"
            )
        }
        task_rows = [
            {
                "id": r["id"],
                "status": r["status"],
                "claimed_by": r["claimed_by"],
                "result": r["result"],
            }
            for r in con.execute(
                "SELECT id, status, claimed_by, result FROM tasks ORDER BY id DESC LIMIT 5"
            )
        ]
        return _format_models(models_map), _format_task_rows(task_rows)
    finally:
        con.close()


def format_status() -> str:
    st_code, st_data = _hub_api_get("/status")
    tk_code, tk_data = _hub_api_get("/tasks?limit=5")

    queue_str: str | None = None
    models: list[str] | None = None
    if st_code == 200 and isinstance(st_data, dict):
        if isinstance(st_data.get("tasks"), dict):
            queue_str = _format_queue_counts(st_data["tasks"])
        if isinstance(st_data.get("models"), dict):
            models = _format_models(st_data["models"])

    tasks: list[str] | None = None
    if tk_code == 200 and isinstance(tk_data, dict) and isinstance(tk_data.get("tasks"), list):
        tasks = _format_task_rows(tk_data["tasks"])

    db_models: list[str] | None = None
    db_tasks: list[str] | None = None
    if models is None or tasks is None:
        db_models, db_tasks = _models_and_tasks()

    if queue_str is None:
        queue_str = _queue_counts()
    if models is None:
        models = db_models if db_models is not None else []
    if tasks is None:
        tasks = db_tasks if db_tasks is not None else []

    lines = [
        "=== Multi-LLM hub status ===",
        f"health: {_health()}",
        f"tunnel: {_hub_url()}  public /health: {_public_health()}",
        f"ollama: {_ollama()}",
        f"gemini key: {_gemini_key()}",
        f"queue: {queue_str}",
        "wrappers:",
        *[f"  {line}" for line in _running()],
        "models:",
        *[f"  {line}" for line in models],
        "last 5 tasks:",
        *[f"  {line}" for line in tasks],
    ]
    return "\n".join(lines) + "\n"


def _format_task_from_db(task_id: int) -> str:
    """Full title/status/result for one task (read-only DB access, no secrets)."""
    path = _db_path()
    if not path.is_file():
        return f"(no database at {path.name})\n"
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
    con.row_factory = sqlite3.Row
    try:
        r = con.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    finally:
        con.close()
    if r is None:
        return f"task #{task_id} not found\n"
    return _format_single_task(
        {
            "id": r["id"],
            "status": r["status"],
            "claimed_by": r["claimed_by"],
            "title": r["title"],
            "result": r["result"],
        }
    )


def format_task(task_id: int) -> str:
    """Full title/status/result for one task via hub read API, falling back to DB."""
    code, data = _hub_api_get(f"/tasks/{task_id}")
    if code == 200 and isinstance(data, dict) and isinstance(data.get("task"), dict):
        return _format_single_task(data["task"])
    if code == 404 and isinstance(data, dict) and data.get("detail") == "Task not found":
        return f"task #{task_id} not found\n"
    return _format_task_from_db(task_id)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    out = sys.stdout
    if hasattr(out, "reconfigure"):
        out.reconfigure(errors="replace")
    if argv and argv[0] == "--task" and len(argv) > 1 and argv[1].isdigit():
        out.write(format_task(int(argv[1])))
        return 0
    out.write(format_status())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
