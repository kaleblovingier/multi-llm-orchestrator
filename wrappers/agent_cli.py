"""Shared runner for headless agent CLIs (Muse Code, Hermes).

Each wrapper runs its CLI in an empty temp folder, without the hub's tokens,
keys or secret file paths in its environment, with stdin closed. A timeout
kills the whole process tree; a non-zero exit raises AgentCliError, which the
base wrapper turns into a failed task, or ProviderBlocked when stderr says the
agent's own infrastructure is down, which releases the task without a failure.
"""

from __future__ import annotations

import contextlib
import os
import subprocess
from typing import Sequence

from wrappers.base import ProviderBlocked


class AgentCliError(RuntimeError):
    pass


def task_prompt(task: dict) -> str:
    # Only the task's own text: board history can carry instructions from non-admin clients.
    return "\n\n".join(part for part in (task.get("title"), task.get("description")) if part)


def precheck(provider: str) -> None:
    """Refuse the run once today's call cap is used (the same guard Gemini uses)."""
    from hub.spend import BudgetExceeded, RateLimited, guard_call

    try:
        guard_call(provider, "calls", 1.0)
    except (BudgetExceeded, RateLimited) as exc:
        raise ProviderBlocked(str(exc)) from exc


def record_call(provider: str, model: str, task_id: int) -> None:
    from hub.spend import record_daily_actual

    record_daily_actual(provider, 1.0, task_id=task_id, model=model)


def hub_token(model: str) -> str:
    """This model's token from HUB_CLIENTS (loaded from .env by hub.config)."""
    from hub.config import get_settings

    return next((tok for tok, cid in get_settings().clients.items() if cid == model), "")


def clean_env() -> dict[str, str]:
    """This process's environment minus the hub's tokens, keys and secret file paths."""
    return {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("HUB_") and k != "DB_PATH" and not k.endswith(("_TOKEN", "_API_KEY"))
    }


def kill_tree(proc: subprocess.Popen) -> None:
    # A .cmd launcher runs cmd -> ... -> the agent; killing only cmd leaves the agent holding stdout.
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
    else:
        proc.kill()  # shortcut: kills only the direct child; fine while the agents run on the Windows Dell


def run_cli(argv: Sequence[str], cwd: str, timeout: float, name: str, infra_hints: Sequence[str] = ()) -> str:
    """Run argv in cwd and return its stdout; raise AgentCliError on a timeout or a non-zero exit.

    A non-zero exit whose stderr contains one of infra_hints (lowercase) means the agent's own
    infrastructure failed, not the model: it raises ProviderBlocked, which releases the task.
    """
    proc = subprocess.Popen(
        list(argv),
        cwd=cwd,
        env=clean_env(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        encoding="utf-8",
        errors="replace",
    )
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        kill_tree(proc)
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.communicate(timeout=10)  # bounded, so a stray child can't hang the wrapper
        raise AgentCliError(f"{name} timed out after {timeout:.0f}s") from None
    if proc.returncode != 0:
        detail = f"{name} exited {proc.returncode}: {err.strip()[-300:]}"
        if any(hint in err.lower() for hint in infra_hints):
            raise ProviderBlocked(detail)
        raise AgentCliError(detail)
    return out
