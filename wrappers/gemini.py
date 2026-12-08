"""Hub-side Gemini wrapper. Talks to the Gemini REST generateContent API.

Free-tier by default: $0, with a daily call cap and a per-minute cap enforced
by the spend guard. A 429, 503, 500, UNAVAILABLE, or RESOURCE_EXHAUSTED
response first tries GEMINI_FALLBACK_MODELS in order, then marks the google
provider temporarily unavailable, releases the in-flight task without counting
a failure or attempt, and backs off with jitter. This file never retries those
errors in a tight loop.
"""

from __future__ import annotations

import json
import logging
import os
from typing import Any, Optional
from urllib import error, request

from wrappers.base import BaseWrapper, ProviderBlocked, board_prompt

log = logging.getLogger("wrappers.gemini")

DEFAULT_MODEL = "gemini-3.8-flash"
DEFAULT_BASE = "https://generativelanguage.googleapis.com/v1beta"
DEFAULT_BACKOFF = 60.0
DEFAULT_FALLBACK_MODELS = ("gemini-3.5-flash-lite", "gemini-3.1-flash-lite")

QUOTA_HINTS = (
    "quota",
    "resource_exhausted",
    "resource has been exhausted",
    "rate limit",
    "rate-limit",
    "too many requests",
    "exceeded",
)

UNAVAILABLE_HINTS = (
    "unavailable",
    "high demand",
    "overloaded",
    "try again",
    "resource_exhausted",
    "resource has been exhausted",
)


class GeminiError(RuntimeError):
    pass


class QuotaExceeded(GeminiError, ProviderBlocked):
    """Gemini refused the call for a 429, quota, or daily/minute cap."""

    def __init__(self, message: str, retryable: bool = True) -> None:
        super().__init__(message)
        self.retryable = retryable


def is_unavailable_error(status: int, body: str) -> bool:
    """True for transient overload: 503/500, UNAVAILABLE, high demand, RESOURCE_EXHAUSTED."""
    if status in (500, 503):
        return True
    text = (body or "").lower()
    return any(h in text for h in UNAVAILABLE_HINTS)


def is_quota_error(status: int, body: str) -> bool:
    """True for 429/503/500 and for bodies that look like quota or unavailability."""
    if status in (429, 500, 503):
        return True
    if status in (400, 403):
        text = (body or "").lower()
        return any(h in text for h in QUOTA_HINTS) or any(h in text for h in UNAVAILABLE_HINTS)
    return is_unavailable_error(status, body)


def is_hard_quota(status: int, body: str) -> bool:
    """True when the error is a daily/project quota, not a short rate limit or 503 overload."""
    if status in (500, 503):
        return False
    text = (body or "").lower()
    if is_unavailable_error(status, body) and "daily" not in text and "billing" not in text:
        return False
    if "rate" in text and "limit" in text and "daily" not in text:
        return False
    if status == 429 and not any(h in text for h in ("daily", "billing", "limit: 0")):
        return False
    return any(h in text for h in ("daily", "billing", "limit: 0")) or (
        status in (400, 403) and is_quota_error(status, body) and not is_unavailable_error(status, body)
    )


def _settings():
    from hub.config import get_settings

    return get_settings()


def generate(
    prompt: str,
    *,
    system: Optional[str] = None,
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
    key = api_key if api_key is not None else (
        settings.gemini_api_key if settings else os.environ.get("GEMINI_API_KEY", "")
    )
    model_name = model or (
        settings.gemini_model if settings else os.environ.get("GEMINI_MODEL", DEFAULT_MODEL)
    )
    base = (
        base_url
        or os.environ.get("GEMINI_BASE_URL", DEFAULT_BASE)
    ).rstrip("/")
    if not key:
        raise GeminiError("GEMINI_API_KEY is not set")
    payload: dict[str, Any] = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {"maxOutputTokens": max_tokens, "temperature": 0.4},
    }
    if system:
        payload["systemInstruction"] = {"parts": [{"text": system}]}
    req = request.Request(
        f"{base}/models/{model_name}:generateContent",
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={
            "x-goog-api-key": key,
            "Content-Type": "application/json",
        },
    )
    try:
        with request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        if is_quota_error(exc.code, body):
            raise QuotaExceeded(
                f"Gemini HTTP {exc.code}: {body}",
                retryable=not is_hard_quota(exc.code, body),
            ) from exc
        raise GeminiError(f"Gemini HTTP {exc.code}: {body}") from exc
    except (TimeoutError, error.URLError) as exc:
        # A read timeout or dropped connection is infrastructure. Release the
        # task and back off instead of counting a model failure.
        raise ProviderBlocked(f"Gemini transport error: {exc}") from exc


def configured_fallback_models(primary: str | None = None) -> list[str]:
    """Return fallback model ids, excluding the primary, from env or settings."""
    fallbacks: list[str] = []
    try:
        settings = _settings()
        fallbacks = list(settings.gemini_fallback_models)
        if primary is None:
            primary = settings.gemini_model
    except Exception:
        raw = os.environ.get("GEMINI_FALLBACK_MODELS", ",".join(DEFAULT_FALLBACK_MODELS))
        fallbacks = [p.strip() for p in raw.split(",") if p.strip()]
        if primary is None:
            primary = os.environ.get("GEMINI_MODEL", DEFAULT_MODEL)
    out: list[str] = []
    for name in fallbacks:
        if name and name != primary and name not in out:
            out.append(name)
    return out


def generate_with_fallback(
    prompt: str,
    *,
    system: Optional[str] = None,
    api_key: Optional[str] = None,
    model: Optional[str] = None,
    base_url: Optional[str] = None,
    max_tokens: int = 512,
    timeout: float = 60.0,
) -> dict[str, Any]:
    """Call generate(); on 503/UNAVAILABLE try GEMINI_FALLBACK_MODELS in order."""
    settings = None
    try:
        settings = _settings()
    except Exception:
        pass
    primary = model or (
        settings.gemini_model if settings else os.environ.get("GEMINI_MODEL", DEFAULT_MODEL)
    )
    models = [primary] + configured_fallback_models(primary)
    last_exc: Exception | None = None
    for i, name in enumerate(models):
        try:
            return generate(
                prompt,
                system=system,
                api_key=api_key,
                model=name,
                base_url=base_url,
                max_tokens=max_tokens,
                timeout=timeout,
            )
        except QuotaExceeded as exc:
            last_exc = exc
            # Only walk the fallback list for transient unavailability, not hard quota.
            if not is_unavailable_error_message(exc) or i == len(models) - 1:
                raise
            log.warning("Gemini model %s unavailable (%s); trying fallback", name, exc)
    assert last_exc is not None
    raise last_exc


def is_unavailable_error_message(exc: BaseException) -> bool:
    text = str(exc)
    status = 0
    if "HTTP 503" in text:
        status = 503
    elif "HTTP 500" in text:
        status = 500
    elif "HTTP 429" in text:
        status = 429
    return is_unavailable_error(status, text)


def _message_text(resp: dict[str, Any]) -> str:
    candidates = resp.get("candidates") or []
    if not candidates:
        return ""
    parts = ((candidates[0].get("content") or {}).get("parts")) or []
    texts = [p.get("text") or "" for p in parts if isinstance(p, dict)]
    return "".join(texts).strip()


def _precheck(task_id: int = 0) -> None:
    """Refuse the call if the daily or per-minute Gemini cap is hit."""
    try:
        from hub.config import get_settings
        from hub.spend import BudgetExceeded, RateLimited, guard_call

        settings = get_settings()
        meta = settings.enabled_models().get("gemini") or {"provider": "google", "cap_type": "calls"}
        guard_call(meta["provider"], meta.get("cap_type", "calls"), 1.0)
    except BudgetExceeded as exc:
        raise QuotaExceeded(str(exc), retryable=False) from exc
    except RateLimited as exc:
        raise QuotaExceeded(str(exc), retryable=True) from exc
    except ImportError:
        return


def _record(task_id: int = 0) -> None:
    try:
        from hub.config import get_settings
        from hub.spend import record_daily_actual

        settings = get_settings()
        meta = settings.enabled_models().get("gemini") or {"provider": "google"}
        record_daily_actual(
            meta["provider"],
            1.0,
            task_id=task_id,
            model="gemini",
        )
    except ImportError:
        return


def handle_quota_limit(reason: str, task_id: int = 0, db_path: Optional[str] = None) -> None:
    """Mark google/gemini unavailable and post an event. Does not increment failures."""
    try:
        from hub.spend import mark_provider_unavailable

        mark_provider_unavailable("google", reason, task_id=task_id, db_path=db_path)
    except Exception:
        log.exception("could not mark google unavailable")


def summarize(history: list[dict[str, Any]], task: dict | None = None) -> str:
    """Compress board history into a short brief for Qwen. Used by GET /context."""
    title = (task or {}).get("title") or ""
    task_id = (task or {}).get("id") or 0
    lines = []
    for event in history[:50]:
        body = (event.get("body") or "")[:400]
        lines.append(f"{event.get('model')}: {event.get('kind')}: {body}")
    transcript = "\n".join(lines) or "(no events)"
    prompt = f"Task: {title}\n\nBoard history:\n{transcript}"
    _precheck(task_id)
    try:
        resp = generate_with_fallback(
            prompt,
            system="You compress a multi-model task board into a brief of at most 3 sentences. No preamble.",
            max_tokens=200,
        )
    except QuotaExceeded as exc:
        handle_quota_limit(f"summarizer blocked: {exc}", task_id=task_id)
        raise
    _record(task_id)
    text = _message_text(resp).strip()
    return text or "Board brief: summarizer returned an empty response."


class GeminiWrapper(BaseWrapper):
    def __init__(self, hub_url: str, token: str, **kwargs: Any) -> None:
        backoff = float(
            kwargs.pop("backoff_seconds", os.environ.get("GEMINI_BACKOFF_SECONDS", DEFAULT_BACKOFF))
        )
        super().__init__(model="gemini", hub_url=hub_url, token=token, **kwargs)
        self._backoff_secs = backoff
        self._restore_after_backoff = False

    def execute(self, task: dict, context: dict | None = None) -> str:
        _precheck(task.get("id") or 0)
        try:
            resp = generate_with_fallback(
                board_prompt(task, context),
                system="You are Gemini, a member of a multi-model orchestration board.",
                max_tokens=512,
            )
        except QuotaExceeded as exc:
            handle_quota_limit(str(exc), task_id=task.get("id") or 0)
            raise
        _record(task.get("id") or 0)
        return _message_text(resp).strip() or "(empty gemini response)"

    def on_provider_blocked(self, exc: ProviderBlocked) -> None:
        self.back_off(self._backoff_secs)
        self._restore_after_backoff = bool(getattr(exc, "retryable", True))

    def run_once(self) -> bool:
        if time_now() >= getattr(self, "_backoff_until", 0) and getattr(
            self, "_restore_after_backoff", False
        ):
            self._restore_after_backoff = False
            try:
                self.hub.mark_provider_available("google")
                log.info("gemini re-enabled google provider after backoff")
            except Exception:
                log.warning("could not re-enable google provider after backoff", exc_info=True)
        return super().run_once()


def time_now() -> float:
    import time

    return time.time()


def _hub_token() -> str:
    token = os.environ.get("GEMINI_TOKEN", "").strip()
    if token:
        return token
    try:
        from hub.config import get_settings

        for tok, client_id in get_settings().clients.items():
            if client_id == "gemini":
                return tok
    except Exception:
        pass
    return ""


def main() -> None:
    import logging

    logging.basicConfig(level=logging.INFO)
    hub = os.environ.get("HUB_URL", "http://127.0.0.1:8000")
    token = _hub_token()
    if not token:
        raise SystemExit("Set GEMINI_TOKEN or a gemini: entry in HUB_CLIENTS")
    if not os.environ.get("GEMINI_API_KEY"):
        # hub.config may have loaded it from .env already
        try:
            from hub.config import get_settings

            if not get_settings().gemini_api_key:
                raise SystemExit("Set GEMINI_API_KEY")
        except SystemExit:
            raise
        except Exception:
            raise SystemExit("Set GEMINI_API_KEY")
    GeminiWrapper(hub, token).run()


if __name__ == "__main__":
    main()
