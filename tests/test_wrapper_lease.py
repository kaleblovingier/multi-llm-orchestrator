"""A dead automatic wrapper loses its claim after STALE_SECONDS. Copilot is a bridge model too, but its
wrapper heartbeats every ~15s, so it gets the short lease; manual bridges (a person) keep the long one."""

from __future__ import annotations

import time

from hub.config import get_settings
from tests.conftest import auth


def _claim_pinned(client, model):
    r = client.post("/tasks", json={"title": f"{model} job", "needs": {"only": [model]}}, headers=auth("test-admin"))
    assert r.status_code == 200, r.text
    r = client.post("/tasks/claim", json={"model": model}, headers=auth("test-external"))
    assert r.status_code == 200, r.text
    return r.json()


def test_a_copilot_claim_gets_the_short_lease(client):
    assert _claim_pinned(client, "copilot")["lease_seconds"] == get_settings().stale_seconds == 120


def test_a_manual_bridge_claim_keeps_the_long_lease(client):
    for model in ("muse", "claude_duet", "perplexity"):
        assert _claim_pinned(client, model)["lease_seconds"] == 1800


def test_a_copilot_heartbeat_extends_by_the_short_lease(client):
    task = _claim_pinned(client, "copilot")
    before = time.time()
    r = client.post(f"/tasks/{task['id']}/heartbeat", headers=auth("test-external"))
    assert r.status_code == 200, r.text
    assert before + 120 <= r.json()["lease_until"] <= time.time() + 120
