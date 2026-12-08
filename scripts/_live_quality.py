#!/usr/bin/env python3
"""Post three local tasks and wait for qwen_local. Does not print secrets."""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PROMPTS = [
    "Summarize in one sentence what a shared blackboard is in multi-agent systems",
    "What is the capital of France? Answer in one sentence.",
    "A bike travels 12 miles in 40 minutes. What is its average speed in miles per hour? Show the calculation briefly.",
]


def load_env(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def request(method: str, url: str, token: str, body: dict | None = None, timeout: float = 30):
    data = None if body is None else json.dumps(body).encode("utf-8")
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            payload = json.loads(raw.decode()) if raw else None
            return resp.status, payload
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            payload = json.loads(raw.decode()) if raw else {"detail": str(exc)}
        except json.JSONDecodeError:
            payload = {"detail": raw.decode("utf-8", errors="replace")}
        return exc.code, payload


def main() -> int:
    env = load_env(ROOT / ".env")
    clients = {}
    for part in env.get("HUB_CLIENTS", "").split(","):
        if ":" in part:
            cid, tok = part.split(":", 1)
            clients[cid.strip()] = tok.strip()
    admin = clients.get("admin")
    if not admin:
        print("error=missing admin token")
        return 1
    hub = env.get("HUB_URL", "http://127.0.0.1:8000").rstrip("/")
    failed = 0
    for i, title in enumerate(PROMPTS, 1):
        t0 = time.perf_counter()
        started = time.strftime("%Y-%m-%d %H:%M:%S")
        status, task = request(
            "POST",
            hub + "/tasks",
            admin,
            {"title": title, "tags": ["quality", "dell-local"], "needs": {"context": 0.2}},
        )
        if status != 200 or not task:
            print(f"TASK {i} error=post_failed status={status}")
            failed += 1
            continue
        task_id = task["id"]
        print(f"TASK {i} id={task_id} started={started}")
        print(f"TASK {i} prompt={title}")
        last = task
        ctx = None
        deadline = time.time() + 480
        while time.time() < deadline:
            st, ctx = request("GET", f"{hub}/tasks/{task_id}/context?window=20", admin)
            if st == 200 and ctx and ctx.get("task"):
                last = ctx["task"]
                if last.get("status") in {"done", "failed"}:
                    break
            time.sleep(2)
        elapsed = time.perf_counter() - t0
        ended = time.strftime("%Y-%m-%d %H:%M:%S")
        print(f"TASK {i} status={last.get('status')} claimed_by={last.get('claimed_by')} elapsed_seconds={elapsed:.1f} ended={ended}")
        print(f"TASK {i} result={(last.get('result') or '')}")
        events = (ctx or {}).get("relevant") or (ctx or {}).get("recent") or []
        kinds = [e.get("kind") for e in events]
        print(f"TASK {i} events={kinds}")
        print(f"TASK {i} ---")
        if last.get("status") != "done" or last.get("claimed_by") != "qwen_local":
            failed += 1
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
