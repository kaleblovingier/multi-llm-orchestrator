"""Perplexity is the Comet browser on the Dell, with no headless command: a manual bridge model that
takes only a task pinned to it with only=["perplexity"], never an ordinary task."""

from __future__ import annotations

import pytest

from hub import db
from hub.config import AGENT_MODELS, get_settings, is_bridge_model, reset_settings
from hub.router import pick_task_for_model, route
from tests.conftest import auth

ADMIN, BRIDGE = auth("test-admin"), auth("test-external")


@pytest.fixture
def dell(db_path, monkeypatch):
    """Zero-spend as on the Dell: paid models are locked, so Perplexity would outscore qwen_local."""
    monkeypatch.setenv("ZERO_SPEND", "true")
    reset_settings()
    db.init(db_path)
    return db_path


def _post(client, **body):
    r = client.post("/tasks", json={"title": "Research this", **body}, headers=ADMIN)
    assert r.status_code == 200, r.text
    return r.json()["id"]


def _bridge_claim(client):
    return client.post("/tasks/claim", json={"model": "perplexity"}, headers=BRIDGE)


def test_perplexity_is_a_bridge_model_with_no_wrapper():
    assert is_bridge_model("perplexity") and "perplexity" not in AGENT_MODELS
    assert "perplexity" in get_settings().enabled_models()  # no token or API key needed


def test_a_normal_task_never_goes_to_perplexity(client, dell):
    task_id = _post(client)
    assert route({}, db_path=dell, admin_task=True, force_available={"perplexity"})[0] == "qwen_local"
    assert _bridge_claim(client).status_code == 204
    for name in ("qwen_local", "stub"):  # even with nothing else left to take it
        db.set_model_available(name, False, db_path=dell)
    assert _bridge_claim(client).status_code == 204
    assert db.get_task(task_id, db_path=dell)["status"] == "open"


def test_only_a_task_pinned_to_perplexity_is_claimable_by_the_bridge(client, dell):
    normal = _post(client)
    pinned = _post(client, needs={"only": ["perplexity"]})
    r = _bridge_claim(client)
    assert r.status_code == 200, r.text
    assert (r.json()["id"], r.json()["claimed_by"]) == (pinned, "perplexity")
    assert _bridge_claim(client).status_code == 204
    assert pick_task_for_model("qwen_local", db_path=dell)["id"] == normal  # left for the automatic models
