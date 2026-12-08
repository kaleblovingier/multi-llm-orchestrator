"""Hub-side Grokbot wrapper. Talks to the xAI OpenAI-compatible API.

A 403 permission-denied / credit / spend-limit response marks the grokbot
provider unavailable, posts an event, releases the in-flight task without
counting a model failure, and backs off. This file never retries a 403 in a
tight loop.
"""

from __future__ import annotations

import json
import logging
import os
from typing import Any, Optional
from urllib import error, request

from wrappers.base import BaseWrapper, ProviderBlocked, board_prompt

log = logging.getLogger("wrappers.grokbot")

DEFAULT_BASE = "https://api.x.ai/v1"
DEFAULT_BACKOFF = 60.0

CREDIT_HINTS = (
    "permission",
    "denied",
    "credit",
    "credits",
    "spend",
    "quota",
    "billing",
    "insufficient",
    "limit",
    "resource_exhausted",
    "out of",
)


class XAIError(RuntimeError):
    pass


class CreditExhausted(XAIError, ProviderBlocked):
    """xAI refused the call for credits, spend limit, or permission-denied (403)."""


def is_credit_or_spend_error(status: int, body: str) -> bool:
    """True for 403 permission-denied / credit / spend-limit style errors, and 402."""
    if status == 402:
        return True
    if status != 403:
        return False
    text = (body or "").lower()
    if not text:
        return True
    return any(h in text for h in CREDIT_HINTS)


def _settings():
    from hub.config import get_settings

    return get_settings()


def chat(
    messages: list[dict[str, str]],
    *,
    api_key: Optional[str] = None,
    model: Optional[str] = None,
    base_url: Optional[str] = None,
    max_tokens: int = 512,
    timeout: float = 60.0,
) -> dict[str, Any]:
    settings = None
    try:
        settings = _settings()
    except Exception:
        pass
    key = api_key if api_key is not None else (settings.xai_api_key if settings else os.environ.get("XAI_API_KEY", ""))
    model_name = model or (settings.xai_model if settings else os.environ.get("XAI_MODEL", "grok-3"))
    base = (base_url or (settings.xai_base_url if settings else os.environ.get("XAI_BASE_URL", DEFAULT_BASE))).rstrip("/")
    if not key:
        raise XAIError("XAI_API_KEY is not set")
    payload = json.dumps(
        {
            "model": model_name,
            "messages": messages,
            "max_tokens": max_tokens,
        }
    ).encode("utf-8")
    req = request.Request(
        f"{base}/chat/completions",
        data=payload,
        method="POST",
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
        },
    )
    try:
        with request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        if is_credit_or_spend_error(exc.code, body):
            raise CreditExhausted(f"xAI HTTP {exc.code}: {body}") from exc
        raise XAIError(f"xAI HTTP {exc.code}: {body}") from exc


def _message_text(resp: dict[str, Any]) -> str:
    choices = resp.get("choices") or []
    if not choices:
        return ""
    return (choices[0].get("message") or {}).get("content") or ""


def _precheck(task_id: int = 0) -> None:
    """Refuse the call if the grokbot call-count cap or rate limit is hit."""
    try:
        from hub.config import MODELS
        from hub.spend import BudgetExceeded, guard_call

        meta = MODELS["grokbot"]
        if meta["cap_type"] == "none":
            return
        guard_call(meta["provider"], meta["cap_type"], 1.0 if meta["cap_type"] == "calls" else 0.0)
    except BudgetExceeded as exc:
        raise CreditExhausted(str(exc)) from exc
    except ImportError:
        return


def _record(task_id: int = 0) -> None:
    try:
        from hub.config import MODELS
        from hub.spend import record_actual

        meta = MODELS["grokbot"]
        if meta["cap_type"] == "none":
            return
        actual = 1.0 if meta["cap_type"] == "calls" else 0.0
        if actual > 0:
            record_actual(meta["provider"], meta["cap_type"], actual, task_id=task_id, model="grokbot")
    except ImportError:
        return


def handle_credit_limit(reason: str, task_id: int = 0, db_path: Optional[str] = None) -> None:
    """Mark grokbot unavailable and post an event. Does not increment failures."""
    try:
        from hub.spend import mark_provider_unavailable

        mark_provider_unavailable("grokbot", reason, task_id=task_id, db_path=db_path)
    except Exception:
        log.exception("could not mark grokbot unavailable")


def summarize(history: list[dict[str, Any]], task: dict | None = None) -> str:
    """Compress board history into a short brief for Qwen. Used by GET /context."""
    title = (task or {}).get("title") or ""
    task_id = (task or {}).get("id") or 0
    lines = []
    for event in history[:50]:
        body = (event.get("body") or "")[:400]
        lines.append(f"{event.get('model')}: {event.get('kind')}: {body}")
    transcript = "\n".join(lines) or "(no events)"
    messages = [
        {
            "role": "system",
            "content": "You compress a multi-model task board into a brief of at most 3 sentences. No preamble.",
        },
        {
            "role": "user",
            "content": f"Task: {title}\n\nBoard history:\n{transcript}",
        },
    ]
    _precheck(task_id)
    try:
        resp = chat(messages, max_tokens=200)
    except CreditExhausted as exc:
        handle_credit_limit(f"summarizer blocked: {exc}", task_id=task_id)
        raise
    _record(task_id)
    text = _message_text(resp).strip()
    return text or "Board brief: summarizer returned an empty response."


class GrokbotWrapper(BaseWrapper):
    def __init__(self, hub_url: str, token: str, **kwargs: Any) -> None:
        backoff = float(kwargs.pop("backoff_seconds", os.environ.get("GROKBOT_BACKOFF_SECONDS", DEFAULT_BACKOFF)))
        super().__init__(model="grokbot", hub_url=hub_url, token=token, **kwargs)
        self._backoff_secs = backoff

    def execute(self, task: dict, context: dict | None = None) -> str:
        _precheck(task.get("id") or 0)
        try:
            resp = chat(
                [
                    {
                        "role": "system",
                        "content": "You are Grokbot, a member of a multi-model orchestration board.",
                    },
                    {"role": "user", "content": board_prompt(task, context)},
                ],
                max_tokens=512,
            )
        except CreditExhausted as exc:
            handle_credit_limit(str(exc), task_id=task.get("id") or 0)
            raise
        _record(task.get("id") or 0)
        return _message_text(resp).strip() or "(empty grokbot response)"

    def on_provider_blocked(self, exc: ProviderBlocked) -> None:
        self.back_off(self._backoff_secs)


def main() -> None:
    import logging

    logging.basicConfig(level=logging.INFO)
    hub = os.environ.get("HUB_URL", "http://127.0.0.1:8000")
    token = os.environ.get("HUB_TOKEN") or os.environ.get("GROKBOT_TOKEN", "")
    if not token:
        raise SystemExit("Set HUB_TOKEN for the grokbot wrapper")
    if not os.environ.get("XAI_API_KEY"):
        raise SystemExit("Set XAI_API_KEY")
    GrokbotWrapper(hub, token).run()


if __name__ == "__main__":
    main()
