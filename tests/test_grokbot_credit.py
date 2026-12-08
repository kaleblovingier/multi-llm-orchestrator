"""403 credit/spend-limit handling: mark unavailable, no failure loop, back off.

These tests mock the xAI HTTP layer and never open a network connection.
"""

from __future__ import annotations

import io
from urllib import error

import pytest

from hub import db
from hub.config import reset_settings
from hub.router import route
from wrappers.grokbot import (
    CreditExhausted,
    GrokbotWrapper,
    chat,
    handle_credit_limit,
    is_credit_or_spend_error,
)
from wrappers.base import ProviderBlocked


def test_detects_403_permission_denied():
    assert is_credit_or_spend_error(403, '{"error":"Your team has used up its credits. permission-denied"}')
    assert is_credit_or_spend_error(403, "permission denied")
    assert is_credit_or_spend_error(403, "")
    assert is_credit_or_spend_error(402, "payment required")
    assert not is_credit_or_spend_error(500, "internal")
    assert not is_credit_or_spend_error(401, "unauthorized")


def test_chat_raises_credit_exhausted_on_403(monkeypatch):
    body = b'{"error":"permission-denied: team has used up its credits"}'

    def fake_urlopen(req, timeout=60.0):
        raise error.HTTPError(req.full_url, 403, "Forbidden", {}, io.BytesIO(body))

    monkeypatch.setattr("wrappers.grokbot.request.urlopen", fake_urlopen)
    with pytest.raises(CreditExhausted) as excinfo:
        chat([{"role": "user", "content": "hi"}], api_key="not-used")
    assert "403" in str(excinfo.value)
    assert isinstance(excinfo.value, ProviderBlocked)


def test_handle_credit_limit_does_not_count_failure(db_path):
    task = db.create_task("blocked", db_path=db_path)
    claimed = db.claim("grokbot", task["id"], db_path=db_path)
    assert claimed is not None
    before = db.get_model_stats("grokbot", db_path=db_path)
    handle_credit_limit("xAI HTTP 403: permission-denied", task_id=task["id"], db_path=db_path)
    released = db.release_claim(task["id"], model="grokbot", reason="credits", db_path=db_path)
    assert released["status"] == "open"
    assert released["attempts"] == 0
    after = db.get_model_stats("grokbot", db_path=db_path)
    assert after["failures"] == before["failures"]
    assert after["available"] == 0
    winner, _ = route({"context": 0.5}, db_path=db_path)
    assert winner != "grokbot"
    con = db.connect(db_path)
    try:
        ev = con.execute(
            "SELECT kind FROM events WHERE kind='provider_unavailable' AND model='grokbot'"
        ).fetchall()
        assert len(ev) == 1
    finally:
        con.close()


def test_wrapper_handle_backs_off_without_fail(db_path, client, monkeypatch):
    """GrokbotWrapper._handle releases the task and backs off; failures stay put."""
    monkeypatch.setenv("XAI_API_KEY", "present-but-must-not-be-used")
    reset_settings()

    def boom(*_a, **_k):
        raise CreditExhausted("xAI HTTP 403: permission-denied, team out of credits")

    monkeypatch.setattr("wrappers.grokbot.chat", boom)
    monkeypatch.setattr("wrappers.grokbot._precheck", lambda *_a, **_k: None)
    monkeypatch.setattr("wrappers.grokbot._record", lambda *_a, **_k: None)

    created = client.post(
        "/tasks",
        json={"title": "would have called xAI", "needs": {"context": 0.5}},
        headers={"Authorization": "Bearer test-admin"},
    )
    assert created.status_code == 200
    task_id = created.json()["id"]
    # Claim as grokbot only if it wins; force a claim via db so the wrapper can handle it.
    claimed = db.claim("grokbot", task_id, db_path=db_path)
    if claimed is None:
        # make it claimable then claim
        db.release_claim(task_id, db_path=db_path)
        # If something else claimed, open it.
        row = db.get_task(task_id, db_path=db_path)
        if row and row["status"] != "open":
            pytest.skip("could not arrange a grokbot claim")
        claimed = db.claim("grokbot", task_id, db_path=db_path)
    assert claimed is not None

    before = db.get_model_stats("grokbot", db_path=db_path)
    wrapper = GrokbotWrapper("http://testserver", "test-grokbot", backoff_seconds=30)
    # Point the wrapper at the TestClient transport.
    wrapper.hub.request = lambda method, path, body=None, timeout=None: _client_request(
        client, method, path, body, "test-grokbot"
    )
    wrapper._handle(claimed)
    after = db.get_model_stats("grokbot", db_path=db_path)
    task = db.get_task(task_id, db_path=db_path)
    assert after["failures"] == before["failures"]
    assert after["available"] == 0
    assert task["status"] == "open"
    assert wrapper._backoff_until > 0
    assert wrapper.run_once() is False  # still in backoff, must not reclaim


def _client_request(client, method, path, body, token):
    headers = {"Authorization": f"Bearer {token}"}
    r = client.request(method, path, json=body, headers=headers)
    return r.status_code, (None if r.status_code == 204 or not r.content else r.json())
