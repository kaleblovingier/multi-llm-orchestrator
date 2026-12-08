"""Copilot is a bridge model and also a wrapper-run agent, so an idle Copilot stays available unless
a provider block is in effect. The manual bridge models stay available only while they hold a claim."""

from __future__ import annotations

from hub import db
from hub.config import AGENT_MODELS, BRIDGE_MODELS
from hub.spend import mark_provider_available, mark_provider_unavailable
from tests.conftest import auth

MANUAL = BRIDGE_MODELS - AGENT_MODELS


def _available(name, db_path):
    return db.get_model_stats(name, db_path=db_path)["available"]


def test_an_idle_copilot_is_available_after_finishing_a_task(client, db_path):
    assert MANUAL == {"muse", "claude_duet", "perplexity"}
    db.set_model_available("copilot", False, db_path=db_path)  # as stored on the Dell after task 19
    db.sync_bridge_availability(db_path=db_path)
    assert _available("copilot", db_path) == 1
    client.post("/tasks", json={"title": "Copilot job", "needs": {"only": ["copilot"]}}, headers=auth("test-admin"))
    task_id = client.post("/tasks/claim", json={"model": "copilot"}, headers=auth("test-external")).json()["id"]
    done = client.post(f"/tasks/{task_id}/result", json={"result": "done"}, headers=auth("test-external"))
    assert done.status_code == 200
    assert _available("copilot", db_path) == 1
    assert {name: _available(name, db_path) for name in MANUAL} == dict.fromkeys(MANUAL, 0)


def test_a_provider_block_keeps_an_idle_copilot_unavailable_until_cleared(db_path):
    mark_provider_unavailable("copilot", "copilot quota exhausted", db_path=db_path)
    db.sync_bridge_availability(db_path=db_path)
    db.init(db_path)  # a hub restart doesn't clear it either
    assert _available("copilot", db_path) == 0
    mark_provider_available("copilot", db_path=db_path)
    assert _available("copilot", db_path) == 1
