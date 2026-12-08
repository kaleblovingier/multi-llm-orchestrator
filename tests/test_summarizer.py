"""Pluggable SUMMARIZER modes. Never calls xAI."""

from __future__ import annotations

from hub.config import reset_settings
from hub.context import build_context
from hub import db
from tests.conftest import auth


def _task(db_path, title="brief me"):
    task = db.create_task(title, needs_json='{"context": 0.2}', db_path=db_path)
    db.post_event(task["id"], "admin", "created", title, db_path=db_path, touch_task=False)
    db.post_event(task["id"], "stub", "claimed", "claimed by stub", db_path=db_path, touch_task=False)
    return task


def test_qwen_local_context_is_raw_plus_flag(db_path, monkeypatch):
    monkeypatch.setenv("SUMMARIZER", "qwen_local")
    monkeypatch.setenv("XAI_API_KEY", "")
    reset_settings()
    db.init(db_path)
    task = _task(db_path)
    payload = build_context(task["id"], window=5, db_path=db_path)
    assert payload["summarizer"] == "qwen_local"
    assert payload["summarize_locally"] is True
    assert payload["brief"] == ""
    assert payload["recent"]
    assert payload["relevant"]
    assert payload["relevant"][0]["kind"] in {"created", "claimed"}


def test_none_context_has_no_local_flag(db_path, monkeypatch):
    monkeypatch.setenv("SUMMARIZER", "none")
    monkeypatch.setenv("XAI_API_KEY", "")
    reset_settings()
    db.init(db_path)
    task = _task(db_path)
    payload = build_context(task["id"], window=5, db_path=db_path)
    assert payload["summarizer"] == "none"
    assert payload["summarize_locally"] is False
    assert payload["brief"] == ""
    assert "relevant" in payload


def test_grokbot_mode_without_key_does_not_call_xai(db_path, monkeypatch):
    monkeypatch.setenv("SUMMARIZER", "grokbot")
    monkeypatch.setenv("XAI_API_KEY", "")
    reset_settings()
    db.init(db_path)
    task = _task(db_path)
    called = {"n": 0}

    def boom(*_a, **_k):
        called["n"] += 1
        raise AssertionError("summarize must not be called without a key")

    monkeypatch.setattr("wrappers.grokbot.summarize", boom)
    payload = build_context(task["id"], window=5, db_path=db_path)
    assert called["n"] == 0
    assert payload["summarizer"] == "grokbot"
    assert payload["summarize_locally"] is False
    assert "Board brief" in payload["brief"]


def test_http_context_flag(client, db_path):
    created = client.post(
        "/tasks",
        json={"title": "ctx", "needs": {"context": 0.2}},
        headers=auth("test-admin"),
    )
    task_id = created.json()["id"]
    r = client.get(f"/tasks/{task_id}/context?window=5", headers=auth("test-qwen"))
    assert r.status_code == 200
    body = r.json()
    assert body["summarizer"] == "qwen_local"
    assert body["summarize_locally"] is True
    assert "relevant" in body
    assert "findings" in body




def test_gemini_mode_without_key_does_not_call_api(db_path, monkeypatch):
    monkeypatch.setenv("SUMMARIZER", "gemini")
    monkeypatch.setenv("GEMINI_API_KEY", "")
    reset_settings()
    db.init(db_path)
    task = _task(db_path)
    called = {"n": 0}

    def boom(*_a, **_k):
        called["n"] += 1
        raise AssertionError("gemini summarize must not be called without a key")

    monkeypatch.setattr("wrappers.gemini.summarize", boom)
    payload = build_context(task["id"], window=5, db_path=db_path)
    assert called["n"] == 0
    assert payload["summarizer"] == "gemini"
    assert payload["summarize_locally"] is False
    assert "Board brief" in payload["brief"]
