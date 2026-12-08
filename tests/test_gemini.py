"""Gemini wrapper: mocked HTTP success, 429 backoff, and daily/minute caps.

These tests never open a network connection and never read a real API key.
"""

from __future__ import annotations

import io
import json
from urllib import error

import pytest

from hub import db
from hub.config import reset_settings
from hub.router import route, score_model
from hub.spend import BudgetExceeded, RateLimited, check_daily_budget, guard_call, record_daily_actual, reset_rate_limit
from wrappers.base import ProviderBlocked
from wrappers.gemini import (
    GeminiWrapper,
    QuotaExceeded,
    generate,
    generate_with_fallback,
    handle_quota_limit,
    is_hard_quota,
    is_quota_error,
    is_unavailable_error,
)


def _ok_body(text: str = "Paris is the capital of France.") -> bytes:
    return json.dumps(
        {"candidates": [{"content": {"parts": [{"text": text}]}}]}
    ).encode("utf-8")


class _Resp:
    def __init__(self, body: bytes):
        self._body = body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def test_detects_quota_errors():
    assert is_quota_error(429, "rate limit")
    assert is_quota_error(429, "")
    assert is_quota_error(503, "UNAVAILABLE: model is currently experiencing high demand")
    assert is_quota_error(500, "internal")
    assert is_unavailable_error(503, "UNAVAILABLE")
    assert is_unavailable_error(429, "RESOURCE_EXHAUSTED")
    assert is_quota_error(403, "RESOURCE_EXHAUSTED: quota exceeded")
    assert not is_quota_error(401, "unauthorized")
    assert not is_hard_quota(503, "model is currently experiencing high demand")
    assert not is_hard_quota(500, "UNAVAILABLE")
    assert not is_hard_quota(429, "rate-limit: too many requests")
    assert not is_hard_quota(429, "RESOURCE_EXHAUSTED")
    assert is_hard_quota(429, "You exceeded your daily quota")
    assert is_hard_quota(403, "billing")


def test_generate_success(monkeypatch):
    def fake_urlopen(req, timeout=60.0):
        return _Resp(_ok_body())

    monkeypatch.setattr("wrappers.gemini.request.urlopen", fake_urlopen)
    resp = generate("What is the capital of France?", api_key="not-used")
    text = (resp["candidates"][0]["content"]["parts"][0]["text"])
    assert "Paris" in text


def test_generate_raises_quota_on_429(monkeypatch):
    body = b'{"error":{"message":"RATE_LIMIT_EXCEEDED"}}'

    def fake_urlopen(req, timeout=60.0):
        raise error.HTTPError(req.full_url, 429, "Too Many Requests", {}, io.BytesIO(body))

    monkeypatch.setattr("wrappers.gemini.request.urlopen", fake_urlopen)
    with pytest.raises(QuotaExceeded) as excinfo:
        generate("hi", api_key="not-used")
    assert "429" in str(excinfo.value)
    assert isinstance(excinfo.value, ProviderBlocked)
    assert excinfo.value.retryable is True


def test_handle_quota_limit_does_not_count_failure(db_path, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "present-but-must-not-be-used")
    reset_settings()
    db.init(db_path)
    task = db.create_task("blocked", db_path=db_path)
    claimed = db.claim("gemini", task["id"], db_path=db_path)
    assert claimed is not None
    before = db.get_model_stats("gemini", db_path=db_path)
    handle_quota_limit("Gemini HTTP 429: rate limit", task_id=task["id"], db_path=db_path)
    released = db.release_claim(task["id"], model="gemini", reason="quota", db_path=db_path)
    assert released["status"] == "open"
    assert released["attempts"] == 0
    after = db.get_model_stats("gemini", db_path=db_path)
    assert after["failures"] == before["failures"]
    assert after["available"] == 0
    winner, _ = route({"context": 0.9}, db_path=db_path)
    assert winner != "gemini"
    con = db.connect(db_path)
    try:
        ev = con.execute(
            "SELECT kind FROM events WHERE kind='provider_unavailable' AND model='google'"
        ).fetchall()
        assert len(ev) == 1
    finally:
        con.close()


def test_wrapper_handle_backs_off_without_fail(db_path, client, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "present-but-must-not-be-used")
    reset_settings()
    db.init(db_path)

    def boom(*_a, **_k):
        raise QuotaExceeded("Gemini HTTP 429: RATE_LIMIT_EXCEEDED", retryable=True)

    monkeypatch.setattr("wrappers.gemini.generate", boom)
    monkeypatch.setattr("wrappers.gemini._precheck", lambda *_a, **_k: None)
    monkeypatch.setattr("wrappers.gemini._record", lambda *_a, **_k: None)

    created = client.post(
        "/tasks",
        json={"title": "would have called gemini", "needs": {"context": 0.9}},
        headers={"Authorization": "Bearer test-admin"},
    )
    assert created.status_code == 200
    task_id = created.json()["id"]
    claimed = db.claim("gemini", task_id, db_path=db_path)
    if claimed is None:
        row = db.get_task(task_id, db_path=db_path)
        if row and row["status"] != "open":
            db.release_claim(task_id, db_path=db_path)
        claimed = db.claim("gemini", task_id, db_path=db_path)
    assert claimed is not None

    before = db.get_model_stats("gemini", db_path=db_path)
    wrapper = GeminiWrapper("http://testserver", "test-admin", backoff_seconds=30)

    def _client_request(method, path, body=None, timeout=None):
        headers = {"Authorization": "Bearer test-admin"}
        r = client.request(method, path, json=body, headers=headers)
        return r.status_code, (None if r.status_code == 204 or not r.content else r.json())

    wrapper.hub.request = _client_request
    wrapper._handle(claimed)
    after = db.get_model_stats("gemini", db_path=db_path)
    task = db.get_task(task_id, db_path=db_path)
    assert after["failures"] == before["failures"]
    assert after["available"] == 0
    assert task["status"] == "open"
    assert wrapper._backoff_until > 0
    assert wrapper._restore_after_backoff is True
    assert wrapper.run_once() is False  # still in backoff, must not reclaim


def test_daily_call_cap(db_path, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "present-but-must-not-be-used")
    monkeypatch.setenv("GEMINI_DAILY_CALL_CAP", "2")
    reset_settings()
    db.init(db_path)

    check_daily_budget("google", 1.0, db_path=db_path)
    record_daily_actual("google", 1.0, db_path=db_path, model="gemini")
    record_daily_actual("google", 1.0, db_path=db_path, model="gemini")

    with pytest.raises(BudgetExceeded):
        check_daily_budget("google", 1.0, db_path=db_path)

    from hub.spend import daily_over_cap, provider_over_cap

    assert daily_over_cap("google", db_path=db_path)
    assert provider_over_cap("google", db_path=db_path)
    winner, _ = route({"context": 0.9}, db_path=db_path)
    assert winner != "gemini"


def test_gemini_per_minute_cap(db_path, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "present-but-must-not-be-used")
    monkeypatch.setenv("GEMINI_RATE_LIMIT_PER_MINUTE", "2")
    monkeypatch.setenv("RATE_LIMIT_PER_MINUTE", "10000")
    reset_settings()
    reset_rate_limit()
    db.init(db_path)
    guard_call("google", "calls", 1.0, db_path=db_path)
    guard_call("google", "calls", 1.0, db_path=db_path)
    with pytest.raises(RateLimited):
        guard_call("google", "calls", 1.0, db_path=db_path)
    reset_rate_limit()


def test_gemini_unavailable_without_key(db_path):
    from hub.config import get_settings

    assert "gemini" not in get_settings().enabled_models()
    winner, _ = route({"context": 0.9}, db_path=db_path)
    assert winner != "gemini"


def test_gemini_available_under_zero_spend_when_keyed(db_path, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "present-but-must-not-be-used")
    monkeypatch.setenv("ZERO_SPEND", "true")
    for key in (
        "SPEND_CAP_XAI_USD",
        "SPEND_CAP_ANTHROPIC_USD",
        "SPEND_CAP_GOOGLE_USD",
        "SPEND_CAP_GROKBOT_CALLS",
    ):
        monkeypatch.delenv(key, raising=False)
    reset_settings()
    db.init(db_path)
    from hub.config import get_settings

    settings = get_settings()
    assert "gemini" in settings.enabled_models()
    assert settings.enabled_models()["gemini"]["cost"] == 0.0
    assert db.get_model_stats("gemini", db_path=db_path)["available"] == 1
    # Paid models stay locked; free Gemini can still be routed.
    winner, _ = route({"context": 0.9}, db_path=db_path)
    assert winner == "gemini"
    assert db.get_model_stats("grok", db_path=db_path)["available"] == 0


def test_needs_only_routes_to_qwen(db_path, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "present-but-must-not-be-used")
    monkeypatch.setenv("ZERO_SPEND", "true")
    reset_settings()
    db.init(db_path)
    winner, _ = route({"context": 0.2, "only": ["qwen_local"]}, db_path=db_path)
    assert winner == "qwen_local"


def test_free_tier_cost_is_zero_in_score(db_path, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "present-but-must-not-be-used")
    reset_settings()
    from hub.config import MODELS, get_settings

    live = {"failures": 0, "accuracy": 0.85, "available": 1}
    needs = {"context": 1.0}
    free = get_settings().enabled_models()["gemini"]
    paid_shape = dict(MODELS["gemini"])
    assert free["cost"] == 0.0
    assert paid_shape["cost"] == 0.3
    assert score_model(free, needs, live) > score_model(paid_shape, needs, live)



def test_generate_raises_quota_on_503(monkeypatch):
    body = b'{"error":{"status":"UNAVAILABLE","message":"model is currently experiencing high demand"}}'

    def fake_urlopen(req, timeout=60.0):
        raise error.HTTPError(req.full_url, 503, "Service Unavailable", {}, io.BytesIO(body))

    monkeypatch.setattr("wrappers.gemini.request.urlopen", fake_urlopen)
    with pytest.raises(QuotaExceeded) as excinfo:
        generate("hi", api_key="not-used", model="gemini-3.8-flash")
    assert "503" in str(excinfo.value)
    assert excinfo.value.retryable is True


def test_fallback_models_used_on_503(monkeypatch):
    monkeypatch.setenv("GEMINI_MODEL", "gemini-3.8-flash")
    monkeypatch.setenv("GEMINI_FALLBACK_MODELS", "gemini-3.5-flash-lite,gemini-3.1-flash-lite")
    from hub.config import reset_settings

    reset_settings()
    calls = []

    def fake_urlopen(req, timeout=60.0):
        calls.append(req.full_url)
        if "gemini-3.8-flash" in req.full_url:
            raise error.HTTPError(
                req.full_url,
                503,
                "Service Unavailable",
                {},
                io.BytesIO(b'{"error":{"status":"UNAVAILABLE","message":"high demand"}}'),
            )
        return _Resp(_ok_body("ok from lite"))

    monkeypatch.setattr("wrappers.gemini.request.urlopen", fake_urlopen)
    resp = generate_with_fallback("hi", api_key="not-used")
    text = resp["candidates"][0]["content"]["parts"][0]["text"]
    assert "lite" in text
    assert any("gemini-3.8-flash" in u for u in calls)
    assert any("gemini-3.5-flash-lite" in u for u in calls)
    assert not any("gemini-3.1-flash-lite" in u for u in calls)


def test_all_fallbacks_503_then_backoff_without_burning_attempts(db_path, client, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "present-but-must-not-be-used")
    monkeypatch.setenv("GEMINI_FALLBACK_MODELS", "gemini-3.5-flash-lite")
    reset_settings()
    db.init(db_path)

    def boom(*_a, **_k):
        raise QuotaExceeded(
            "Gemini HTTP 503: UNAVAILABLE: model is currently experiencing high demand",
            retryable=True,
        )

    monkeypatch.setattr("wrappers.gemini.generate_with_fallback", boom)
    monkeypatch.setattr("wrappers.gemini._precheck", lambda *_a, **_k: None)
    monkeypatch.setattr("wrappers.gemini._record", lambda *_a, **_k: None)

    created = client.post(
        "/tasks",
        json={"title": "503 task", "needs": {"context": 0.9}},
        headers={"Authorization": "Bearer test-admin"},
    )
    assert created.status_code == 200
    task_id = created.json()["id"]
    claimed = db.claim("gemini", task_id, db_path=db_path)
    assert claimed is not None
    assert claimed["attempts"] == 0
    before = db.get_model_stats("gemini", db_path=db_path)
    wrapper = GeminiWrapper("http://testserver", "test-admin", backoff_seconds=30)

    def _client_request(method, path, body=None, timeout=None):
        headers = {"Authorization": "Bearer test-admin"}
        r = client.request(method, path, json=body, headers=headers)
        return r.status_code, (None if r.status_code == 204 or not r.content else r.json())

    wrapper.hub.request = _client_request
    wrapper._handle(claimed)
    after = db.get_model_stats("gemini", db_path=db_path)
    task = db.get_task(task_id, db_path=db_path)
    assert after["failures"] == before["failures"]
    assert after["available"] == 0
    assert task["status"] == "open"
    assert task["attempts"] == 0
    assert wrapper._backoff_until > 0
    assert wrapper.run_once() is False


def test_generate_timeout_is_provider_blocked(monkeypatch):
    def fake_urlopen(req, timeout=60.0):
        raise TimeoutError("The read operation timed out")

    monkeypatch.setattr("wrappers.gemini.request.urlopen", fake_urlopen)
    with pytest.raises(ProviderBlocked) as excinfo:
        generate("hi", api_key="not-used")
    assert "transport error" in str(excinfo.value)
