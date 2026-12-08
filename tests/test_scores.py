"""GET /tasks/{id}/scores: the router's per-model breakdown for the dashboard's Routing Explainer."""

from __future__ import annotations

import pytest

from hub import db
from hub.config import MODELS, WEIGHTS, reset_settings
from hub.router import route, score_model
from hub.spend import record_daily_actual
from tests.conftest import auth

ADMIN = auth("test-admin")


def _task(client, headers=ADMIN, **fields):
    r = client.post("/tasks", json={"title": "explain me", **fields}, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()["id"]


def _scores(client, task_id):
    r = client.get(f"/tasks/{task_id}/scores", headers=ADMIN)
    assert r.status_code == 200, r.text
    body = r.json()
    return body, {m["model"]: m for m in body["models"]}


def test_admin_only_and_404(client):
    task_id = _task(client)
    assert client.get(f"/tasks/{task_id}/scores").status_code == 401
    assert client.get(f"/tasks/{task_id}/scores", headers=auth("test-qwen")).status_code == 403
    assert client.get("/tasks/9999/scores", headers=ADMIN).status_code == 404


def test_breakdown_matches_the_router(client, db_path):
    task_id = _task(client, needs={"context": 1.0}, tags=["code"])
    body, models = _scores(client, task_id)
    task = db.get_task(task_id, db_path=db_path)
    assert body["winner"] == route(task["needs_json"], db_path=db_path, admin_task=True, tag="code")[0] == "grok"
    assert (body["task_id"], body["tag"], body["admin_task"], body["weights"]) == (task_id, "code", True, WEIGHTS)
    grok = models["grok"]
    assert (grok["eligible"], grok["reason"], grok["failure_penalty"]) == (True, None, 1.0)
    assert grok["context"] == pytest.approx(WEIGHTS["context"] * 0.9)  # 0.9 window for a 1.0 need
    assert grok["cost"] == pytest.approx(WEIGHTS["cost"] / 1.3)
    assert grok["total"] == pytest.approx(grok["context"] + grok["cost"] + grok["latency"] + grok["accuracy"])
    live = {"failures": 0, "accuracy": MODELS["grok"]["accuracy"]}
    assert grok["total"] == score_model(MODELS["grok"], {"context": 1.0}, live)


def test_three_failures_halve_the_total(client, db_path):
    con = db.connect(db_path)
    con.execute("UPDATE model_stats SET failures=3 WHERE model='claude'")
    con.close()
    _, models = _scores(client, _task(client))
    claude = models["claude"]
    assert claude["failure_penalty"] == 0.5
    assert claude["total"] == pytest.approx(0.5 * (claude["context"] + claude["cost"] + claude["latency"] + claude["accuracy"]))


def test_stub_is_held_back_while_a_real_model_can_win(client):
    body, models = _scores(client, _task(client))
    assert body["winner"] == "grok"
    assert (models["stub"]["eligible"], models["stub"]["reason"]) == (
        False,
        "test model: used only when no real model is eligible",
    )


def test_each_reason_a_model_is_left_out(client, db_path, monkeypatch):
    monkeypatch.setenv(
        "HUB_CLIENTS",
        "admin:test-admin,qwen_local:test-qwen,stub:test-stub,external_agent:test-external,muse_code:test-muse-code",
    )
    monkeypatch.setenv("GEMINI_API_KEY", "present-but-unused")
    monkeypatch.setenv("GEMINI_DAILY_CALL_CAP", "1")
    monkeypatch.setenv("ZERO_SPEND", "true")
    reset_settings()
    db.init(db_path)
    db.set_model_available("qwen_local", False, db_path=db_path)
    record_daily_actual("google", 1.0, db_path=db_path, model="gemini")  # Gemini uses its one daily call

    body, models = _scores(client, _task(client, headers=auth("test-qwen")))  # not admin-created
    assert models["muse_code"]["reason"] == "agent model: takes only admin-created tasks"
    assert models["muse"]["reason"] == "bridge model: only a bridge claim picks it"
    assert models["grok"]["reason"] == "paid model, locked by ZERO_SPEND"
    assert models["gemini"]["reason"] == "over its spend cap"
    assert models["qwen_local"]["reason"] == "unavailable"
    assert body["winner"] == "stub" and models["stub"]["eligible"]  # nothing real is left

    _, models = _scores(client, _task(client, needs={"only": ["stub"]}))
    assert models["grok"]["reason"] == "not in the task's only list"
