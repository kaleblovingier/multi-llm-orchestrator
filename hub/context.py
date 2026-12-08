"""Build a short context payload for small-window models (Qwen)."""

from __future__ import annotations

import logging
from typing import Any, Optional

from hub import db
from hub.config import get_settings

log = logging.getLogger("hub.context")


def format_entries(events: list[dict[str, Any]], body_limit: int = 200) -> list[dict[str, Any]]:
    """Chronological copies safe to ship to a thin client."""
    out = []
    for event in events:
        item = {
            "model": event.get("model"),
            "kind": event.get("kind"),
            "body": (event.get("body") or "")[:body_limit],
            "ts": event.get("ts"),
        }
        if event.get("task_id") is not None:
            item["task_id"] = event.get("task_id")
        out.append(item)
    return out


def fallback_brief(history: list[dict[str, Any]]) -> str:
    if not history:
        return "Board brief: no prior events for this task."
    lines = []
    for event in history[:20]:
        body = (event.get("body") or "")[:200]
        lines.append(f"- {event.get('model')}: {event.get('kind')}: {body}")
    return "Board brief (local fallback, no summarizer):\n" + "\n".join(lines)


def build_context(
    task_id: int,
    window: int = 5,
    db_path: Optional[str] = None,
    summarizer: Optional[str] = None,
) -> dict[str, Any]:
    """Payload for GET /tasks/{id}/context.

    summarizer modes (config SUMMARIZER, default qwen_local):
      qwen_local — raw entries plus teammate findings from other tasks; summarize_locally=True (client may skip if history is small); no paid call.
      grokbot    — hub-side brief via xAI when a key is set.
      gemini     — hub-side brief via the Gemini free-tier API when a key is set.
      none       — raw entries only, no brief and no local-summarize flag.
    """
    settings = get_settings()
    mode = (summarizer or settings.summarizer or "qwen_local").strip().lower()
    if mode not in {"qwen_local", "grokbot", "gemini", "none"}:
        mode = "qwen_local"

    task, relevant_raw, findings_raw = db.get_task_context_snapshot(
        task_id,
        events_limit=max(50, window),
        findings_limit=20,
        db_path=db_path,
    )
    recent_raw = relevant_raw[:window]
    recent = format_entries(list(reversed(recent_raw)))
    relevant = format_entries(list(reversed(relevant_raw)))
    findings = format_entries(list(reversed(findings_raw)))

    payload: dict[str, Any] = {
        "task": task,
        "recent": recent,
        "relevant": relevant,
        "findings": findings,
        # The depends_on tasks in full (findings are clipped and board-wide), so a synthesis sees its children.
        "dependencies": db.get_dependencies(task_id, db_path=db_path),
        "summarizer": mode,
        "summarize_locally": False,
        "brief": "",
    }

    if mode == "qwen_local":
        payload["summarize_locally"] = True
        return payload

    if mode == "none":
        return payload

    if mode == "gemini":
        payload["brief"] = fallback_brief(relevant)
        if task is not None and settings.gemini_api_key:
            try:
                from wrappers.gemini import QuotaExceeded, summarize as gemini_summarize

                payload["brief"] = gemini_summarize(relevant_raw, task=task)
            except QuotaExceeded as exc:
                log.warning("gemini summarizer quota/rate limit: %s", exc)
                try:
                    from hub.spend import mark_provider_unavailable

                    mark_provider_unavailable(
                        "google",
                        f"summarizer blocked: {exc}",
                        task_id=task_id,
                        db_path=db_path,
                    )
                except Exception:
                    log.exception("failed to mark google unavailable after Gemini quota error")
            except Exception:
                log.exception("gemini summarizer failed; using fallback brief")
        return payload

    # grokbot mode: hub-side brief. Never required if the key is missing or credits are gone.
    payload["brief"] = fallback_brief(relevant)
    if task is not None and settings.xai_api_key:
        try:
            from wrappers.grokbot import CreditExhausted, summarize as grokbot_summarize

            payload["brief"] = grokbot_summarize(relevant_raw, task=task)
        except CreditExhausted as exc:
            log.warning("grokbot summarizer credit/spend limit: %s", exc)
            try:
                from hub.spend import mark_provider_unavailable

                mark_provider_unavailable(
                    "grokbot",
                    f"summarizer blocked: {exc}",
                    task_id=task_id,
                    db_path=db_path,
                )
            except Exception:
                log.exception("failed to mark grokbot unavailable after 403")
        except Exception:
            log.exception("grokbot summarizer failed; using fallback brief")
    return payload
