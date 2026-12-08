#!/usr/bin/env python3
"""Laptop thin client: pull tasks from the hub and run them on local Ollama.

Requires only Python 3.11+ (stdlib). Configure via environment or a .env file
in this directory / the project root (HUB_URL, HUB_TOKEN, OLLAMA_URL, OLLAMA_MODEL).

Default model tag: qwen3.5:9b   Default Ollama: http://localhost:11434
Answers use /api/chat (system + user), think disabled, ~200 tokens.
A local summary pass (~150 tokens) runs only when there are enough prior
teammate findings from *other* tasks. No paid API calls.
"""

from __future__ import annotations

import json
import logging
import os
import sys
from pathlib import Path

# Allow running from the repo root or from client/.
_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

# Optional dotenv; fall back to a tiny parser so Windows needs no pip packages.
try:
    from dotenv import load_dotenv

    load_dotenv(_ROOT / ".env", override=False)
    load_dotenv(Path(__file__).resolve().parent / ".env", override=False)
except ImportError:
    for path in (_ROOT / ".env", Path(__file__).resolve().parent / ".env"):
        if not path.is_file():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))

from client.qwen_prompts import (  # noqa: E402
    SUMMARY_SYSTEM_PROMPT,
    SYSTEM_PROMPT,
    build_user_prompt,
    clean_model_output,
    collect_teammate_findings,
    format_findings,
    should_summarize,
)
from wrappers.base import BaseWrapper, ProviderBlocked, format_dependencies  # noqa: E402

log = logging.getLogger("client.qwen")

DEFAULT_OLLAMA = "http://localhost:11434"
DEFAULT_MODEL = "qwen3.5:9b"
DEFAULT_NUM_PREDICT = 200
# A synthesis combines several child answers; at 200 tokens it gets cut off.
SYNTHESIS_NUM_PREDICT = 1000
DEFAULT_SUMMARY_TOKENS = 150
DEFAULT_TEMPERATURE = 0.4
DEFAULT_SUMMARY_TEMPERATURE = 0.3
DEFAULT_KEEP_ALIVE = "30m"
DEFAULT_TIMEOUT = 180.0


def ollama_chat(
    messages: list[dict[str, str]],
    *,
    ollama_url: str = DEFAULT_OLLAMA,
    model: str = DEFAULT_MODEL,
    num_predict: int = DEFAULT_NUM_PREDICT,
    temperature: float = DEFAULT_TEMPERATURE,
    keep_alive: str = DEFAULT_KEEP_ALIVE,
    timeout: float = DEFAULT_TIMEOUT,
) -> str:
    """Call Ollama /api/chat with think disabled. Returns cleaned assistant text."""
    import urllib.error
    import urllib.request

    url = ollama_url.rstrip("/") + "/api/chat"
    payload = json.dumps(
        {
            "model": model,
            "messages": messages,
            "stream": False,
            "think": False,
            "keep_alive": keep_alive,
            "options": {
                "num_predict": int(num_predict),
                "temperature": float(temperature),
                "think": False,
            },
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        method="POST",
        headers={"Content-Type": "application/json; charset=utf-8"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            data = json.loads(raw)
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Ollama HTTP {exc.code}: {body}") from exc
    except OSError as exc:
        # Ollama being down is infrastructure, not a bad answer. Release the
        # task instead of burning an attempt.
        raise ProviderBlocked(
            f"Cannot reach Ollama at {ollama_url}. Is it running? {exc}"
        ) from exc
    message = data.get("message") or {}
    text = message.get("content") or data.get("response") or ""
    # Some builds put reasoning in a side field; never forward it.
    return clean_model_output(text)


def _chat_with_retry(messages: list[dict[str, str]], **kwargs) -> str:
    text = ollama_chat(messages, **kwargs)
    if text:
        return text
    log.warning("empty Ollama output; retrying once")
    text = ollama_chat(messages, **kwargs)
    if not text:
        raise RuntimeError("Ollama returned an empty response after retry")
    return text


def _items(value) -> list:
    """A task field stored as a JSON list or, for tags, a plain comma string."""
    if isinstance(value, list):
        return value
    try:
        items = json.loads(value or "[]")
    except json.JSONDecodeError:
        items = str(value).split(",")
    return items if isinstance(items, list) else [items]


def is_synthesis(task: dict) -> bool:
    """Tagged synthesis, or waits on other tasks' answers (depends_on)."""
    tags = [str(t).strip() for t in _items(task.get("tags"))]
    return "synthesis" in tags or bool(_items(task.get("depends_on")))


class QwenWrapper(BaseWrapper):
    def __init__(
        self,
        hub_url: str,
        token: str,
        ollama_url: str = DEFAULT_OLLAMA,
        ollama_model: str = DEFAULT_MODEL,
        num_predict: int = DEFAULT_NUM_PREDICT,
        summary_tokens: int = DEFAULT_SUMMARY_TOKENS,
        temperature: float = DEFAULT_TEMPERATURE,
        keep_alive: str = DEFAULT_KEEP_ALIVE,
        **kwargs,
    ) -> None:
        super().__init__(model="qwen_local", hub_url=hub_url, token=token, **kwargs)
        self.ollama_url = ollama_url
        self.ollama_model = ollama_model
        self.num_predict = num_predict
        self.summary_tokens = summary_tokens
        self.temperature = temperature
        self.keep_alive = keep_alive

    def _ollama_kwargs(self, num_predict: int, temperature: float) -> dict:
        return {
            "ollama_url": self.ollama_url,
            "model": self.ollama_model,
            "num_predict": num_predict,
            "temperature": temperature,
            "keep_alive": self.keep_alive,
        }

    def summarize_findings(self, findings: list[dict]) -> str:
        """Short local pass over teammate findings only (~150 tokens)."""
        block = format_findings(findings)
        messages = [
            {"role": "system", "content": SUMMARY_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": "Summarize these teammate findings:\n---\n" + block + "\n---",
            },
        ]
        return _chat_with_retry(
            messages,
            **self._ollama_kwargs(self.summary_tokens, DEFAULT_SUMMARY_TEMPERATURE),
        )

    def execute(self, task: dict, context: dict | None = None) -> str:
        title = (task.get("title") or "").strip()
        current_id = task.get("id")
        try:
            current_id = int(current_id) if current_id is not None else None
        except (TypeError, ValueError):
            current_id = None
        findings = collect_teammate_findings(context, current_id)
        context_block = ""
        if findings and should_summarize(findings):
            try:
                context_block = self.summarize_findings(findings)
            except Exception:
                log.warning("local summarization failed; using raw findings", exc_info=True)
                context_block = format_findings(findings)
        elif findings:
            context_block = format_findings(findings)

        messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {
                "role": "user",
                "content": build_user_prompt(
                    title, context_block, task.get("description") or "", format_dependencies(context)
                ),
            },
        ]
        num_predict = max(self.num_predict, SYNTHESIS_NUM_PREDICT) if is_synthesis(task) else self.num_predict
        return _chat_with_retry(
            messages,
            **self._ollama_kwargs(num_predict, self.temperature),
        )


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    hub = os.environ.get("HUB_URL", "http://127.0.0.1:8000")
    token = os.environ.get("HUB_TOKEN") or os.environ.get("QWEN_TOKEN", "")
    if not token:
        raise SystemExit("Set HUB_TOKEN (the laptop's bearer token)")
    ollama_url = os.environ.get("OLLAMA_URL", DEFAULT_OLLAMA)
    ollama_model = os.environ.get("OLLAMA_MODEL", DEFAULT_MODEL)
    num_predict = int(os.environ.get("QWEN_NUM_PREDICT", str(DEFAULT_NUM_PREDICT)))
    summary_tokens = int(os.environ.get("QWEN_SUMMARY_TOKENS", str(DEFAULT_SUMMARY_TOKENS)))
    temperature = float(os.environ.get("QWEN_TEMPERATURE", str(DEFAULT_TEMPERATURE)))
    keep_alive = os.environ.get("OLLAMA_KEEP_ALIVE", DEFAULT_KEEP_ALIVE)
    log.info("Qwen client -> hub %s, Ollama %s model %s", hub, ollama_url, ollama_model)
    QwenWrapper(
        hub,
        token,
        ollama_url=ollama_url,
        ollama_model=ollama_model,
        num_predict=num_predict,
        summary_tokens=summary_tokens,
        temperature=temperature,
        keep_alive=keep_alive,
    ).run()


if __name__ == "__main__":
    main()
