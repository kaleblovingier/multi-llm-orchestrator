#!/usr/bin/env python3
"""Run a subscription CLI against bridge tasks, using only the standard library."""

from __future__ import annotations

import argparse
import json
import math
import os
import queue
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

if __package__:
    from . import bridge_cli
else:  # python scripts/bridge_loop.py
    import bridge_cli

HEARTBEAT_SECONDS = 60.0
_CREDENTIAL_ENV = {"BRIDGE_TOKEN", "HUB_TOKEN", "EXTERNAL_AGENT_TOKEN", "HUB_CLIENTS"}
_MUSE_READ_ONLY_ARGS = (
    "--json", "--approval-mode", "never", "--disable-write", "--disable-shell",
    "--disable-web-tools", "--disable-request-user-input", "--no-session-log",
)


class CommandError(Exception):
    """A fixed, credential-free explanation of a command failure."""


def _command_argv(command: str) -> str | list[str]:
    if os.name != "nt":
        return shlex.split(command)
    # CreateProcess does not search PATHEXT for CLI shims such as muse.cmd.
    # Resolve only the executable, preserving native quoting in its arguments.
    match = re.fullmatch(r'\s*(?:"([^"]+)"|(\S+))(.*)', command, re.DOTALL)
    if match:
        executable = shutil.which(match.group(1) or match.group(2))
        if executable:
            return subprocess.list2cmdline([executable]) + match.group(3)
    return command


def _stop_command(proc: subprocess.Popen) -> None:
    """Stop only the process tree we started, with bounded cleanup waits."""
    try:
        if os.name == "nt":
            # CLI .cmd launchers can leave grandchildren holding stdout open.
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, subprocess.TimeoutExpired):
        pass
    if proc.poll() is None:
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.communicate(timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        pass


def run_command(
    command: str,
    prompt: str,
    *,
    timeout: float,
    heartbeat: Callable[[], None],
    cwd: str | None = None,
    env: dict[str, str] | None = None,
) -> str:
    """Feed UTF-8 stdin and drain stdout while enforcing timeout and heartbeats."""
    # Windows CreateProcess understands native quoting and backslash paths.
    # POSIX requires an argv list; neither path adds a shell around the command.
    argv = _command_argv(command)
    child_env = {
        k: v for k, v in (os.environ if env is None else env).items()
        if k.upper() not in _CREDENTIAL_ENV
    }
    # On Windows communicate(input=..., timeout=...) writes stdin synchronously;
    # an unread full pipe can block past the timeout. A deleted-on-close file
    # supplies the same stdin without a blocking write to the child.
    with tempfile.TemporaryFile() as prompt_input:
        prompt_input.write(prompt.encode("utf-8"))
        prompt_input.seek(0)
        started = time.monotonic()
        try:
            proc = subprocess.Popen(
                argv,
                stdin=prompt_input,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                encoding="utf-8",
                errors="replace",
                env=child_env,
                cwd=cwd,
                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
                start_new_session=os.name != "nt",
            )
        except OSError:
            raise CommandError("Command could not be started.") from None
        try:
            next_heartbeat = started + HEARTBEAT_SECONDS
            while True:
                now = time.monotonic()
                remaining = timeout - (now - started)
                if remaining <= 0:
                    raise CommandError("Command timed out.")
                if now >= next_heartbeat:
                    try:
                        heartbeat()
                    except bridge_cli.BridgeError:
                        if time.monotonic() - started >= timeout:
                            raise CommandError("Command timed out.") from None
                        raise
                    next_heartbeat = time.monotonic() + HEARTBEAT_SECONDS
                    continue
                try:
                    stdout, _ = proc.communicate(timeout=min(remaining, next_heartbeat - now))
                    break
                except subprocess.TimeoutExpired:
                    pass
        except BaseException:
            _stop_command(proc)
            raise
    if proc.returncode != 0:
        raise CommandError(f"Command exited with code {proc.returncode}.")
    if not stdout.strip():
        raise CommandError("Command returned an empty result.")
    return stdout


def _muse_answer(stdout: str) -> str:
    """Use only the last terminal event, never partial output or CLI diagnostics."""
    for line in reversed(stdout.splitlines()):
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        payload = event.get("payload") if isinstance(event, dict) else None
        if not isinstance(payload, dict) or payload.get("kind") != "run_terminal":
            continue
        if payload.get("terminal") != "completed":
            raise CommandError("Muse run did not complete.")
        answer = payload.get("text")
        if not isinstance(answer, str) or not answer.strip():
            raise CommandError("Muse returned an empty final answer.")
        return answer.strip()
    raise CommandError("Muse output has no final answer.")


def run_muse_command(
    command: str, prompt: str, *, timeout: float, heartbeat: Callable[[], None],
) -> str:
    """Adapt a Muse exec command prefix to prompt-file input and JSONL output."""
    # Preserve Muse's installed sign-in, but remove hub credentials and secret paths.
    child_env = {
        k: v for k, v in os.environ.items()
        if not k.upper().startswith("HUB_") and k.upper() != "DB_PATH"
        and not k.upper().endswith(("_TOKEN", "_API_KEY"))
    }
    with tempfile.TemporaryDirectory(prefix="bridge-muse-") as work:
        prompt_file = Path(work, "prompt.txt")
        prompt_file.write_text(prompt, encoding="utf-8")
        args = [*_MUSE_READ_ONLY_ARGS, "--workspace", work, "--prompt-file", str(prompt_file)]
        suffix = subprocess.list2cmdline(args) if os.name == "nt" else shlex.join(args)
        stdout = run_command(
            f"{command.rstrip()} {suffix}", "", timeout=timeout, heartbeat=heartbeat,
            cwd=work, env=child_env,
        )
        return _muse_answer(stdout)


def run_stdin_result(
    prompt: str, *, timeout: float, heartbeat: Callable[[], None],
) -> str:
    """Print the prompt and read an answer through EOF while maintaining the lease."""
    sys.stdout.write(prompt)
    if not prompt.endswith("\n"):
        sys.stdout.write("\n")
    sys.stdout.flush()
    answers: queue.Queue[tuple[bool, str]] = queue.Queue(maxsize=1)
    input_stream = sys.stdin

    def read_answer() -> None:
        try:
            answers.put((True, input_stream.read()))
        except Exception:
            answers.put((False, ""))

    started = time.monotonic()
    threading.Thread(target=read_answer, daemon=True).start()
    next_heartbeat = started + HEARTBEAT_SECONDS
    while True:
        now = time.monotonic()
        remaining = timeout - (now - started)
        if remaining <= 0:
            raise CommandError("Input timed out.")
        if now >= next_heartbeat:
            try:
                heartbeat()
            except bridge_cli.BridgeError:
                if time.monotonic() - started >= timeout:
                    raise CommandError("Input timed out.") from None
                raise
            next_heartbeat = time.monotonic() + HEARTBEAT_SECONDS
            continue
        try:
            ok, answer = answers.get(timeout=min(remaining, next_heartbeat - now))
        except queue.Empty:
            continue
        if not ok:
            raise CommandError("Could not read input.")
        if not answer.strip():
            raise CommandError("Input returned an empty result.")
        return answer


def _request(
    method: str,
    hub: str,
    path: str,
    token: str,
    body: dict | None = None,
    *,
    timeout: float = 30.0,
) -> tuple[int, Any]:
    try:
        status, payload = bridge_cli.request(method, f"{hub}{path}", token, body, timeout=timeout)
    except (bridge_cli.BridgeError, OSError, ValueError):
        # URLs, server details, and subprocess output can contain credentials.
        raise bridge_cli.BridgeError("Hub request failed.") from None
    if not 200 <= status < 300:
        raise bridge_cli.BridgeError(f"Hub request failed (HTTP {status}).")
    return status, payload


def run_once(
    *, model: str, command: str | None, hub: str, token: str, timeout: float,
    adapter: str = "stdin",
) -> int:
    status, task = _request("POST", hub, "/tasks/claim", token, {"model": model, "capabilities": {}})
    if status == 204:
        return 0
    if not isinstance(task, dict) or type(task.get("id")) is not int:
        raise bridge_cli.BridgeError("Hub returned an invalid task.")
    task_id = task["id"]
    settled = False
    try:
        try:
            _, context = _request("GET", hub, f"/tasks/{task_id}/context?window=8", token)
        except bridge_cli.BridgeError:
            context = {}
        prompt = bridge_cli.build_prompt(task, context if isinstance(context, dict) else {})
        deadline = time.monotonic() + timeout

        def heartbeat() -> None:
            _request(
                "POST", hub, f"/tasks/{task_id}/heartbeat", token, {},
                timeout=min(30.0, max(0.001, deadline - time.monotonic())),
            )

        try:
            if command is None:
                result = run_stdin_result(prompt, timeout=timeout, heartbeat=heartbeat)
            elif adapter == "muse":
                result = run_muse_command(command, prompt, timeout=timeout, heartbeat=heartbeat)
            else:
                result = run_command(command, prompt, timeout=timeout, heartbeat=heartbeat)
        except CommandError as exc:
            # A command/input error is an infrastructure miss, not a failed
            # answer. Leave the claim unsettled for the shared release below.
            sys.stderr.write(f"Task #{task_id}: {exc}\n")
            return 1
        _request("POST", hub, f"/tasks/{task_id}/result", token, {"result": result, "cost": 0.0})
        settled = True
        sys.stdout.write(f"Submitted result for task #{task_id}.\n")
        return 0
    finally:
        if not settled:
            try:
                _request(
                    "POST", hub, f"/tasks/{task_id}/release", token,
                    {"reason": "bridge loop interrupted or stopped before submission"},
                )
            except bridge_cli.BridgeError:
                sys.stderr.write(f"Could not release task #{task_id}; its lease will expire.\n")


def _positive_seconds(value: str) -> float:
    try:
        seconds = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError("must be a positive, finite number of seconds") from None
    if not math.isfinite(seconds) or seconds <= 0:
        raise argparse.ArgumentTypeError("must be a positive, finite number of seconds")
    return seconds


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", required=True, choices=bridge_cli.BRIDGE_MODELS)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--cmd", help="Command receiving stdin, or a Muse exec prefix with --adapter muse")
    source.add_argument("--stdin-result", action="store_true", help="Read the answer from stdin through EOF (requires --once)")
    parser.add_argument("--adapter", choices=("stdin", "muse"), default="stdin",
                        help="Command protocol (default: stdin); muse adds read-only flags and prompt-file input")
    parser.add_argument("--hub", default=None, help="Hub base URL (same defaults as bridge_cli.py)")
    parser.add_argument("--interval", type=_positive_seconds, default=15.0, help="Poll interval in seconds (default: 15)")
    parser.add_argument("--timeout", type=_positive_seconds, default=300.0, help="Result timeout in seconds (default: 300)")
    parser.add_argument("--once", action="store_true", help="Poll once, processing at most one task")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.stdin_result and not args.once:
        parser.error("--stdin-result requires --once")
    if args.adapter == "muse" and (args.cmd is None or args.model != "muse"):
        parser.error("--adapter muse requires --model muse and --cmd")
    if args.cmd is not None and not args.cmd.strip():
        parser.error("--cmd must not be empty")
    if args.cmd is not None and os.name != "nt":
        try:
            shlex.split(args.cmd)
        except ValueError:
            parser.error("--cmd contains invalid quoting")
    try:
        token = bridge_cli.load_token()
        hub = bridge_cli.load_hub_url(args.hub)
        while True:
            try:
                result = run_once(
                    model=args.model, command=args.cmd, hub=hub, token=token,
                    timeout=args.timeout, adapter=args.adapter,
                )
            except (bridge_cli.BridgeError, OSError, ValueError):
                sys.stderr.write("Bridge pass failed; check hub connectivity and credentials.\n")
                result = 1
            if args.once:
                return result
            time.sleep(args.interval)
    except bridge_cli.BridgeError:
        sys.stderr.write("Bridge configuration failed; configure an external_agent token.\n")
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
