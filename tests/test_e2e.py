"""Tests for scripts/e2e.py worker validation after stub routing fix."""

from __future__ import annotations

import pytest

from scripts.e2e import REAL_MODELS, validate_e2e_result


def _events():
    return [
        {"kind": "created", "model": "admin"},
        {"kind": "claimed", "model": "qwen_local"},
        {"kind": "result", "model": "qwen_local"},
    ]


def _valid_ollama_calls():
    return [
        {
            "num_predict": 200,
            "path": "/api/chat",
            "roles": ["system", "user"],
            "prompt": "Task: e2e ping",
        }
    ]


def test_validate_e2e_result_accepts_qwen_local():
    done = {"status": "done", "claimed_by": "qwen_local", "result": "qwen-mock completed the e2e task"}
    validate_e2e_result(done, {"recent": _events()}, _valid_ollama_calls())


@pytest.mark.parametrize("model", sorted(REAL_MODELS - {"qwen_local"}))
def test_validate_e2e_result_accepts_other_real_models(model):
    done = {"status": "done", "claimed_by": model, "result": f"{model} completed the e2e task"}
    events = [
        {"kind": "created", "model": "admin"},
        {"kind": "claimed", "model": model},
        {"kind": "result", "model": model},
    ]
    validate_e2e_result(done, {"recent": events}, ollama_calls=[])


def test_validate_e2e_result_rejects_stub():
    done = {"status": "done", "claimed_by": "stub", "result": "stub completed e2e ping"}
    with pytest.raises(SystemExit, match="real model"):
        validate_e2e_result(done, {"recent": _events()}, ollama_calls=[])


def test_validate_e2e_result_rejects_empty_result_or_missing_events():
    done_empty = {"status": "done", "claimed_by": "gemini", "result": "   "}
    with pytest.raises(SystemExit, match="empty result"):
        validate_e2e_result(done_empty, {"recent": _events()})

    done_ok = {"status": "done", "claimed_by": "gemini", "result": "pong"}
    with pytest.raises(SystemExit, match="missing board events"):
        validate_e2e_result(done_ok, {"recent": [{"kind": "created"}, {"kind": "result"}]})
