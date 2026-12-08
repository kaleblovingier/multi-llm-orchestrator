"""Muse Code wrapper: runs `muse exec` headless on the owner's Muse subscription.

Muse only gets tasks the admin client created (hub/router.py), and only their
title and description, never board history. Every run is read-only (no writes,
shell or web tools), rooted in an empty temp workspace, without the hub's
tokens, keys or secret paths in its environment (wrappers/agent_cli.py). Each
run counts against a daily call cap (SPEND_CAP_MUSE_CODE_CALLS, default 50),
not an API dollar cap. A non-zero exit, the 5-minute timeout, or output without
a final answer fails the task.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from pathlib import Path
from typing import Any

from wrappers.agent_cli import AgentCliError, hub_token, precheck, record_call, run_cli, task_prompt
from wrappers.base import BaseWrapper

MODEL = "muse_code"
DEFAULT_MUSE_BIN = os.path.expandvars(r"%LOCALAPPDATA%\Programs\muse\muse.cmd")
DEFAULT_TIMEOUT = 300.0
# Writes stay off: there is no per-task opt-in yet.
READ_ONLY_ARGS = (
    "--json",
    "--approval-mode",
    "never",
    "--disable-write",
    "--disable-shell",
    "--disable-web-tools",
    "--disable-request-user-input",
    "--no-session-log",
)

MuseCodeError = AgentCliError


def final_answer(stdout: str) -> str:
    """Return the final answer from `muse exec --json` output: the run's terminal event."""
    for line in reversed(stdout.splitlines()):
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        payload = event.get("payload") if isinstance(event, dict) else None
        if not isinstance(payload, dict) or payload.get("kind") != "run_terminal":
            continue
        if payload.get("terminal") != "completed":
            raise MuseCodeError(f"muse run {payload.get('terminal')}: {payload.get('reason')}")
        return (payload.get("text") or "").strip()
    raise MuseCodeError("muse output has no final answer")


def run_muse(prompt: str, muse_bin: str = DEFAULT_MUSE_BIN, timeout: float = DEFAULT_TIMEOUT) -> str:
    """Run one read-only `muse exec` and return its final answer."""
    with tempfile.TemporaryDirectory(prefix="muse-code-", ignore_cleanup_errors=True) as work:
        prompt_file = Path(work, "prompt.txt")
        prompt_file.write_text(prompt, encoding="utf-8")
        # shortcut: --workspace roots Muse's tools here but isn't an OS sandbox; its reads may
        # still reach files the owner's account can, so only admin-created tasks get here.
        # Long-term fix: run Muse as a separate low-privilege Windows account.
        argv = [muse_bin, "exec", *READ_ONLY_ARGS, "--workspace", work, "--prompt-file", str(prompt_file)]
        out = run_cli(argv, work, timeout, "muse")
    return final_answer(out)


class MuseCodeWrapper(BaseWrapper):
    def __init__(
        self,
        hub_url: str,
        token: str,
        muse_bin: str = DEFAULT_MUSE_BIN,
        timeout: float = DEFAULT_TIMEOUT,
        **kwargs: Any,
    ) -> None:
        super().__init__(model=MODEL, hub_url=hub_url, token=token, **kwargs)
        self.muse_bin = muse_bin
        self.timeout = timeout

    def execute(self, task: dict, context: dict | None = None) -> str:
        precheck(MODEL)
        try:
            text = run_muse(task_prompt(task), self.muse_bin, self.timeout)
        finally:
            record_call(MODEL, MODEL, task.get("id") or 0)  # a failed or timed-out run still used the allowance
        return text or "(empty muse_code response)"


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    hub = os.environ.get("HUB_URL", "http://127.0.0.1:8000")
    token = hub_token(MODEL)
    if not token:
        raise SystemExit("Add a muse_code:<token> entry to HUB_CLIENTS")
    MuseCodeWrapper(hub, token).run()


if __name__ == "__main__":
    main()
