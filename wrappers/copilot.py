"""Copilot wrapper: answer-only `copilot -p` runs on the owner's GitHub Copilot plan.

Same isolation as Muse Code (wrappers/agent_cli.py): admin-created tasks only,
title and description only, an empty temp folder, no hub tokens in its
environment. The CLI is non-interactive and every tool is denied (no
--allow-all* flags). A non-zero exit or the 5-minute timeout fails the task.
Calls count against SPEND_CAP_COPILOT_CALLS (default 20 a day). The model
stays a bridge model, so `external_agent` can still claim as `copilot`; the
atomic claim stops the wrapper and the bridge taking the same task.
Invoked as `node npm-loader.js` (never copilot.cmd) so cmd.exe cannot split
a multi-line `-p` prompt.
"""

from __future__ import annotations

import logging
import os
import tempfile
from pathlib import Path
from typing import Any, Sequence

from wrappers.agent_cli import AgentCliError, hub_token, precheck, record_call, run_cli, task_prompt
from wrappers.base import BaseWrapper

MODEL = "copilot"
_LOADER = Path(os.path.expandvars(r"%APPDATA%\npm")) / "node_modules" / "@github" / "copilot" / "npm-loader.js"
DEFAULT_COPILOT_CMD = ("node", str(_LOADER)) if _LOADER.is_file() else ("copilot",)
DEFAULT_TIMEOUT = 300.0
# Answer-only: no --allow-all / --allow-all-tools / --allow-all-paths / --allow-all-urls / --yolo.
ANSWER_ONLY_ARGS = (
    "-s",
    "--no-ask-user",
    "--disable-builtin-mcps",
    "--no-custom-instructions",
    "--deny-tool",
    "shell",
    "--deny-tool",
    "write",
    "--deny-tool",
    "read",
    "--deny-tool",
    "memory",
    "--deny-tool",
    "url",
)

CopilotError = AgentCliError


def run_copilot(
    prompt: str,
    copilot_cmd: Sequence[str] = DEFAULT_COPILOT_CMD,
    timeout: float = DEFAULT_TIMEOUT,
) -> str:
    """Run one answer-only `copilot -p` and return its stdout."""
    with tempfile.TemporaryDirectory(prefix="copilot-", ignore_cleanup_errors=True) as work:
        argv = [*copilot_cmd, "-p", prompt, *ANSWER_ONLY_ARGS]
        out = run_cli(argv, work, timeout, "copilot")
    return out.strip()


class CopilotWrapper(BaseWrapper):
    def __init__(
        self,
        hub_url: str,
        token: str,
        copilot_cmd: Sequence[str] = DEFAULT_COPILOT_CMD,
        timeout: float = DEFAULT_TIMEOUT,
        **kwargs: Any,
    ) -> None:
        super().__init__(model=MODEL, hub_url=hub_url, token=token, **kwargs)
        self.copilot_cmd = list(copilot_cmd)
        self.timeout = timeout

    def execute(self, task: dict, context: dict | None = None) -> str:
        precheck(MODEL)
        try:
            text = run_copilot(task_prompt(task), self.copilot_cmd, self.timeout)
        finally:
            record_call(MODEL, MODEL, task.get("id") or 0)  # a failed or timed-out run still used the allowance
        return text or "(empty copilot response)"


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    hub = os.environ.get("HUB_URL", "http://127.0.0.1:8000")
    token = hub_token(MODEL)
    if not token:
        raise SystemExit("Add a copilot:<token> entry to HUB_CLIENTS")
    CopilotWrapper(hub, token).run()


if __name__ == "__main__":
    main()
