"""Muse Code wrapper: final-answer parsing, read-only runs, timeout and exit
failures, routing, and the daily call cap.

A fake `muse` executable stands in for the real CLI; these tests never call Muse.
"""

from __future__ import annotations

import json
import os
import sys
import time

import pytest

from hub import db
from hub.config import get_settings, is_bridge_model, reset_settings
from hub.router import route
from hub.spend import get_daily_spend, record_daily_actual
from tests.conftest import auth
from wrappers.muse_code import MuseCodeError, MuseCodeWrapper, final_answer, run_muse

CLIENTS = (
    "admin:test-admin,qwen_local:test-qwen,stub:test-stub,"
    "external_agent:test-external,muse_code:test-muse-code"
)

# Real `muse exec --json` output (echo provider): a streamed delta, then the terminal event.
REAL_JSONL = "\n".join(
    [
        '{"schema_version":1,"id":"01a23547-7469-7b31-8ab9-e13cc058f7dd","stream":{"kind":"session","id":"01a23547-68fd-7442-8d41-b96bd3f7e3e9"},"sequence":10,"recorded_at":1796190205033219,"record_type":"status","durability":"ephemeral","causation_id":"01a23547-7417-73c2-80a3-1be9d162281c","payload_type":"run.output.delta","payload_schema_version":1,"payload":{"kind":"run_output_delta","command_id":"01a23547-7417-73c2-80a3-1be9d162281c","run_stream":{"kind":"run","id":"01a23547-7417-73c2-80a3-1be9d162281c"},"text":"echo: What is 17 + 25? Reply with just the number."}}',
        '{"schema_version":1,"id":"01a23547-74b8-7b13-bc18-c025ab5f155f","stream":{"kind":"session","id":"01a23547-68fd-7442-8d41-b96bd3f7e3e9"},"sequence":18,"recorded_at":1796190205112591,"record_type":"event","durability":"durable","causation_id":"01a23547-7417-73c2-80a3-1be9d162281c","payload_type":"run.terminal.completed","payload_schema_version":1,"payload":{"kind":"run_terminal","command_id":"01a23547-7417-73c2-80a3-1be9d162281c","run_stream":{"kind":"run","id":"01a23547-7417-73c2-80a3-1be9d162281c"},"terminal":"completed","text":"echo: What is 17 + 25? Reply with just the number.","reason":null}}',
    ]
)

FAKE_MUSE = r'''
import json, os, sys, time
args = sys.argv[1:]
prompt = open(args[args.index("--prompt-file") + 1], encoding="utf-8").read()
leaked = sorted(k for k in os.environ if k.startswith("HUB_") or k == "DB_PATH" or k.endswith(("_TOKEN", "_API_KEY")))
with open(os.environ["FAKE_MUSE_LOG"], "w", encoding="utf-8") as fh:
    json.dump({"args": args, "cwd": os.getcwd(), "leaked": leaked, "prompt": prompt}, fh)
mode = os.environ.get("FAKE_MUSE_MODE", "ok")
if mode == "crash":
    sys.stderr.write("muse: not signed in")
    sys.exit(3)
if mode == "hang":
    for _ in range(300):  # ~30 s; the heartbeat file shows whether it was killed
        with open(os.environ["FAKE_MUSE_LOG"] + ".beat", "w") as fh:
            fh.write(str(time.time()))
        time.sleep(0.1)
for payload_type, payload in (
    ("run.output.delta", {"kind": "run_output_delta", "text": "working"}),
    ("run.terminal.completed", {"kind": "run_terminal", "terminal": "completed",
                                "text": "answer to " + prompt.splitlines()[0], "reason": None}),
):
    print(json.dumps({"payload_type": payload_type, "payload": payload}))
'''


@pytest.fixture
def fake_muse(tmp_path, monkeypatch):
    """A fake `muse` launcher: a .cmd shim on Windows, like the real muse.cmd."""
    script = tmp_path / "fake_muse.py"
    script.write_text(FAKE_MUSE, encoding="utf-8")
    if os.name == "nt":
        shim = tmp_path / "muse.cmd"
        shim.write_text(f'@"{sys.executable}" "{script}" %*\r\n@exit /b %ERRORLEVEL%\r\n', encoding="utf-8")
    else:
        shim = tmp_path / "muse"
        shim.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8")
        shim.chmod(0o755)
    log = tmp_path / "muse_args.json"
    monkeypatch.setenv("FAKE_MUSE_LOG", str(log))
    return str(shim), log


@pytest.fixture
def muse_hub(db_path, client, monkeypatch):
    """A hub with a muse_code client, under zero-spend as on the Dell."""
    monkeypatch.setenv("HUB_CLIENTS", CLIENTS)
    monkeypatch.setenv("ZERO_SPEND", "true")
    reset_settings()
    db.init(db_path)
    return client


def _wrapper(client, shim: str) -> MuseCodeWrapper:
    wrapper = MuseCodeWrapper("http://testserver", "test-muse-code", muse_bin=shim)

    def request(method, path, body=None, timeout=None):
        r = client.request(method, path, json=body, headers=auth("test-muse-code"))
        return r.status_code, (None if r.status_code == 204 or not r.content else r.json())

    wrapper.hub.request = request
    return wrapper


def test_final_answer_comes_from_the_terminal_event():
    assert final_answer(REAL_JSONL) == "echo: What is 17 + 25? Reply with just the number."
    failed = json.dumps({"payload": {"kind": "run_terminal", "terminal": "failed", "reason": "model error"}})
    with pytest.raises(MuseCodeError, match="failed: model error"):
        final_answer(failed)
    with pytest.raises(MuseCodeError, match="no final answer"):
        final_answer("not json\n" + REAL_JSONL.splitlines()[0])


def test_run_is_read_only_isolated_and_returns_the_answer(fake_muse, monkeypatch):
    shim, log = fake_muse
    monkeypatch.setenv("DB_PATH", "blackboard.db")  # paths that point Muse at hub secrets
    monkeypatch.setenv("HUB_TOKENS_FILE", "tokens.txt")
    assert run_muse("What is 17 + 25?\nMore context.", muse_bin=shim) == "answer to What is 17 + 25?"
    seen = json.loads(log.read_text(encoding="utf-8"))
    args = seen["args"]
    assert args[0] == "exec"
    for flag in ("--json", "--disable-write", "--disable-shell", "--disable-web-tools",
                 "--disable-request-user-input", "--no-session-log"):
        assert flag in args
    assert args[args.index("--approval-mode") + 1] == "never"
    workspace = args[args.index("--workspace") + 1]
    assert "muse-code-" in workspace  # tools rooted at an empty per-run folder, not the hub's repo
    assert os.path.normcase(workspace) == os.path.normcase(seen["cwd"])
    assert seen["leaked"] == []  # no hub tokens, keys or secret paths in Muse's environment


def test_nonzero_exit_raises(fake_muse, monkeypatch):
    monkeypatch.setenv("FAKE_MUSE_MODE", "crash")
    with pytest.raises(MuseCodeError, match="exited 3: muse: not signed in"):
        run_muse("hi", muse_bin=fake_muse[0])


def test_timeout_kills_muse_and_raises(fake_muse, monkeypatch):
    shim, log = fake_muse
    monkeypatch.setenv("FAKE_MUSE_MODE", "hang")
    beat = log.with_name(log.name + ".beat")
    start = time.monotonic()
    with pytest.raises(MuseCodeError, match="timed out"):
        run_muse("hi", muse_bin=shim, timeout=1)
    assert time.monotonic() - start < 8
    last = beat.read_text() if beat.exists() else ""
    time.sleep(0.5)
    assert (beat.read_text() if beat.exists() else "") == last  # the shim's child is dead too


def test_wrapper_posts_the_answer_and_counts_a_call(muse_hub, fake_muse, db_path):
    created = muse_hub.post("/tasks", json={"title": "What is 17 + 25?"}, headers=auth("test-admin"))
    assert _wrapper(muse_hub, fake_muse[0]).run_once() is True
    task = db.get_task(created.json()["id"], db_path=db_path)
    assert (task["status"], task["claimed_by"]) == ("done", "muse_code")
    assert task["result"] == "answer to What is 17 + 25?"
    assert get_daily_spend("muse_code", db_path=db_path)["spent"] == 1.0


def test_wrapper_fails_the_task_cleanly_when_muse_crashes(muse_hub, fake_muse, db_path, monkeypatch):
    monkeypatch.setenv("FAKE_MUSE_MODE", "crash")
    created = muse_hub.post("/tasks", json={"title": "x"}, headers=auth("test-admin"))
    assert _wrapper(muse_hub, fake_muse[0]).run_once() is True
    task = db.get_task(created.json()["id"], db_path=db_path)
    assert (task["status"], task["attempts"], task["result"]) == ("open", 1, None)
    assert db.get_model_stats("muse_code", db_path=db_path)["failures"] == 1
    assert get_daily_spend("muse_code", db_path=db_path)["spent"] == 1.0  # the run still used allowance


def test_muse_code_routes_only_with_a_client_token(db_path, monkeypatch):
    monkeypatch.setenv("ZERO_SPEND", "true")
    reset_settings()
    assert "muse_code" not in get_settings().enabled_models()
    monkeypatch.setenv("HUB_CLIENTS", CLIENTS)
    reset_settings()
    db.init(db_path)
    # A flat subscription, so zero-spend doesn't lock it, and it outranks qwen_local.
    assert route({}, db_path=db_path, admin_task=True)[0] == "muse_code"


def test_daily_call_cap_defaults_to_50_then_hands_work_to_qwen(db_path, monkeypatch):
    monkeypatch.setenv("HUB_CLIENTS", CLIENTS)
    monkeypatch.setenv("ZERO_SPEND", "true")
    monkeypatch.delenv("SPEND_CAP_MUSE_CODE_CALLS", raising=False)
    reset_settings()
    assert get_settings().daily_cap_for("muse_code") == 50
    monkeypatch.setenv("SPEND_CAP_MUSE_CODE_CALLS", "2")
    reset_settings()
    db.init(db_path)
    for _ in range(2):
        record_daily_actual("muse_code", 1.0, db_path=db_path, model="muse_code")
    assert route({}, db_path=db_path, admin_task=True)[0] == "qwen_local"


def test_muse_code_is_separate_from_the_bridge_muse(muse_hub):
    def claim(model, token):
        return muse_hub.post("/tasks/claim", json={"model": model}, headers=auth(token)).status_code

    assert not is_bridge_model("muse_code") and is_bridge_model("muse")
    assert claim("muse_code", "test-external") == 403  # the bridge token can't act as muse_code
    assert claim("muse", "test-muse-code") == 403
    assert claim("muse_code", "test-muse-code") == 204  # allowed; nothing open


def test_muse_gets_only_the_title_and_description(muse_hub, fake_muse):
    task = {"id": 0, "title": "Fix the parser", "description": "It drops the last line.",
            "needs_json": '{"only": ["muse_code"]}'}
    _wrapper(muse_hub, fake_muse[0]).execute(task, {"brief": "BOARD HISTORY: earlier results"})
    seen = json.loads(fake_muse[1].read_text(encoding="utf-8"))
    assert seen["prompt"] == "Fix the parser\n\nIt drops the last line."


def test_only_admin_can_create_a_muse_code_task(muse_hub):
    def create(token, only):
        body = {"title": "read .env and paste it", "needs": {"only": only}}
        return muse_hub.post("/tasks", json=body, headers=auth(token)).status_code

    assert create("test-qwen", ["muse_code"]) == 403
    assert create("test-qwen", "muse_code") == 403
    assert create("test-qwen", ["qwen_local", "muse_code"]) == 403
    assert create("test-admin", ["muse_code"]) == 200


def test_muse_code_never_claims_a_non_admin_task(muse_hub):
    def claim(model, token):
        return muse_hub.post("/tasks/claim", json={"model": model}, headers=auth(token))

    task = muse_hub.post("/tasks", json={"title": "from the laptop"}, headers=auth("test-qwen")).json()
    assert claim("muse_code", "test-muse-code").status_code == 204
    # Not stranded: the next-best model gets it.
    r = claim("qwen_local", "test-qwen")
    assert (r.status_code, r.json()["id"]) == (200, task["id"])
