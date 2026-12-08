#!/usr/bin/env python3
"""End-to-end: start the hub, run the stub wrapper + a Qwen client against
mock Ollama, and take one task through post -> score -> claim -> result -> post.
"""

from __future__ import annotations

import json
import os
import socket
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

ADMIN = "e2e-admin"
STUB_TOKEN = "e2e-stub"
QWEN_TOKEN = "e2e-qwen"
GROKBOT_TOKEN = "e2e-grokbot"
REAL_MODELS = frozenset({"qwen_local", "gemini", "muse_code"})


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _http(method: str, url: str, token: str | None = None, body: dict | None = None, timeout: float = 10):
    data = None if body is None else json.dumps(body).encode("utf-8")
    headers = {"Accept": "application/json", "User-Agent": "multi-llm-e2e/1.0"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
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


class MockOllama(BaseHTTPRequestHandler):
    last_num_predict: int | None = None
    calls: list = []

    def do_POST(self):  # noqa: N802
        path = self.path.split("?")[0]
        if path not in ("/api/generate", "/api/chat"):
            self.send_error(404)
            return
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
        opts = body.get("options") or {}
        num_predict = opts.get("num_predict")
        MockOllama.last_num_predict = num_predict
        messages = body.get("messages") or []
        prompt = body.get("prompt") or "\n".join(
            (m.get("content") or "") for m in messages
        )
        MockOllama.calls.append(
            {
                "num_predict": num_predict,
                "prompt": prompt[:200],
                "path": path,
                "think": body.get("think"),
                "roles": [m.get("role") for m in messages],
            }
        )
        low = prompt.lower()
        if "summarize these teammate findings" in low or "compress these" in low:
            text = "qwen-mock brief: teammates already reported progress."
        elif "e2e" in low or "Task:" in prompt:
            text = "qwen-mock completed the e2e task"
        else:
            text = "qwen-mock result"
        if path == "/api/chat":
            payload = json.dumps(
                {"model": body.get("model"), "message": {"role": "assistant", "content": text}, "done": True}
            ).encode()
        else:
            payload = json.dumps({"model": body.get("model"), "response": text, "done": True}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, _fmt, *_args):
        return


def wait_health(url: str, seconds: float = 10) -> None:
    deadline = time.time() + seconds
    last = None
    while time.time() < deadline:
        try:
            status, payload = _http("GET", url + "/health")
            if status == 200:
                return
            last = (status, payload)
        except OSError as exc:
            last = exc
        time.sleep(0.05)
    raise SystemExit(f"hub did not become healthy: {last}")


def wait_done(hub: str, task_id: int, seconds: float = 15) -> dict:
    deadline = time.time() + seconds
    last = None
    while time.time() < deadline:
        status, payload = _http("GET", f"{hub}/tasks/{task_id}/context?window=5", token=ADMIN)
        if status == 200 and payload and payload.get("task"):
            last = payload["task"]
            if last.get("status") == "done":
                return payload
        time.sleep(0.05)
    raise SystemExit(f"task {task_id} did not complete: {last}")


def _validate_mock_ollama_calls(calls: list[dict]) -> None:
    predicts = [c.get("num_predict") for c in calls]
    # First task has no teammate findings, so the local summary pass must be skipped.
    if predicts != [200]:
        raise SystemExit(f"expected a single 200-token answer (no summary on a new task), got {predicts}")
    call = calls[0]
    if call.get("path") != "/api/chat":
        raise SystemExit(f"expected /api/chat, got {call.get('path')}")
    if call.get("roles") != ["system", "user"]:
        raise SystemExit(f"expected system+user messages, got {call.get('roles')}")
    prompt_low = (call.get("prompt") or "").lower()
    if "claimed" in prompt_low or "created" in prompt_low:
        raise SystemExit(f"lifecycle events leaked into the prompt: {call.get('prompt')!r}")


def validate_e2e_result(done: dict, ctx: dict, ollama_calls: list[dict] | None = None) -> None:
    if done.get("status") != "done":
        raise SystemExit(f"expected done, got {done}")
    claimed_by = done.get("claimed_by")
    if claimed_by not in REAL_MODELS:
        raise SystemExit(f"expected a real model ({sorted(REAL_MODELS)}), got {claimed_by!r}")
    result = done.get("result") or ""
    if not result.strip():
        raise SystemExit(f"empty result from {claimed_by}: {done}")
    if claimed_by == "qwen_local":
        if "qwen-mock" not in result:
            raise SystemExit(f"unexpected qwen result: {result!r}")
        if ollama_calls is not None:
            _validate_mock_ollama_calls(ollama_calls)
    # Events: created, claimed, result (and possibly others).
    kinds = [e.get("kind") for e in ctx.get("recent") or []]
    # recent is chronological after build_context reverses.
    if "created" not in kinds or "claimed" not in kinds or "result" not in kinds:
        # window=5 should include them; if not, fail with the list.
        raise SystemExit(f"missing board events in {kinds}")


def main() -> int:
    tmp = tempfile.mkdtemp(prefix="mlo-e2e-")
    db_path = str(Path(tmp) / "blackboard.db")
    os.environ["DB_PATH"] = db_path
    os.environ["HUB_CLIENTS"] = (
        f"admin:{ADMIN},stub:{STUB_TOKEN},qwen_local:{QWEN_TOKEN},grokbot:{GROKBOT_TOKEN}"
    )
    os.environ["STUB_ENABLED"] = "true"
    os.environ["XAI_API_KEY"] = ""
    os.environ["GEMINI_API_KEY"] = ""
    os.environ["ZERO_SPEND"] = "true"
    os.environ["SUMMARIZER"] = "qwen_local"
    os.environ["STALE_SECONDS"] = "120"
    os.environ["REAPER_INTERVAL"] = "15"
    os.environ["MAX_ATTEMPTS"] = "3"
    os.environ["RATE_LIMIT_PER_MINUTE"] = "1000"
    os.environ["SETTINGS_RELOAD_SECONDS"] = "0"
    os.environ.pop("SPEND_CAP_GROKBOT_CALLS", None)

    from hub.config import reset_settings

    reset_settings()

    from hub.main import app
    import uvicorn

    from client.qwen_client import QwenWrapper
    from wrappers.stub import StubWrapper

    hub_port = _free_port()
    ollama_port = _free_port()
    hub = f"http://127.0.0.1:{hub_port}"
    ollama = f"http://127.0.0.1:{ollama_port}"

    MockOllama.calls = []
    ollama_server = HTTPServer(("127.0.0.1", ollama_port), MockOllama)
    ollama_thread = threading.Thread(target=ollama_server.serve_forever, daemon=True)
    ollama_thread.start()

    config = uvicorn.Config(app, host="127.0.0.1", port=hub_port, log_level="warning")
    server = uvicorn.Server(config)
    hub_thread = threading.Thread(target=server.run, daemon=True)
    hub_thread.start()
    wait_health(hub)

    stub = StubWrapper(hub, STUB_TOKEN, poll_interval=0.15, heartbeat_interval=0.5)
    qwen = QwenWrapper(
        hub,
        QWEN_TOKEN,
        ollama_url=ollama,
        ollama_model="qwen3.5:9b",
        num_predict=200,
        poll_interval=0.15,
        heartbeat_interval=0.5,
    )
    stub_thread = threading.Thread(target=stub.run, name="stub-wrapper", daemon=True)
    qwen_thread = threading.Thread(target=qwen.run, name="qwen-wrapper", daemon=True)
    stub_thread.start()
    qwen_thread.start()

    # Normal task: a real model (qwen_local, gemini, or muse_code) wins; stub
    # only wins when no real model is eligible.
    status, task = _http(
        "POST",
        hub + "/tasks",
        token=ADMIN,
        body={"title": "e2e ping", "tags": ["e2e"], "needs": {"context": 0.2}},
    )
    if status != 200 or not task:
        raise SystemExit(f"failed to post task: {status} {task}")
    task_id = task["id"]
    print(f"posted task {task_id} (status={task['status']})")

    ctx = wait_done(hub, task_id)
    done = ctx["task"]
    result = done.get("result") or ""
    claimed_by = done.get("claimed_by")
    print(f"task {task_id} done by {claimed_by}: {result!r}")

    validate_e2e_result(done, ctx, MockOllama.calls)

    # If another real model (e.g. gemini or muse_code) won the claim, still prove
    # the Qwen/Ollama path by running the wrapper's execute against the same brief.
    if claimed_by != "qwen_local":
        before = len(MockOllama.calls)
        text = qwen.execute(done, ctx)
        if "qwen-mock completed" not in text:
            raise SystemExit(f"direct qwen execute failed: {text!r}")
        new_calls = MockOllama.calls[before:]
        _validate_mock_ollama_calls(new_calls)
        predicts = [c["num_predict"] for c in new_calls]
        print(f"qwen mock-Ollama path ok ({text!r}, num_predict={predicts})")

    stub.stop()
    qwen.stop()
    server.should_exit = True
    ollama_server.shutdown()
    print("e2e ok: post -> score -> claim -> result -> post")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
