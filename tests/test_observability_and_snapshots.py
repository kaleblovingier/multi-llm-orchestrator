"""Tests for observability endpoints (GET /tasks, /tasks/{id}, /status) and WAL snapshots."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor

from fastapi.testclient import TestClient

from hub import db
from hub.config import AGENT_MODELS, BRIDGE_MODELS, get_settings, is_paid_provider, reset_settings
from hub.context import build_context
from hub.spend import reset_rate_limit
from tests.conftest import auth


def test_observability_endpoints_require_auth(client):
    assert client.get("/tasks").status_code == 401
    assert client.get("/tasks/1").status_code == 401
    assert client.get("/status").status_code == 401


def test_list_tasks_ordering_filtering_and_limits(client, db_path):
    t1 = db.create_task("first open", db_path=db_path)
    t2 = db.create_task("second claimed", db_path=db_path)
    t3 = db.create_task("third done", db_path=db_path)
    t4 = db.create_task("fourth failed", db_path=db_path)

    assert db.claim("stub", t2["id"], db_path=db_path) is not None
    assert db.claim("stub", t3["id"], db_path=db_path) is not None
    assert db.complete_task(t3["id"], "finished", model="stub", db_path=db_path) is not None

    # Exhaust attempts on t4 so its status becomes failed (MAX_ATTEMPTS=3).
    for _ in range(3):
        assert db.claim("stub", t4["id"], db_path=db_path) is not None
        db.fail_task(t4["id"], model="stub", db_path=db_path)

    r_all = client.get("/tasks", headers=auth("test-admin"))
    assert r_all.status_code == 200
    assert [t["id"] for t in r_all.json()["tasks"]] == [t4["id"], t3["id"], t2["id"], t1["id"]]

    r_lim = client.get("/tasks?limit=2", headers=auth("test-admin"))
    assert r_lim.status_code == 200
    assert [t["id"] for t in r_lim.json()["tasks"]] == [t4["id"], t3["id"]]

    for status_name, expected_id in [
        ("open", t1["id"]),
        ("claimed", t2["id"]),
        ("done", t3["id"]),
        ("failed", t4["id"]),
    ]:
        r_f = client.get(f"/tasks?status={status_name}", headers=auth("test-admin"))
        assert r_f.status_code == 200
        assert [t["id"] for t in r_f.json()["tasks"]] == [expected_id]

    assert client.get("/tasks?limit=0", headers=auth("test-admin")).status_code == 422
    assert client.get("/tasks?limit=201", headers=auth("test-admin")).status_code == 422


def test_get_task_detail_events_and_404(client, db_path):
    assert client.get("/tasks/99999", headers=auth("test-admin")).status_code == 404

    created = client.post(
        "/tasks",
        json={"title": "detail task", "needs": {"context": 0.2}},
        headers=auth("test-admin"),
    )
    assert created.status_code == 200
    tid = created.json()["id"]

    assert db.claim("stub", tid, db_path=db_path) is not None
    assert db.complete_task(tid, "detail output", model="stub", db_path=db_path) is not None

    r = client.get(f"/tasks/{tid}", headers=auth("test-admin"))
    assert r.status_code == 200
    body = r.json()
    assert body["task"]["id"] == tid
    assert body["task"]["status"] == "done"
    assert [e["kind"] for e in body["events"]] == ["created", "claimed", "result"]

    r_limited = client.get(f"/tasks/{tid}?events_limit=2", headers=auth("test-admin"))
    assert r_limited.status_code == 200
    assert [e["kind"] for e in r_limited.json()["events"]] == ["claimed", "result"]


def test_status_reports_counts_no_secrets_and_zero_spend_invariants(db_path, monkeypatch):
    monkeypatch.setenv("ZERO_SPEND", "true")
    monkeypatch.setenv("SPEND_CAP_XAI_USD", "25.0")
    monkeypatch.setenv("GEMINI_API_KEY", "")
    reset_settings()
    reset_rate_limit()
    db.init(db_path)

    t_open = db.create_task("open one", db_path=db_path)
    t_claimed = db.create_task("claimed one", db_path=db_path)
    t_done = db.create_task("done one", db_path=db_path)
    t_failed = db.create_task("failed one", db_path=db_path)

    assert db.claim("muse", t_claimed["id"], db_path=db_path) is not None
    assert db.claim("stub", t_done["id"], db_path=db_path) is not None
    assert db.complete_task(t_done["id"], "ok", model="stub", db_path=db_path) is not None
    for _ in range(3):
        assert db.claim("stub", t_failed["id"], db_path=db_path) is not None
        db.fail_task(t_failed["id"], model="stub", db_path=db_path)

    from hub.main import app

    with TestClient(app) as tc:
        resp = tc.get("/status", headers=auth("test-admin"))
        assert resp.status_code == 200
        body = resp.json()

        assert body["status"] == "ok"
        assert body["zero_spend"] is True
        assert body["summarizer"] == "qwen_local"
        assert body["gemini_free_tier"] is True
        assert body["gemini_configured"] is False
        assert body["tasks"] == {"open": 1, "claimed": 1, "done": 1, "failed": 1, "canceled": 0}
        assert isinstance(body["spend"], list)
        assert isinstance(body["daily_spend"], list)

        serialized = json.dumps(body)
        assert "test-admin" not in serialized
        assert "test-stub" not in serialized
        assert "test-qwen" not in serialized
        assert "test-external" not in serialized

        models = body["models"]
        for name, meta in get_settings().enabled_models().items():
            assert name in models
            if name in BRIDGE_MODELS:
                expected = 1 if name == "muse" or name in AGENT_MODELS else 0  # muse holds a claim
                assert models[name]["available"] == expected
            elif is_paid_provider(meta):
                assert models[name]["available"] == 0
            else:
                assert models[name]["available"] == 1

        # Releasing the bridge claim returns muse to available==0.
        db.release_claim(t_claimed["id"], model="muse", reason="done testing", db_path=db_path)
        resp2 = tc.get("/status", headers=auth("test-admin"))
        assert resp2.status_code == 200
        assert resp2.json()["models"]["muse"]["available"] == 0
        assert t_open["id"] > 0


def test_context_404_never_calls_external_summarizer(client, db_path, monkeypatch):
    monkeypatch.setenv("SUMMARIZER", "gemini")
    monkeypatch.setenv("GEMINI_API_KEY", "dummy-key-never-called")
    monkeypatch.setenv("XAI_API_KEY", "dummy-xai-never-called")
    reset_settings()

    called = {"gemini": 0, "grokbot": 0}

    def boom_gemini(*_a, **_k):
        called["gemini"] += 1
        raise AssertionError("gemini summarize must not be called for 404")

    def boom_grokbot(*_a, **_k):
        called["grokbot"] += 1
        raise AssertionError("grokbot summarize must not be called for 404")

    monkeypatch.setattr("wrappers.gemini.summarize", boom_gemini)
    monkeypatch.setattr("wrappers.grokbot.summarize", boom_grokbot)

    assert client.get("/tasks/999999/context?window=5", headers=auth("test-admin")).status_code == 404
    monkeypatch.setenv("SUMMARIZER", "grokbot")
    reset_settings()
    assert client.get("/tasks/999999/context?window=5", headers=auth("test-admin")).status_code == 404
    assert called == {"gemini": 0, "grokbot": 0}


def test_snapshot_consistency_single_and_cross_task_findings(db_path):
    prior = db.create_task("prior task", db_path=db_path)
    db.claim("stub", prior["id"], db_path=db_path)
    db.complete_task(prior["id"], "prior-finding-body", model="stub", db_path=db_path)

    current = db.create_task("current task", db_path=db_path)
    db.post_event(current["id"], "admin", "created", "current task", db_path=db_path, touch_task=False)
    db.claim("stub", current["id"], db_path=db_path)
    db.complete_task(current["id"], "current-output", model="stub", db_path=db_path)

    snap_task, snap_events = db.get_task_with_events(current["id"], db_path=db_path)
    assert snap_task is not None and snap_task["status"] == "done"
    assert any(e["kind"] == "result" and e["body"] == "current-output" for e in snap_events)

    ctx_task, ctx_events, ctx_findings = db.get_task_context_snapshot(current["id"], db_path=db_path)
    assert ctx_task is not None and ctx_task["status"] == "done"
    assert any(e["kind"] == "result" and e["body"] == "current-output" for e in ctx_events)
    assert all(f["task_id"] != current["id"] for f in ctx_findings)
    assert any(f["task_id"] == prior["id"] and f["body"] == "prior-finding-body" for f in ctx_findings)

    ctx = build_context(current["id"], window=5, db_path=db_path, summarizer="none")
    assert ctx["task"]["status"] == "done"
    assert any(e["kind"] == "result" and e["body"] == "current-output" for e in ctx["recent"])
    assert any(f["task_id"] == prior["id"] for f in ctx["findings"])
    assert all(f.get("task_id") != current["id"] for f in ctx["findings"])


def test_snapshot_consistency_under_concurrent_readers_and_writers(db_path):
    tasks = [db.create_task(f"concurrent-{i}", db_path=db_path) for i in range(15)]
    for t in tasks:
        assert db.claim("stub", t["id"], db_path=db_path) is not None

    errors: list[str] = []

    def writer():
        for t in tasks:
            db.complete_task(t["id"], f"result-{t['id']}", model="stub", db_path=db_path)

    def reader():
        for _ in range(12):
            for t in tasks:
                snap_task, snap_events = db.get_task_with_events(t["id"], db_path=db_path)
                kinds = {e["kind"] for e in snap_events}
                if snap_task["status"] == "done" and "result" not in kinds:
                    errors.append(f"torn read in get_task_with_events for task {t['id']}")
                if "result" in kinds and snap_task["status"] != "done":
                    errors.append(f"result visible before done in get_task_with_events for task {t['id']}")

                c_task, c_events, _ = db.get_task_context_snapshot(t["id"], db_path=db_path)
                c_kinds = {e["kind"] for e in c_events}
                if c_task["status"] == "done" and "result" not in c_kinds:
                    errors.append(f"torn read in get_task_context_snapshot for task {t['id']}")
                if "result" in c_kinds and c_task["status"] != "done":
                    errors.append(f"result visible before done in get_task_context_snapshot for task {t['id']}")

                ctx = build_context(t["id"], window=10, db_path=db_path, summarizer="none")
                ctx_kinds = {e["kind"] for e in ctx["relevant"]}
                if ctx["task"]["status"] == "done" and "result" not in ctx_kinds:
                    errors.append(f"torn read in build_context for task {t['id']}")

    with ThreadPoolExecutor(max_workers=4) as pool:
        futs = [pool.submit(writer), pool.submit(reader), pool.submit(reader)]
        for fut in futs:
            fut.result()

    assert errors == []
