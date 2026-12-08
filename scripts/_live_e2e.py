#!/usr/bin/env python3
"""Post one local task and wait for qwen_local to finish. Does not print secrets."""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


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
        print("error=missing admin token in .env")
        return 1
    hub = env.get("HUB_URL", "http://127.0.0.1:8000").rstrip("/")
    title = "Summarize in one sentence what a shared blackboard is in multi-agent systems"
    t0 = time.perf_counter()
    started = time.strftime("%Y-%m-%d %H:%M:%S")
    status, task = request(
        "POST",
        hub + "/tasks",
        admin,
        {"title": title, "tags": ["e2e", "dell-local"], "needs": {"context": 0.2}},
    )
    if status != 200 or not task:
        print(f"error=post_failed status={status} detail={task}")
        return 1
    task_id = task["id"]
    print(f"posted_task_id={task_id} posted_status={task.get('status')} started={started}")

    deadline = time.time() + 480  # 8 minutes
    last = task
    ctx = None
    while time.time() < deadline:
        st, ctx = request("GET", f"{hub}/tasks/{task_id}/context?window=20", admin)
        if st == 200 and ctx and ctx.get("task"):
            last = ctx["task"]
            state = last.get("status")
            if state in {"done", "failed"}:
                break
        time.sleep(2)
    elapsed = time.perf_counter() - t0
    ended = time.strftime("%Y-%m-%d %H:%M:%S")
    print(f"elapsed_seconds={elapsed:.1f} ended={ended}")
    print(f"final_status={last.get('status')}")
    print(f"claimed_by={last.get('claimed_by')}")
    print(f"attempts={last.get('attempts')}")
    result = last.get("result") or ""
    print("----- result -----")
    print(result)
    print("----- end result -----")
    events = (ctx or {}).get("relevant") or (ctx or {}).get("recent") or []
    print(f"event_count={len(events)}")
    for ev in events:
        body = (ev.get("body") or "").replace("\n", " ")
        print(f"event kind={ev.get('kind')} model={ev.get('model')} body={body}")
    if last.get("status") != "done":
        return 2
    if last.get("claimed_by") != "qwen_local":
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
