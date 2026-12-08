"""Bridge automation against an isolated fake HTTP hub and real fake commands."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import bridge_loop


TOKEN = "test-bridge-loop-private-token"


@pytest.fixture
def fake_hub(monkeypatch):
    state = SimpleNamespace(
        task={"id": 42, "title": "Write a useful answer", "claimed_by": "copilot"},
        context={"brief": "A short board brief."},
        claim_status=200,
        context_status=200,
        release_status=200,
        requests=[],
    )

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def respond(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length)) if length else None
            state.requests.append((self.command, self.path, body, dict(self.headers)))
            status = 200
            payload = {"id": 42}
            if self.path == "/tasks/claim":
                status = state.claim_status if state.task is not None else 204
                payload = state.task
            elif self.path == "/tasks/42/context?window=8":
                status = state.context_status
                payload = state.context
            elif self.path == "/tasks/42/result":
                payload["status"] = "done"
            elif self.path == "/tasks/42/fail":
                payload["status"] = "open"
            elif self.path == "/tasks/42/release":
                status = state.release_status
                payload["status"] = "open"
            elif self.path == "/tasks/42/heartbeat":
                payload["lease_until"] = 1234567890
            else:
                status = 404
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            if status != 204:
                self.wfile.write(json.dumps(payload).encode("utf-8"))

        do_GET = respond
        do_POST = respond

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    state.url = f"http://127.0.0.1:{server.server_port}"
    monkeypatch.setenv("BRIDGE_TOKEN", TOKEN)
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.fixture
def fake_command(tmp_path):
    script = tmp_path / "fake command.py"
    script.write_text(
        "import os, sys, time\n"
        "if sys.argv[1] == 'ignore_stdin':\n"
        "    time.sleep(2)\n"
        "    sys.exit(0)\n"
        "prompt = sys.stdin.read()\n"
        "mode = sys.argv[1]\n"
        "if mode == 'fail':\n"
        f"    print({TOKEN!r}, file=sys.stderr)\n"
        "    sys.exit(7)\n"
        "if mode == 'sleep':\n"
        "    time.sleep(5)\n"
        "if mode == 'heartbeat':\n"
        "    time.sleep(0.3)\n"
        "if mode == 'large':\n"
        "    sys.stderr.write('e' * 100000)\n"
        "    sys.stdout.write('a' * 100000)\n"
        "elif mode == 'env':\n"
        "    forbidden = ('BRIDGE_TOKEN', 'HUB_TOKEN', 'EXTERNAL_AGENT_TOKEN', 'HUB_CLIENTS')\n"
        "    assert not any(key in os.environ for key in forbidden)\n"
        "    print('credentials removed')\n"
        "elif mode != 'empty':\n"
        "    print('Answer from stdin: ' + prompt)\n",
        encoding="utf-8",
    )

    def command(mode="success"):
        argv = [sys.executable, str(script), mode]
        return subprocess.list2cmdline(argv) if os.name == "nt" else shlex.join(argv)

    return command


def run_once(hub, command, *extra):
    return bridge_loop.main(
        ["--hub", hub.url, "--model", "copilot", "--cmd", command, "--once", *extra]
    )


def request_bodies(hub, suffix):
    return [body for _method, path, body, _headers in hub.requests if path.endswith(suffix)]


def test_success_passes_prompt_on_stdin_and_submits_stdout(fake_hub, fake_command):
    assert run_once(fake_hub, fake_command()) == 0
    assert request_bodies(fake_hub, "/claim") == [{"model": "copilot", "capabilities": {}}]
    results = request_bodies(fake_hub, "/result")
    assert len(results) == 1
    assert "Answer from stdin:" in results[0]["result"]
    assert "TASK #42" in results[0]["result"]
    assert "Write a useful answer" in results[0]["result"]
    assert "A short board brief." in results[0]["result"]
    assert results[0]["cost"] == 0.0
    assert not request_bodies(fake_hub, "/release")
    assert not request_bodies(fake_hub, "/fail")
    for _method, _path, _body, headers in fake_hub.requests:
        assert headers["Authorization"] == f"Bearer {TOKEN}"
        assert headers.get("User-Agent")
        assert not headers["User-Agent"].startswith("Python-urllib/")


@pytest.mark.parametrize("mode", ["fail", "empty"])
def test_command_failure_releases_claim_without_printing_child_output(
    fake_hub, fake_command, capsys, mode
):
    assert run_once(fake_hub, fake_command(mode)) == 1
    releases = request_bodies(fake_hub, "/release")
    assert len(releases) == 1
    assert releases[0]["reason"]
    assert not request_bodies(fake_hub, "/fail")
    assert not request_bodies(fake_hub, "/result")
    assert TOKEN not in json.dumps(releases)
    captured = capsys.readouterr()
    assert TOKEN not in captured.out + captured.err
    assert "Traceback" not in captured.out + captured.err


def test_timeout_releases_claim_without_failure(fake_hub, fake_command):
    assert run_once(fake_hub, fake_command("sleep"), "--timeout", "0.1") == 1
    assert len(request_bodies(fake_hub, "/release")) == 1
    assert not request_bodies(fake_hub, "/fail")
    assert not request_bodies(fake_hub, "/result")


def test_command_receives_heartbeats_while_running(fake_hub, fake_command, monkeypatch):
    monkeypatch.setattr(bridge_loop, "HEARTBEAT_SECONDS", 0.05)
    assert run_once(fake_hub, fake_command("heartbeat"), "--timeout", "3") == 0
    assert request_bodies(fake_hub, "/heartbeat")
    paths = [path for _method, path, _body, _headers in fake_hub.requests]
    assert paths.index("/tasks/42/heartbeat") < paths.index("/tasks/42/result")


def test_perplexity_is_accepted_by_loop_model_selector():
    args = bridge_loop.build_parser().parse_args(
        ["--model", "perplexity", "--stdin-result", "--once"]
    )
    assert args.model == "perplexity"


@pytest.mark.parametrize("model", ["muse", "copilot", "claude_duet", "perplexity"])
def test_no_work_is_quiet_and_does_not_launch_command(fake_hub, monkeypatch, capsys, model):
    fake_hub.task = None

    def unexpected_command(*_args, **_kwargs):
        pytest.fail("an idle poll must not launch a command")

    monkeypatch.setattr(bridge_loop, "run_command", unexpected_command)
    assert bridge_loop.main(
        ["--hub", fake_hub.url, "--model", model, "--cmd", "unused", "--once"]
    ) == 0
    assert len(fake_hub.requests) == 1
    assert fake_hub.requests[0][2]["model"] == model
    captured = capsys.readouterr()
    assert captured.out == captured.err == ""


def test_interrupt_releases_claim_without_failure(fake_hub, monkeypatch, capsys):
    def interrupted(*_args, **_kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(bridge_loop, "run_command", interrupted)
    assert run_once(fake_hub, "unused") == 130
    assert len(request_bodies(fake_hub, "/release")) == 1
    assert not request_bodies(fake_hub, "/fail")
    assert not request_bodies(fake_hub, "/result")
    captured = capsys.readouterr()
    assert "Traceback" not in captured.out + captured.err


def test_context_failure_still_runs_with_task_prompt(fake_hub, fake_command):
    fake_hub.context_status = 503
    fake_hub.context = {"detail": TOKEN}
    assert run_once(fake_hub, fake_command()) == 0
    result = request_bodies(fake_hub, "/result")[0]["result"]
    assert "Write a useful answer" in result
    assert TOKEN not in result


def test_hub_error_does_not_echo_response_secrets(fake_hub, fake_command, capsys):
    fake_hub.claim_status = 403
    fake_hub.task = {"detail": TOKEN}
    assert run_once(fake_hub, fake_command()) == 1
    assert len(fake_hub.requests) == 1
    captured = capsys.readouterr()
    assert TOKEN not in captured.out + captured.err
    assert "Traceback" not in captured.out + captured.err


def test_child_does_not_inherit_hub_credentials(fake_hub, fake_command, monkeypatch):
    for key in ("HUB_TOKEN", "EXTERNAL_AGENT_TOKEN", "HUB_CLIENTS"):
        monkeypatch.setenv(key, TOKEN)
    assert run_once(fake_hub, fake_command("env")) == 0
    assert "credentials removed" in request_bodies(fake_hub, "/result")[0]["result"]


def test_large_stdout_and_stderr_do_not_deadlock(fake_hub, fake_command):
    assert run_once(fake_hub, fake_command("large"), "--timeout", "5") == 0
    assert request_bodies(fake_hub, "/result")[0]["result"] == "a" * 100000


def test_continuous_polling_waits_then_processes_next_task(fake_hub, fake_command, monkeypatch):
    task = fake_hub.task
    fake_hub.task = None
    waits = []

    def next_poll(seconds):
        waits.append(seconds)
        if len(waits) == 1:
            fake_hub.task = task
        else:
            raise KeyboardInterrupt

    monkeypatch.setattr(bridge_loop.time, "sleep", next_poll)
    assert bridge_loop.main(
        ["--hub", fake_hub.url, "--model", "copilot", "--cmd", fake_command(), "--interval", "0.02"]
    ) == 130
    assert waits == [0.02, 0.02]
    assert len(request_bodies(fake_hub, "/claim")) == 2
    assert len(request_bodies(fake_hub, "/result")) == 1


def test_ctrl_c_during_idle_wait_is_quiet(fake_hub, monkeypatch, capsys):
    fake_hub.task = None
    waits = []

    def interrupted_wait(seconds):
        waits.append(seconds)
        raise KeyboardInterrupt

    monkeypatch.setattr(bridge_loop.time, "sleep", interrupted_wait)
    assert bridge_loop.main(
        ["--hub", fake_hub.url, "--model", "copilot", "--cmd", "unused", "--interval", "0.03"]
    ) == 130
    assert waits == [0.03]
    assert len(fake_hub.requests) == 1
    captured = capsys.readouterr()
    assert captured.out == captured.err == ""


def test_real_command_interrupt_stops_the_child(fake_command, monkeypatch):
    original_popen = bridge_loop.subprocess.Popen
    children = []

    def record_popen(*args, **kwargs):
        child = original_popen(*args, **kwargs)
        children.append(child)
        return child

    def interrupted_heartbeat():
        raise KeyboardInterrupt

    monkeypatch.setattr(bridge_loop.subprocess, "Popen", record_popen)
    monkeypatch.setattr(bridge_loop, "HEARTBEAT_SECONDS", 0.05)
    with pytest.raises(KeyboardInterrupt):
        bridge_loop.run_command(
            fake_command("sleep"), "Please wait.", timeout=3, heartbeat=interrupted_heartbeat
        )
    assert children
    assert children[0].poll() is not None


def test_timeout_applies_when_child_ignores_large_stdin(fake_command):
    started = time.monotonic()
    with pytest.raises(bridge_loop.CommandError, match="timed out"):
        bridge_loop.run_command(
            fake_command("ignore_stdin"), "x" * (256 * 1024), timeout=0.1, heartbeat=lambda: None
        )
    assert time.monotonic() - started < 1.5


def test_missing_command_releases_claim_without_failure(fake_hub, tmp_path):
    missing = str(tmp_path / "does-not-exist-bridge-command.exe")
    command = subprocess.list2cmdline([missing]) if os.name == "nt" else shlex.join([missing])
    assert run_once(fake_hub, command) == 1
    assert len(request_bodies(fake_hub, "/release")) == 1
    assert not request_bodies(fake_hub, "/fail")
    assert not request_bodies(fake_hub, "/result")


def test_release_error_leaves_lease_to_expire_without_failing_task(
    fake_hub, fake_command, capsys,
):
    fake_hub.release_status = 503
    assert run_once(fake_hub, fake_command("fail")) == 1
    assert len(request_bodies(fake_hub, "/release")) == 1
    assert not request_bodies(fake_hub, "/fail")
    assert not request_bodies(fake_hub, "/result")
    captured = capsys.readouterr()
    assert "Could not release task #42; its lease will expire." in captured.err
    assert TOKEN not in captured.out + captured.err
    assert "Traceback" not in captured.out + captured.err


@pytest.mark.skipif(os.name != "nt", reason="Windows PATH/PATHEXT command shim resolution")
def test_windows_bare_command_resolves_cmd_shim_on_path(fake_hub, tmp_path, monkeypatch):
    shim = tmp_path / "bridge-loop-test-shim.cmd"
    shim.write_text("@echo off\nmore >nul\necho shim answer\n", encoding="utf-8", newline="\r\n")
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ.get("PATH", ""))
    monkeypatch.setenv("PATHEXT", ".COM;.EXE;.BAT;.CMD")
    assert run_once(fake_hub, "bridge-loop-test-shim") == 0
    assert request_bodies(fake_hub, "/result")[0]["result"].strip() == "shim answer"


@pytest.mark.parametrize("flag", ["--timeout", "--interval"])
@pytest.mark.parametrize("value", ["0", "-1", "nan", "inf"])
def test_invalid_timing_values_are_rejected(flag, value):
    with pytest.raises(SystemExit) as exc:
        bridge_loop.main(["--model", "copilot", "--cmd", "unused", flag, value, "--once"])
    assert exc.value.code != 0


def test_stdin_result_prints_prompt_and_submits_multiline_answer(fake_hub, monkeypatch, capsys):
    import io

    monkeypatch.setattr(sys, "stdin", io.StringIO("First line\nSecond line\n"))
    assert bridge_loop.main(
        ["--hub", fake_hub.url, "--model", "muse", "--stdin-result", "--once"]
    ) == 0
    captured = capsys.readouterr()
    assert "TASK #42" in captured.out
    assert "Write a useful answer" in captured.out
    assert "A short board brief." in captured.out
    assert TOKEN not in captured.out + captured.err
    assert request_bodies(fake_hub, "/claim")[0]["model"] == "muse"
    assert request_bodies(fake_hub, "/result") == [
        {"result": "First line\nSecond line\n", "cost": 0.0}
    ]
    assert not request_bodies(fake_hub, "/fail")


def test_stdin_result_times_out_and_heartbeats_with_open_pipe(fake_hub):
    env = os.environ.copy()
    env["BRIDGE_TOKEN"] = TOKEN
    # Keep stdin open, with a short heartbeat interval. The fake hub uses HTTP;
    # certificate-store loading must not consume this subprocess's time budget.
    code = (
        "from scripts import bridge_loop; "
        "bridge_loop.HEARTBEAT_SECONDS = 0.05; "
        "bridge_loop.bridge_cli._ssl_context = lambda: None; "
        "raise SystemExit(bridge_loop.main())"
    )
    proc = subprocess.Popen(
        [sys.executable, "-u", "-c", code, "--hub", fake_hub.url, "--model", "copilot",
         "--stdin-result", "--once", "--timeout", "0.3"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
    )
    try:
        # wait() deliberately keeps the write end open, so EOF cannot unblock the reader.
        # Allow interpreter startup and HTTP work outside the 0.3s input deadline.
        assert proc.wait(timeout=15) == 1
        stdout = proc.stdout.read().decode("utf-8", errors="replace")
        stderr = proc.stderr.read().decode("utf-8", errors="replace")
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()
    assert "TASK #42" in stdout
    assert "Input timed out." in stderr
    assert TOKEN not in stdout + stderr
    assert request_bodies(fake_hub, "/heartbeat")
    assert len(request_bodies(fake_hub, "/release")) == 1
    assert not request_bodies(fake_hub, "/fail")
    assert not request_bodies(fake_hub, "/result")
    paths = [path for _method, path, _body, _headers in fake_hub.requests]
    assert paths.index("/tasks/42/heartbeat") < paths.index("/tasks/42/release")


def test_stdin_result_interrupt_releases_claim(fake_hub, monkeypatch):
    import io

    class BlockingInput(io.StringIO):
        def read(self, *args):
            finished.wait(2)
            return ""

    finished = threading.Event()
    original_request = bridge_loop._request

    def interrupted_heartbeat(method, hub, path, token, body=None, **kwargs):
        if path.endswith("/heartbeat"):
            raise KeyboardInterrupt
        return original_request(method, hub, path, token, body, **kwargs)

    monkeypatch.setattr(sys, "stdin", BlockingInput())
    monkeypatch.setattr(bridge_loop, "HEARTBEAT_SECONDS", 0.03)
    monkeypatch.setattr(bridge_loop, "_request", interrupted_heartbeat)
    try:
        assert bridge_loop.main(
            ["--hub", fake_hub.url, "--model", "claude_duet", "--stdin-result", "--once", "--timeout", "1"]
        ) == 130
    finally:
        finished.set()
    assert len(request_bodies(fake_hub, "/release")) == 1
    assert not request_bodies(fake_hub, "/fail")
    assert not request_bodies(fake_hub, "/result")


@pytest.mark.parametrize("arguments", [
    ["--model", "muse", "--stdin-result"],
    ["--model", "muse", "--stdin-result", "--cmd", "unused", "--once"],
    ["--model", "muse", "--once"],
])
def test_stdin_result_mode_rejects_invalid_combinations(arguments):
    with pytest.raises(SystemExit) as exc:
        bridge_loop.main(arguments)
    assert exc.value.code != 0


def test_stdin_result_empty_answer_releases_claim(fake_hub, monkeypatch):
    import io

    monkeypatch.setattr(sys, "stdin", io.StringIO(" \n"))
    assert bridge_loop.main(
        ["--hub", fake_hub.url, "--model", "muse", "--stdin-result", "--once"]
    ) == 1
    assert len(request_bodies(fake_hub, "/release")) == 1
    assert not request_bodies(fake_hub, "/fail")
    assert not request_bodies(fake_hub, "/result")


def test_stdin_result_no_work_does_not_read_or_print(fake_hub, monkeypatch, capsys):
    class UnreadableInput:
        def read(self, *args):
            pytest.fail("an idle poll must not read stdin")

    fake_hub.task = None
    monkeypatch.setattr(sys, "stdin", UnreadableInput())
    assert bridge_loop.main(
        ["--hub", fake_hub.url, "--model", "muse", "--stdin-result", "--once"]
    ) == 0
    captured = capsys.readouterr()
    assert captured.out == captured.err == ""
    assert len(fake_hub.requests) == 1


@pytest.fixture
def fake_muse_command(tmp_path, monkeypatch):
    """A local Muse-shaped command, including the Windows .cmd launcher."""
    directory = tmp_path / "fake Muse installation"
    directory.mkdir()
    script = directory / "fake muse.py"
    script.write_text(
        r'''
import json, os, sys, time
from pathlib import Path

args = sys.argv[1:]
prompt_file = Path(args[args.index("--prompt-file") + 1])
log = Path(os.environ["FAKE_BRIDGE_MUSE_LOG"])
leaked = sorted(key for key in os.environ if key.upper().startswith("HUB_")
                or key.upper() in ("BRIDGE_TOKEN", "EXTERNAL_AGENT_TOKEN", "DB_PATH")
                or key.upper().endswith(("_TOKEN", "_API_KEY")))
log.write_text(json.dumps({"args": args, "cwd": os.getcwd(), "leaked": leaked,
                          "home": os.environ.get("HOME"),
                          "prompt": prompt_file.read_text(encoding="utf-8")}), encoding="utf-8")
mode = os.environ.get("FAKE_BRIDGE_MUSE_MODE", "ok")
if mode == "nonzero":
    print("test-bridge-loop-private-token", file=sys.stderr)
    sys.exit(7)
if mode == "sleep":
    while True:
        Path(str(log) + ".beat").write_text(str(time.time()))
        time.sleep(0.03)
if mode == "heartbeat":
    time.sleep(0.3)
print("a diagnostic that is not JSON")
print(json.dumps(["not an event"]))
print(json.dumps({"payload": {"kind": "run_output_delta", "text": "partial answer"}}))
if mode == "missing":
    sys.exit(0)
if mode == "malformed":
    print('{"payload": broken test-bridge-loop-private-token')
    sys.exit(0)
text = "  Final answer: caf\u00e9\nsecond line.  "
if mode == "empty":
    text = " \n"
if mode == "nonstring":
    text = {"secret": "test-bridge-loop-private-token"}
terminal = "failed" if mode == "failed" else "completed"
print(json.dumps({"payload": {"kind": "run_terminal", "terminal": terminal, "text": text,
                             "reason": "test-bridge-loop-private-token"}}))
if mode == "latest_failed":
    print(json.dumps({"payload": {"kind": "run_terminal", "terminal": "failed",
                                 "reason": "test-bridge-loop-private-token"}}))
''',
        encoding="utf-8",
    )
    if os.name == "nt":
        launcher = directory / "muse.cmd"
        launcher.write_text(
            f'@"{sys.executable}" "{script}" %*\n@exit /b %ERRORLEVEL%\n',
            encoding="utf-8", newline="\r\n",
        )
    else:
        launcher = directory / "muse"
        launcher.write_text(
            f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(script))} "$@"\n',
            encoding="utf-8",
        )
        launcher.chmod(0o755)
    argv = [str(launcher), "exec"]
    command = subprocess.list2cmdline(argv) if os.name == "nt" else shlex.join(argv)
    log = tmp_path / "fake-muse-log.json"
    monkeypatch.setenv("FAKE_BRIDGE_MUSE_LOG", str(log))
    return command, log


def run_muse_once(hub, command, *extra):
    return bridge_loop.main(
        ["--hub", hub.url, "--model", "muse", "--adapter", "muse",
         "--cmd", command, "--once", *extra]
    )


def test_muse_adapter_uses_read_only_prompt_file_and_submits_final_answer(
    fake_hub, fake_muse_command, monkeypatch, capsys,
):
    command, log = fake_muse_command
    fake_hub.task["title"] = "Write a useful answer: caf\u00e9 \u96ea"
    for key in ("HUB_TOKEN", "EXTERNAL_AGENT_TOKEN", "HUB_CLIENTS", "HUB_TOKENS_FILE",
                "DB_PATH", "OTHER_TOKEN", "PROVIDER_API_KEY"):
        monkeypatch.setenv(key, TOKEN)
    monkeypatch.setenv("HOME", "test-muse-home")
    assert run_muse_once(fake_hub, command) == 0
    assert request_bodies(fake_hub, "/claim") == [{"model": "muse", "capabilities": {}}]
    assert request_bodies(fake_hub, "/result") == [
        {"result": "Final answer: caf\u00e9\nsecond line.", "cost": 0.0}
    ]
    seen = json.loads(log.read_text(encoding="utf-8"))
    args = seen["args"]
    assert args[0] == "exec"
    for flag in ("--json", "--disable-write", "--disable-shell", "--disable-web-tools",
                 "--disable-request-user-input", "--no-session-log"):
        assert flag in args
    assert args[args.index("--approval-mode") + 1] == "never"
    workspace = Path(args[args.index("--workspace") + 1])
    prompt_file = Path(args[args.index("--prompt-file") + 1])
    assert workspace == Path(seen["cwd"]) == prompt_file.parent
    assert workspace != Path.cwd()
    assert "TASK #42" in seen["prompt"]
    assert "caf\u00e9 \u96ea" in seen["prompt"]
    assert "A short board brief." in seen["prompt"]
    assert seen["leaked"] == []
    assert seen["home"] == "test-muse-home"
    assert not workspace.exists()
    captured = capsys.readouterr()
    assert captured.out == "Submitted result for task #42.\n"
    assert captured.err == ""


@pytest.mark.parametrize("mode", [
    "nonzero", "missing", "malformed", "failed", "empty", "nonstring", "latest_failed",
])
def test_muse_adapter_releases_failures_without_submitting_events_or_printing_output(
    fake_hub, fake_muse_command, monkeypatch, capsys, mode,
):
    command, log = fake_muse_command
    monkeypatch.setenv("FAKE_BRIDGE_MUSE_MODE", mode)
    assert run_muse_once(fake_hub, command) == 1
    assert not request_bodies(fake_hub, "/result")
    releases = request_bodies(fake_hub, "/release")
    assert len(releases) == 1
    assert not request_bodies(fake_hub, "/fail")
    assert TOKEN not in json.dumps(releases)
    seen = json.loads(log.read_text(encoding="utf-8"))
    assert not Path(seen["cwd"]).exists()
    captured = capsys.readouterr()
    assert TOKEN not in captured.out + captured.err
    assert "Traceback" not in captured.out + captured.err


def test_muse_adapter_heartbeats_while_waiting_for_terminal_answer(
    fake_hub, fake_muse_command, monkeypatch,
):
    command, _log = fake_muse_command
    monkeypatch.setenv("FAKE_BRIDGE_MUSE_MODE", "heartbeat")
    monkeypatch.setattr(bridge_loop, "HEARTBEAT_SECONDS", 0.05)
    assert run_muse_once(fake_hub, command, "--timeout", "3") == 0
    assert request_bodies(fake_hub, "/heartbeat")
    assert request_bodies(fake_hub, "/result")[0]["result"] == "Final answer: caf\u00e9\nsecond line."


def test_muse_adapter_timeout_kills_its_tree_and_removes_prompt_file(
    fake_hub, fake_muse_command, monkeypatch,
):
    command, log = fake_muse_command
    monkeypatch.setenv("FAKE_BRIDGE_MUSE_MODE", "sleep")
    monkeypatch.setattr(bridge_loop, "HEARTBEAT_SECONDS", 0.05)
    assert run_muse_once(fake_hub, command, "--timeout", "1.5") == 1
    assert request_bodies(fake_hub, "/heartbeat")
    assert len(request_bodies(fake_hub, "/release")) == 1
    assert not request_bodies(fake_hub, "/fail")
    assert not request_bodies(fake_hub, "/result")
    seen = json.loads(log.read_text(encoding="utf-8"))
    assert not Path(seen["cwd"]).exists()
    beat = Path(str(log) + ".beat")
    last_beat = beat.read_text()
    time.sleep(0.12)
    assert beat.read_text() == last_beat


def test_muse_adapter_interrupt_releases_claim_and_removes_prompt_file(
    fake_hub, fake_muse_command, monkeypatch,
):
    command, log = fake_muse_command
    monkeypatch.setenv("FAKE_BRIDGE_MUSE_MODE", "sleep")
    monkeypatch.setattr(bridge_loop, "HEARTBEAT_SECONDS", 0.05)
    original_request = bridge_loop._request

    def interrupt_after_launch(method, hub, path, token, body=None, **kwargs):
        if path.endswith("/heartbeat") and Path(str(log) + ".beat").exists():
            raise KeyboardInterrupt
        return original_request(method, hub, path, token, body, **kwargs)

    monkeypatch.setattr(bridge_loop, "_request", interrupt_after_launch)
    assert run_muse_once(fake_hub, command, "--timeout", "3") == 130
    assert len(request_bodies(fake_hub, "/release")) == 1
    assert not request_bodies(fake_hub, "/result")
    assert not request_bodies(fake_hub, "/fail")
    seen = json.loads(log.read_text(encoding="utf-8"))
    assert not Path(seen["cwd"]).exists()
    beat = Path(str(log) + ".beat")
    last_beat = beat.read_text()
    time.sleep(0.12)
    assert beat.read_text() == last_beat


def test_muse_adapter_idle_poll_does_not_launch_cli(fake_hub, monkeypatch, capsys):
    fake_hub.task = None

    def unexpected_command(*_args, **_kwargs):
        pytest.fail("an idle Muse poll must not launch the CLI")

    monkeypatch.setattr(bridge_loop, "run_muse_command", unexpected_command)
    assert run_muse_once(fake_hub, "unused exec") == 0
    assert len(fake_hub.requests) == 1
    captured = capsys.readouterr()
    assert captured.out == captured.err == ""


@pytest.mark.parametrize("arguments", [
    ["--model", "copilot", "--adapter", "muse", "--cmd", "unused exec", "--once"],
    ["--model", "claude_duet", "--adapter", "muse", "--cmd", "unused exec", "--once"],
    ["--model", "muse", "--adapter", "muse", "--stdin-result", "--once"],
])
def test_muse_adapter_rejects_invalid_modes_before_hub_access(arguments, monkeypatch):
    def unexpected_credentials():
        pytest.fail("invalid Muse arguments must be rejected before loading credentials")

    monkeypatch.setattr(bridge_loop.bridge_cli, "load_token", unexpected_credentials)
    with pytest.raises(SystemExit) as exc:
        bridge_loop.main(arguments)
    assert exc.value.code != 0
