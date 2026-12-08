"""Automatic wrappers are available only while they keep polling, unless we have never seen a poll.

Manual bridges (muse, claude_duet, perplexity) stay claim-tied. A null last_poll_at
does not mark a model unavailable, so the first deploy does not drop everyone.
"""

from __future__ import annotations

import time

from hub import db
from hub.spend import mark_provider_unavailable
from tests.conftest import auth


def _stats(name, db_path):
    return db.all_model_stats(db_path)[name]


def test_a_claim_poll_is_recorded_even_when_there_is_no_task(client, db_path):
    before = db.get_model_stats("qwen_local", db_path=db_path)
    assert before["last_poll_at"] is None
    r = client.post("/tasks/claim", json={"model": "qwen_local"}, headers=auth("test-qwen"))
    assert r.status_code == 204
    after = db.get_model_stats("qwen_local", db_path=db_path)
    assert after["last_poll_at"] is not None


def test_a_silent_automatic_wrapper_is_unavailable(db_path):
    db.record_wrapper_poll("qwen_local", db_path=db_path)
    con = db.connect(db_path)
    try:
        con.execute(
            "UPDATE model_stats SET last_poll_at=? WHERE model=?",
            (time.time() - 1000, "qwen_local"),
        )
    finally:
        con.close()
    row = _stats("qwen_local", db_path)
    assert row["available"] == 0
    assert row.get("wrapper_silent") is True


def test_a_recent_poll_keeps_an_automatic_wrapper_available(client, db_path):
    client.post("/tasks/claim", json={"model": "qwen_local"}, headers=auth("test-qwen"))
    row = _stats("qwen_local", db_path)
    assert row["last_poll_at"] is not None
    assert row["available"] == 1
    assert not row.get("wrapper_silent")


def test_never_polled_leaves_stored_availability_alone(db_path):
    row = _stats("qwen_local", db_path)
    assert row["last_poll_at"] is None
    assert row["available"] == 1


def test_a_stale_poll_does_not_change_a_manual_bridge(db_path):
    db.record_wrapper_poll("muse", db_path=db_path)
    con = db.connect(db_path)
    try:
        con.execute(
            "UPDATE model_stats SET last_poll_at=? WHERE model=?",
            (time.time() - 1000, "muse"),
        )
    finally:
        con.close()
    stored = db.get_model_stats("muse", db_path=db_path)["available"]
    row = _stats("muse", db_path)
    assert row["available"] == stored
    assert not row.get("wrapper_silent")


def test_a_silent_wrapper_becomes_eligible_again_on_its_next_poll(client, db_path):
    db.record_wrapper_poll("qwen_local", db_path=db_path)
    con = db.connect(db_path)
    try:
        con.execute(
            "UPDATE model_stats SET last_poll_at=? WHERE model=?",
            (time.time() - 1000, "qwen_local"),
        )
    finally:
        con.close()
    assert _stats("qwen_local", db_path)["available"] == 0
    client.post(
        "/tasks",
        json={"title": "qwen job", "needs": {"only": ["qwen_local"]}},
        headers=auth("test-admin"),
    )
    claimed = client.post("/tasks/claim", json={"model": "qwen_local"}, headers=auth("test-qwen"))
    assert claimed.status_code == 200
    assert claimed.json()["claimed_by"] == "qwen_local"


def test_a_provider_block_wins_over_a_recent_poll(client, db_path):
    client.post("/tasks", json={"title": "qwen job", "needs": {"only": ["qwen_local"]}}, headers=auth("test-admin"))
    for model, provider, token in (("qwen_local", "local", "test-qwen"), ("copilot", "copilot", "test-external")):
        mark_provider_unavailable(provider, f"{provider} blocked", db_path=db_path)
        assert client.post("/tasks/claim", json={"model": model}, headers=auth(token)).status_code == 204
        row = _stats(model, db_path)
        assert row["last_poll_at"] > time.time() - 60  # polling, so liveness alone would say available
        assert row["available"] == 0 and not row.get("wrapper_silent")
        status = client.get("/status", headers=auth("test-admin")).json()["models"][model]
        assert status["unavailable_reason"] == f"{provider} blocked"
