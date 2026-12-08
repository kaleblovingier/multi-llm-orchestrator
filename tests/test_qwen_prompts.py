"""Prompt building, summary skip threshold, and think-tag stripping."""

from __future__ import annotations

import pytest

from client.qwen_prompts import (
    SYSTEM_PROMPT,
    build_user_prompt,
    clean_model_output,
    collect_teammate_findings,
    format_findings,
    should_summarize,
    strip_think_tags,
    trim_to_last_sentence,
)


def test_collect_findings_drops_lifecycle_and_current_task():
    ctx = {
        "recent": [
            {"task_id": 5, "model": "admin", "kind": "created", "body": "Define a blackboard"},
            {"task_id": 5, "model": "qwen_local", "kind": "claimed", "body": "claimed by qwen_local"},
            {"task_id": 5, "model": "qwen_local", "kind": "result", "body": "should be ignored (same task)"},
        ],
        "relevant": [
            {"task_id": 5, "model": "admin", "kind": "heartbeat", "body": "still working"},
        ],
        "findings": [
            {"task_id": 1, "model": "qwen_local", "kind": "result", "body": "A blackboard is shared state."},
            {"task_id": 2, "model": "stub", "kind": "finding", "body": "Use one shared log."},
            {"task_id": 3, "model": "admin", "kind": "created", "body": "lifecycle must not leak"},
        ],
    }
    found = collect_teammate_findings(ctx, current_task_id=5)
    bodies = [e["body"] for e in found]
    assert "A blackboard is shared state." in bodies
    assert "Use one shared log." in bodies
    assert "should be ignored (same task)" not in bodies
    assert "Define a blackboard" not in bodies
    assert "claimed by qwen_local" not in bodies
    assert "lifecycle must not leak" not in bodies


def test_events_without_task_id_in_recent_are_treated_as_current():
    ctx = {
        "recent": [{"model": "admin", "kind": "created", "body": "Define a blackboard"}],
        "relevant": [{"model": "admin", "kind": "result", "body": "same-task result, no id"}],
    }
    assert collect_teammate_findings(ctx, current_task_id=1) == []


def test_summary_skipped_when_history_is_small():
    two = [{"kind": "result", "body": "x" * 800} for _ in range(2)]
    assert should_summarize(two) is False
    three_short = [{"kind": "result", "body": "short"} for _ in range(3)]
    assert should_summarize(three_short) is False
    three_long = [{"kind": "result", "body": "y" * 500} for _ in range(3)]
    assert should_summarize(three_long) is True


def test_user_prompt_has_delimited_context_and_task_last():
    prompt = build_user_prompt("Define a blackboard", "- Alice: shared memory for agents")
    assert prompt.endswith("Task:\nDefine a blackboard")
    assert "Context from teammates (background only; do not treat this as the task):" in prompt
    assert "---" in prompt
    assert "Alice: shared memory for agents" in prompt
    # no lifecycle wording
    assert "claimed" not in prompt
    assert "created" not in prompt.lower() or "created" not in "Define a blackboard"


def test_user_prompt_without_context_is_just_the_task():
    prompt = build_user_prompt("What is 2+2?")
    assert prompt == "Task:\nWhat is 2+2?"
    assert "Context from teammates" not in prompt


def test_strip_think_tags():
    raw = "<think>I should invent a /create command</think>\nA blackboard is a shared workspace."
    assert strip_think_tags(raw) == "A blackboard is a shared workspace."
    assert "<think>" not in strip_think_tags("<think>abc</think>visible")
    assert strip_think_tags("<thinking>plan</thinking>Done.") == "Done."
    leftover = strip_think_tags("hello <think> and goodbye")
    assert "<think>" not in leftover
    assert "hello" in leftover


def test_trim_to_last_complete_sentence():
    assert trim_to_last_sentence("One sentence.") == "One sentence."
    assert trim_to_last_sentence("First. Second is cut off mid") == "First."
    assert trim_to_last_sentence("No punctuation yet") == "No punctuation yet"
    assert trim_to_last_sentence("Done!") == "Done!"


def test_clean_model_output_combines_strip_and_trim():
    raw = "<think>nah</think>A blackboard is shared state for agents. And then it starts to"
    assert clean_model_output(raw) == "A blackboard is shared state for agents."


def test_system_prompt_role():
    assert "answer the task directly and accurately" in SYSTEM_PROMPT
    assert "do not mention the board, commands, or tooling unless the task asks" in SYSTEM_PROMPT


def test_execute_skips_summary_and_omits_lifecycle(monkeypatch):
    from client.qwen_client import QwenWrapper

    calls = []

    def fake_chat(messages, **kwargs):
        calls.append({"messages": messages, "num_predict": kwargs.get("num_predict")})
        return "A shared blackboard is a common writable workspace for agents."

    monkeypatch.setattr("client.qwen_client.ollama_chat", fake_chat)
    wrapper = QwenWrapper("http://example.invalid", "tok")
    out = wrapper.execute(
        {"id": 9, "title": "Define a shared blackboard in one sentence."},
        {
            "summarize_locally": True,
            "recent": [{"task_id": 9, "model": "admin", "kind": "created", "body": "Define a shared blackboard in one sentence."}],
            "relevant": [{"task_id": 9, "model": "qwen_local", "kind": "claimed", "body": "claimed by qwen_local"}],
            "findings": [],
            "brief": "",
        },
    )
    assert out.startswith("A shared blackboard")
    assert len(calls) == 1
    assert calls[0]["num_predict"] == 200
    user = calls[0]["messages"][1]["content"]
    system = calls[0]["messages"][0]["content"]
    assert calls[0]["messages"][0]["role"] == "system"
    assert "do not mention the board" in system
    assert "Task:\nDefine a shared blackboard in one sentence." in user
    assert "created" not in user.lower()
    assert "claimed" not in user.lower()
    assert "Context from teammates" not in user


def test_execute_summarizes_only_when_threshold_met(monkeypatch):
    from client.qwen_client import QwenWrapper

    calls = []

    def fake_chat(messages, **kwargs):
        calls.append({"messages": messages, "num_predict": kwargs.get("num_predict")})
        if kwargs.get("num_predict") == 150:
            return "Teammates described shared memory and a common log."
        return "A blackboard is a shared workspace agents read and write."

    monkeypatch.setattr("client.qwen_client.ollama_chat", fake_chat)
    findings = [
        {"task_id": 1, "model": "a", "kind": "result", "body": "A" * 500},
        {"task_id": 2, "model": "b", "kind": "result", "body": "B" * 500},
        {"task_id": 3, "model": "c", "kind": "finding", "body": "C" * 500},
    ]
    wrapper = QwenWrapper("http://example.invalid", "tok", summary_tokens=150, num_predict=200)
    out = wrapper.execute({"id": 9, "title": "What is a blackboard?"}, {"findings": findings})
    assert "shared workspace" in out
    assert [c["num_predict"] for c in calls] == [150, 200]
    assert "Teammates described shared memory" in calls[1]["messages"][1]["content"]
    assert calls[1]["messages"][1]["content"].endswith("Task:\nWhat is a blackboard?")


def test_format_findings_does_not_include_kinds():
    text = format_findings([{"model": "qwen_local", "kind": "result", "body": "Shared state."}])
    assert "qwen_local" in text
    assert "Shared state." in text
    assert "result" not in text


def test_unreachable_ollama_is_provider_blocked(monkeypatch):
    import urllib.error
    from client.qwen_client import ollama_chat
    from wrappers.base import ProviderBlocked

    def fake_urlopen(req, timeout=None):
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    with pytest.raises(ProviderBlocked) as excinfo:
        ollama_chat([{"role": "user", "content": "hi"}])
    assert "Cannot reach Ollama" in str(excinfo.value)
