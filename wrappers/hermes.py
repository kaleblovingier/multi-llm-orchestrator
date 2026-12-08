"""Hermes Agent wrapper: one-shot `hermes -z` runs on the local abliterated Qwen in Ollama.

Same isolation as Muse Code (wrappers/agent_cli.py): admin-created tasks only,
title and description only, an empty temp folder, no hub tokens in its
environment. Hermes's gateway reaches Slack and WhatsApp, and one-shot mode
auto-approves tool calls, so only the `todo` toolset (an in-memory planning
list) is enabled: no messaging, browser, terminal, file or code tools.
--safe-mode also turns off plugins and MCP servers; because it ignores
config.yaml, the provider and model are pinned on the command line to the local
abliterated Qwen at http://127.0.0.1:11434/v1, not Grok. If the usage report shows an estimated cost under ZERO_SPEND, the task
fails and Hermes takes no more tasks that day. A non-zero exit or the 5-minute
timeout fails the task; calls count against SPEND_CAP_HERMES_CALLS (default 50
a day). A gateway error (down, draining for an update, refusing this client) is
not the model's failure: the task goes back without one, the call counts only
if a turn ran, and Hermes stays off the router until an admin clears it with
POST /providers/hermes/available.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from pathlib import Path
from typing import Any, Sequence

from wrappers.agent_cli import AgentCliError, hub_token, precheck, record_call, run_cli, task_prompt
from wrappers.base import BaseWrapper, ProviderBlocked

MODEL = "hermes"
# The .exe, never hermes.cmd: cmd.exe would parse the prompt and run anything after an `&`.
DEFAULT_HERMES_CMD = (os.path.expandvars(r"%LOCALAPPDATA%\hermes\bin\hermes.exe"),)
DEFAULT_TIMEOUT = 300.0
HERMES_ARGS = ("--safe-mode", "--ignore-rules", "-t", "todo", "--provider", "custom", "--base-url", "http://127.0.0.1:11434/v1", "-m", "lukey03/qwen3.5-9b-abliterated")
# Gateway trouble, not the model's: one-shot mode prints every gateway refusal as "Error: Gateway <state>: <reason>".
INFRA_HINTS = ("error: gateway", "gateway draining", "update_paused", "gateway connection failed",
               "gateway inaccessible", "gateway_elevated", "hermes update", "hermes gateway restart")


def reported_cost(usage_file: Path) -> float:
    """Estimated USD cost from Hermes's --usage-file report, auxiliary calls included (0 if none)."""
    try:
        report = json.loads(usage_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0.0
    if not isinstance(report, dict):
        return 0.0
    total = (report.get("total_including_auxiliary") or {}).get("estimated_cost_usd")
    cost = report.get("estimated_cost_usd") if total is None else total
    return float(cost or 0.0)


def _stop_for_today() -> None:
    """Use up today's call cap so the router skips Hermes until tomorrow."""
    from hub.config import get_settings
    from hub.spend import record_daily_actual

    record_daily_actual(MODEL, get_settings().daily_cap_for(MODEL) or 1.0, model=MODEL)


class HermesWrapper(BaseWrapper):
    def __init__(
        self,
        hub_url: str,
        token: str,
        hermes_cmd: Sequence[str] = DEFAULT_HERMES_CMD,
        timeout: float = DEFAULT_TIMEOUT,
        **kwargs: Any,
    ) -> None:
        super().__init__(model=MODEL, hub_url=hub_url, token=token, **kwargs)
        self.hermes_cmd = list(hermes_cmd)
        self.timeout = timeout

    def execute(self, task: dict, context: dict | None = None) -> str:
        from hub.config import get_settings
        from hub.spend import mark_provider_unavailable

        precheck(MODEL)
        task_id = task.get("id") or 0
        with tempfile.TemporaryDirectory(prefix="hermes-", ignore_cleanup_errors=True) as work:
            usage = Path(work, "usage.json")
            argv = [*self.hermes_cmd, "-z", task_prompt(task), *HERMES_ARGS, "--usage-file", str(usage)]
            gateway_down = False
            try:
                text = run_cli(argv, work, self.timeout, "hermes", INFRA_HINTS)
            except ProviderBlocked as exc:
                gateway_down = True
                # Unguarded: if Hermes can't be parked, a failed task (bounded by attempts) beats a release loop.
                mark_provider_unavailable(MODEL, str(exc), task_id=task_id)
                raise
            finally:
                # A failed run still used the allowance, unless the gateway refused it before any turn:
                # Hermes writes its usage report only once a turn ran.
                if not gateway_down or usage.exists():
                    record_call(MODEL, MODEL, task_id)
                cost = reported_cost(usage)
                spent = cost > 0 and get_settings().zero_spend
                if spent:
                    _stop_for_today()  # even a failed run may have spent
        if spent:
            raise AgentCliError(f"hermes reported an estimated ${cost:.4f} under ZERO_SPEND; no more hermes runs today")
        return text.strip() or "(empty hermes response)"


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    hub = os.environ.get("HUB_URL", "http://127.0.0.1:8000")
    token = hub_token(MODEL)
    if not token:
        raise SystemExit("Add a hermes:<token> entry to HUB_CLIENTS")
    HermesWrapper(hub, token).run()


if __name__ == "__main__":
    main()
