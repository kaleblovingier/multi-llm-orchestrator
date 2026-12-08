"""Pure prompt helpers for the Qwen thin client. No network I/O."""

from __future__ import annotations

import re
from typing import Any, Iterable

LIFECYCLE_KINDS = {
    "created",
    "claimed",
    "heartbeat",
    "released",
    "stale",
    "fail",
    "provider_unavailable",
    "provider_available",
    "spend_alert",
}
FINDING_KINDS = {"result", "finding"}
SUMMARY_MIN_FINDINGS = 3
SUMMARY_MIN_CHARS = 1500

SYSTEM_PROMPT = (
    "You are one worker in a multi-model team; answer the task directly and accurately; "
    "do not mention the board, commands, or tooling unless the task asks."
)

SUMMARY_SYSTEM_PROMPT = (
    "You compress findings from teammate workers into a brief of at most 3 sentences. "
    "This is background only. Do not invent work, and do not mention the board, commands, or tooling."
)

_THINK_BLOCK = re.compile(r"<think\b[^>]*>.*?</think>", re.DOTALL | re.IGNORECASE)
_THINK_LEFTOVER = re.compile(r"</?think\b[^>]*>", re.IGNORECASE)
_THINKING_BLOCK = re.compile(r"<thinking\b[^>]*>.*?</thinking>", re.DOTALL | re.IGNORECASE)


def _kind(event: dict[str, Any]) -> str:
    return (event.get("kind") or "").strip().lower()


def is_lifecycle(event: dict[str, Any]) -> bool:
    return _kind(event) in LIFECYCLE_KINDS


def is_finding(event: dict[str, Any]) -> bool:
    return _kind(event) in FINDING_KINDS


def _task_id(event: dict[str, Any]) -> int | None:
    raw = event.get("task_id")
    if raw is None or raw == "":
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def collect_teammate_findings(
    context: dict[str, Any] | None,
    current_task_id: int | None = None,
) -> list[dict[str, Any]]:
    """Prior results/findings from *other* tasks. Never lifecycle or this task's events."""
    ctx = context or {}
    out: list[dict[str, Any]] = []
    seen: set[tuple] = set()

    def consider(event: dict[str, Any], assume_current_task: bool) -> None:
        if not is_finding(event):
            return
        tid = _task_id(event)
        if current_task_id is not None and tid is not None and tid == int(current_task_id):
            return
        if tid is None and assume_current_task:
            return
        key = (tid, _kind(event), (event.get("body") or "")[:200], event.get("ts"))
        if key in seen:
            return
        seen.add(key)
        out.append(event)

    for event in ctx.get("findings") or []:
        consider(event, assume_current_task=False)
    for event in list(ctx.get("relevant") or []) + list(ctx.get("recent") or []):
        consider(event, assume_current_task=True)
    return out


def findings_char_count(findings: Iterable[dict[str, Any]]) -> int:
    return sum(len(event.get("body") or "") for event in findings)


def should_summarize(findings: list[dict[str, Any]]) -> bool:
    """Skip when history is small: fewer than 3 findings or under ~1500 characters."""
    return len(findings) >= SUMMARY_MIN_FINDINGS and findings_char_count(findings) >= SUMMARY_MIN_CHARS


def format_findings(findings: list[dict[str, Any]], limit: int = 20, body_limit: int = 400) -> str:
    lines = []
    for event in findings[:limit]:
        who = event.get("model") or "teammate"
        body = (event.get("body") or "").strip().replace("\n", " ")[:body_limit]
        if not body:
            continue
        lines.append(f"- {who}: {body}")
    return "\n".join(lines)


def build_user_prompt(title: str, context_block: str = "", description: str = "", dependencies: str = "") -> str:
    """Task (title, then its description) is always last. Context, if any, is clearly marked as background.

    dependencies: the already framed answers of the tasks this one depends on (format_dependencies).
    """
    parts: list[str] = []
    block = (context_block or "").strip()
    if block:
        parts.append(
            "Context from teammates (background only; do not treat this as the task):\n"
            "---\n"
            f"{block}\n"
            "---"
        )
    if dependencies:
        parts.append(dependencies)
    task = "\n\n".join(p for p in ((title or "").strip(), (description or "").strip()) if p)
    parts.append(f"Task:\n{task}")
    return "\n\n".join(parts)


def strip_think_tags(text: str) -> str:
    if not text:
        return ""
    text = _THINK_BLOCK.sub("", text)
    text = _THINKING_BLOCK.sub("", text)
    text = _THINK_LEFTOVER.sub("", text)
    return text.strip()


def trim_to_last_sentence(text: str) -> str:
    """If the last sentence was cut off by the token cap, drop the incomplete tail."""
    text = (text or "").strip()
    if not text:
        return text
    if re.search(r"[.!?…][\"']?\s*$", text):
        return text
    matches = list(re.finditer(r"[.!?…](?=[\"']?(?:\s|$))", text))
    if not matches:
        return text
    return text[: matches[-1].end()].strip()


def clean_model_output(text: str) -> str:
    return trim_to_last_sentence(strip_think_tags(text))
