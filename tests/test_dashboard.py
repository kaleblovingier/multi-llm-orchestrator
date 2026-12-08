"""Tests for the read-only /dashboard HTML page and admin-only /dashboard/data API."""

from __future__ import annotations

import json

import pytest

from hub import db
from hub.config import get_settings, reset_settings
from hub.spend import day_key, record_daily_actual
from tests.conftest import auth


def test_dashboard_page_serves_html_without_secrets(client, db_path, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "dummy-secret-gemini-key")
    monkeypatch.setenv("XAI_API_KEY", "dummy-secret-xai-key")
    reset_settings()

    resp = client.get("/dashboard")
    assert resp.status_code == 200
    assert "text/html" in resp.headers.get("content-type", "")
    assert resp.headers.get("cache-control") == "no-store"
    assert resp.headers.get("x-content-type-options") == "nosniff"
    assert resp.headers.get("referrer-policy") == "no-referrer"

    html = resp.text
    assert "/dashboard/data" in html
    assert 'type="password"' in html
    assert "10000" in html
    assert "Daily Calls" in html
    assert "Samples" in html
    assert "Success %" in html
    assert "Avg Rating" in html
    assert "Effective Accuracy" in html
    assert "/feedback" in html
    assert '"n/a"' in html
    assert "status-filter" in html
    assert "model-filter" in html
    assert "task-detail-panel" in html
    assert "/cancel" in html
    assert "priority" in html
    assert "depends_on" in html
    # Round 6 Control Center assertions
    assert "Control Center" in html
    assert "tab-team" in html
    assert "tab-board" in html
    assert "tab-post" in html
    assert "kanban-board" in html
    assert "post-task-form" in html
    assert "routing-explainer" in html
    assert "/scores" in html
    assert "Watchdog Last Run" in html
    assert "Last Backup" in html
    assert "Public URL" in html
    for agent_inbox in ("inbox/claude.md", "inbox/antigravity.md", "inbox/codex.md"):
        assert agent_inbox in html
    for model_id in ("qwen_local", "gemini", "muse_code", "muse", "copilot", "claude_duet", "hermes", "codex"):
        assert model_id in html
    # Round 7 Crew panel assertions
    assert "tab-crew" in html
    assert "crew-board-cards" in html
    assert "crew-builder-cards" in html
    assert "crew-detail-panel" in html
    assert "lounge-note-form" in html
    assert "crew-task-form" in html
    assert "crew-feed" in html
    assert "/lounge" in html
    assert "Failure Penalty" in html
    assert "Eligible" in html
    assert "Reason" in html
    assert "Unavailable Reason" in html
    assert "unavailable_reason" in html
    assert "explainer-summary" in html
    assert "explainer-note" in html
    assert "3+ recorded failures" in html
    assert "BRIDGE_ONLY_MODELS" in html
    assert "bridgeWaitingModels" in html
    assert "waiting on bridge" in html
    assert "extractTaskRating" in html
    assert "Not rated yet" in html
    assert "disconnected-hint" in html
    assert "Paste the admin bearer token above and click Connect" in html
    assert "perplexity" in html
    assert "effectiveBoardCrew" in html
    assert "manual bridge, pinned only" in html
    assert "tab-btn-meeting" in html
    assert "tab-meeting" in html
    assert "meeting-create-form" in html
    assert "meeting-topic" in html
    assert "meeting-speakers" in html
    assert "meeting-max-rounds" in html
    assert "meeting-list" in html
    assert "meeting-room-detail" in html
    assert "/meetings" in html
    assert "meeting API not loaded" in html
    assert "extractMeetingsList" in html
    assert "normalizeMeetingDetail" in html
    assert "tab-btn-swarm" in html
    assert "tab-swarm" in html
    assert "swarm-create-form" in html
    assert "swarm-topic" in html
    assert "swarm-models-picker" in html
    assert "swarm-runs" in html
    assert "groupSwarmRuns" in html
    assert "waiting on children" in html
    assert '"swarm"' in html
    assert '"synthesis"' in html
    assert "swarm-compare-grid" in html
    assert "formatSwarmResultPreview" in html
    assert "renderSwarmResultBox" in html
    assert "no result yet" in html
    assert "Show more" in html
    assert "Show less" in html
    assert "isSwarmChildMissing" in html
    assert "extractSwarmChildPiece" in html
    assert "tokenizeOverlapWords" in html
    assert "computeWordOverlap" in html
    assert "swarm-overlap-warn" in html
    assert "detectStalledMeeting" in html
    assert "Meeting stalled on" in html
    assert "parseMeetingTurnSkip" in html
    assert "analyzeMeetingRounds" in html
    assert "[skipped: failed]" in html
    assert "[skipped: canceled]" in html
    assert "meeting-turn-skipped" in html
    assert "meeting-round-empty" in html
    assert ": no successful speaker" in html
    assert "0.15" in html
    assert "Possible off-topic / low word overlap" in html
    assert "high overlap is not a quality pass" in html
    assert "extractMissingCitationEvents" in html
    assert "synthesis_missing_citation" in html
    assert "missing citation" in html
    assert "localStorage" not in html
    assert "sessionStorage" not in html
    assert "n/a · idle" in html
    for crew_name in ("Grok Bot", "Claude Code", "Antigravity", "Codex", "Hermes Desktop", "Kaleb"):
        assert crew_name in html

    for secret in (
        "test-admin",
        "test-stub",
        "test-qwen",
        "test-external",
        "test-grokbot",
        "dummy-secret-gemini-key",
        "dummy-secret-xai-key",
    ):
        assert secret not in html


def test_dashboard_data_requires_admin_token(client):
    assert client.get("/dashboard/data").status_code == 401
    assert client.get("/dashboard/data", headers=auth("wrong-token")).status_code == 401

    for non_admin_token in ("test-stub", "test-qwen", "test-external", "test-grokbot"):
        resp = client.get("/dashboard/data", headers=auth(non_admin_token))
        assert resp.status_code == 403

    ok = client.get("/dashboard/data", headers=auth("test-admin"))
    assert ok.status_code == 200
    assert ok.headers.get("cache-control") == "no-store"


def test_dashboard_data_counts_models_and_last_20_tasks(client, db_path):
    created_ids: list[int] = []
    for i in range(25):
        t = db.create_task(f"task-{i}", db_path=db_path)
        created_ids.append(t["id"])

    # Leave tasks 0..21 open (22 open), claim #22 as muse, complete #23 as stub,
    # and fail #24 three times as stub so it becomes failed with 3 model failures.
    claimed_tid = created_ids[22]
    done_tid = created_ids[23]
    failed_tid = created_ids[24]

    assert db.claim("muse", claimed_tid, db_path=db_path) is not None
    assert db.claim("stub", done_tid, db_path=db_path) is not None
    assert db.complete_task(done_tid, "done-ok", model="stub", db_path=db_path) is not None
    for _ in range(3):
        assert db.claim("stub", failed_tid, db_path=db_path) is not None
        db.fail_task(failed_tid, model="stub", db_path=db_path)

    resp = client.get("/dashboard/data", headers=auth("test-admin"))
    assert resp.status_code == 200
    body = resp.json()

    assert body["status"] == "ok"
    assert isinstance(body["generated_at"], float)
    assert body["tasks"] == {"open": 22, "claimed": 1, "done": 1, "failed": 1}
    assert sum(body["tasks"].values()) == 25

    models = body["models"]
    for name in get_settings().enabled_models():
        assert name in models
        assert "available" in models[name]
        assert "failures" in models[name]
    assert models["stub"]["available"] == 1
    assert models["stub"]["failures"] == 3
    assert models["muse"]["available"] == 1

    recent = body["recent_tasks"]
    assert len(recent) == 20
    assert [t["id"] for t in recent] == list(reversed(created_ids[5:]))

    by_id = {t["id"]: t for t in recent}
    assert by_id[claimed_tid]["status"] == "claimed"
    assert by_id[claimed_tid]["claimed_by"] == "muse"
    assert by_id[done_tid]["status"] == "done"
    assert by_id[done_tid]["claimed_by"] == "stub"
    assert by_id[failed_tid]["status"] == "failed"
    assert by_id[failed_tid]["claimed_by"] is None
    assert by_id[created_ids[21]]["status"] == "open"
    assert by_id[created_ids[21]]["claimed_by"] is None

    limited = client.get("/dashboard/data?limit=5", headers=auth("test-admin"))
    assert limited.status_code == 200
    assert [t["id"] for t in limited.json()["recent_tasks"]] == list(reversed(created_ids[20:]))

    assert client.get("/dashboard/data?limit=0", headers=auth("test-admin")).status_code == 422
    assert client.get("/dashboard/data?limit=101", headers=auth("test-admin")).status_code == 422


def test_dashboard_data_never_leaks_tokens_or_keys(client, db_path, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "dummy-secret-gemini-key")
    monkeypatch.setenv("XAI_API_KEY", "dummy-secret-xai-key")
    reset_settings()
    db.init(db_path)

    resp = client.get("/dashboard/data", headers=auth("test-admin"))
    assert resp.status_code == 200
    body = resp.json()
    assert body["gemini_configured"] is True

    serialized = json.dumps(body)
    for secret in (
        "test-admin",
        "test-stub",
        "test-qwen",
        "test-external",
        "test-grokbot",
        "dummy-secret-gemini-key",
        "dummy-secret-xai-key",
    ):
        assert secret not in serialized


def test_dashboard_data_daily_calls_used_against_cap(client, db_path, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "dummy-gemini-key")
    monkeypatch.setenv("GEMINI_FREE_TIER", "true")
    monkeypatch.setenv("GEMINI_DAILY_CALL_CAP", "200")
    reset_settings()
    db.init(db_path)

    resp = client.get("/dashboard/data", headers=auth("test-admin"))
    assert resp.status_code == 200
    body = resp.json()

    today = day_key()
    assert body["day"] == today
    assert body["models"]["gemini"]["daily_calls_used"] == 0.0
    assert body["models"]["gemini"]["daily_calls_cap"] == 200.0
    assert body["models"]["qwen_local"]["daily_calls_used"] == 0.0
    assert body["models"]["qwen_local"]["daily_calls_cap"] is None

    record_daily_actual("google", 42, db_path=db_path)

    resp2 = client.get("/dashboard/data", headers=auth("test-admin"))
    assert resp2.status_code == 200
    body2 = resp2.json()
    assert body2["models"]["gemini"]["daily_calls_used"] == 42.0
    assert body2["models"]["gemini"]["daily_calls_cap"] == 200.0
    google_rows = [r for r in body2["daily_spend"] if r["provider"] == "google"]
    assert len(google_rows) == 1
    assert google_rows[0]["day"] == today
    assert google_rows[0]["spent"] == 42.0

    # Lowering the daily cap takes effect immediately in /dashboard/data.
    monkeypatch.setenv("GEMINI_DAILY_CALL_CAP", "50")
    reset_settings()

    resp3 = client.get("/dashboard/data", headers=auth("test-admin"))
    assert resp3.status_code == 200
    body3 = resp3.json()
    assert body3["models"]["gemini"]["daily_calls_used"] == 42.0
    assert body3["models"]["gemini"]["daily_calls_cap"] == 50.0
    assert "dummy-gemini-key" not in json.dumps(body3)


def test_dashboard_control_center_data_flows(client, db_path):
    created = client.post(
        "/tasks",
        json={
            "title": "control center task",
            "description": "Verify full detail, feedback, and accuracy blend",
            "tags": ["ui"],
            "needs": {"context": 0.4, "only": ["stub"]},
            "priority": 2,
        },
        headers=auth("test-admin"),
    )
    assert created.status_code == 200
    tid = created.json()["id"]

    assert db.claim("stub", tid, db_path=db_path) is not None
    assert db.complete_task(tid, "control center result", model="stub", db_path=db_path) is not None

    detail = client.get(f"/tasks/{tid}", headers=auth("test-admin"))
    assert detail.status_code == 200
    detail_task = detail.json()["task"]
    assert detail_task["description"] == "Verify full detail, feedback, and accuracy blend"
    assert detail_task["result"] == "control center result"
    assert detail_task["priority"] == 2

    fb = client.post(
        f"/tasks/{tid}/feedback",
        json={"rating": 5, "note": "great"},
        headers=auth("test-admin"),
    )
    assert fb.status_code == 200
    fb_body = fb.json()
    assert fb_body["rating"] == 5
    assert fb_body["note"] == "great"

    dash = client.get("/dashboard/data", headers=auth("test-admin"))
    assert dash.status_code == 200
    dash_body = dash.json()
    acc = dash_body["models"]["stub"]["accuracy"]
    assert isinstance(acc, dict)
    assert acc["samples"] >= 1
    assert acc["success_rate"] == 1.0
    assert acc["avg_rating"] == 5.0
    assert isinstance(acc["effective"], float)
    assert "test-admin" not in json.dumps(dash_body)


def test_dashboard_crew_task_and_lounge_fallback(client, db_path):
    # Crew task contract: POST /tasks with tags=["crew"] and needs.only=[model].
    created = client.post(
        "/tasks",
        json={
            "title": "hello crew",
            "description": "Say hi back to Kaleb",
            "tags": ["crew"],
            "needs": {"only": ["stub"]},
        },
        headers=auth("test-admin"),
    )
    assert created.status_code == 200
    tid = created.json()["id"]

    assert db.claim("stub", tid, db_path=db_path) is not None
    assert db.complete_task(tid, "Hi Kaleb from stub!", model="stub", db_path=db_path) is not None

    tasks_resp = client.get("/tasks?limit=50", headers=auth("test-admin"))
    assert tasks_resp.status_code == 200
    rows = [t for t in tasks_resp.json()["tasks"] if t["id"] == tid]
    assert len(rows) == 1
    assert "crew" in (rows[0].get("tags") or "")
    assert rows[0]["description"] == "Say hi back to Kaleb"
    assert rows[0]["claimed_by"] == "stub"
    assert rows[0]["result"] == "Hi Kaleb from stub!"

    # Before C adds GET /lounge, hub returns 404 (UI shows "n/a"); once added, returns 200 with sections.
    lounge_resp = client.get("/lounge", headers=auth("test-admin"))
    assert lounge_resp.status_code in (200, 404)
    if lounge_resp.status_code == 200:
        assert isinstance(lounge_resp.json().get("sections"), list)
    assert "test-admin" not in json.dumps(tasks_resp.json())


def test_dashboard_lounge_api_roundtrip_and_scores_fallback(client, db_path, tmp_path, monkeypatch):
    lounge_file = tmp_path / "LOUNGE.md"
    monkeypatch.setenv("LOUNGE_PATH", str(lounge_file))
    reset_settings()

    assert client.get("/lounge").status_code == 401
    assert client.get("/lounge", headers=auth("test-stub")).status_code == 403

    r_get = client.get("/lounge", headers=auth("test-admin"))
    assert r_get.status_code == 200
    assert r_get.json() == {"sections": []}

    r_post = client.post(
        "/lounge",
        json={"author": "Kaleb", "note": "Round 8 hello"},
        headers=auth("test-admin"),
    )
    assert r_post.status_code == 200
    sections = r_post.json()["sections"]
    assert any(s["name"] == "Kaleb" and "Round 8 hello" in s["body"] for s in sections)
    assert "test-admin" not in json.dumps(r_post.json())

    created = client.post(
        "/tasks",
        json={"title": "score explainer check", "needs": {"context": 0.4}},
        headers=auth("test-admin"),
    )
    assert created.status_code == 200
    tid = created.json()["id"]

    scores_resp = client.get(f"/tasks/{tid}/scores", headers=auth("test-admin"))
    assert scores_resp.status_code in (200, 404)
    assert "test-admin" not in scores_resp.text


def test_dashboard_scores_explainer_live_contract(client, db_path, monkeypatch):
    monkeypatch.setenv(
        "HUB_CLIENTS",
        "admin:test-admin,grokbot:test-grokbot,qwen_local:test-qwen,stub:test-stub,external_agent:test-external,muse_code:test-muse-code",
    )
    monkeypatch.setenv("XAI_API_KEY", "dummy-xai-key")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "dummy-anthropic-key")
    monkeypatch.setenv("ZERO_SPEND", "false")
    reset_settings()
    db.init(db_path)

    # Simulate 3 failures on claude (0.5 penalty) and unavailable on qwen_local.
    con = db.connect(db_path)
    con.execute("UPDATE model_stats SET failures=3 WHERE model='claude'")
    con.commit()
    con.close()
    db.set_model_available("qwen_local", False, db_path=db_path)

    created = client.post(
        "/tasks",
        json={"title": "live explainer contract", "tags": ["code"], "needs": {"context": 0.6}},
        headers=auth("test-admin"),
    )
    assert created.status_code == 200
    tid = created.json()["id"]

    resp = client.get(f"/tasks/{tid}/scores", headers=auth("test-admin"))
    assert resp.status_code == 200
    body = resp.json()
    assert set(body.keys()) >= {"task_id", "status", "tag", "admin_task", "winner", "weights", "models"}
    assert body["task_id"] == tid
    assert body["status"] == "open"
    assert body["tag"] == "code"
    assert body["admin_task"] is True
    assert body["winner"] is not None
    assert set(body["weights"].keys()) == {"context", "cost", "latency", "accuracy"}

    by_model = {}
    for row in body["models"]:
        assert set(row.keys()) >= {
            "model",
            "eligible",
            "reason",
            "context",
            "cost",
            "latency",
            "accuracy",
            "failure_penalty",
            "total",
        }
        by_model[row["model"]] = row

    claude = by_model["claude"]
    assert claude["failure_penalty"] == 0.5
    assert claude["total"] == pytest.approx(
        0.5 * (claude["context"] + claude["cost"] + claude["latency"] + claude["accuracy"])
    )

    qwen = by_model["qwen_local"]
    assert qwen["eligible"] is False
    assert qwen["reason"] == "unavailable"

    muse = by_model["muse"]
    assert muse["eligible"] is False
    assert muse["reason"] == "bridge model: only a bridge claim picks it"

    non_admin = client.post(
        "/tasks",
        json={"title": "non-admin explainer", "needs": {"context": 0.3}},
        headers=auth("test-qwen"),
    )
    assert non_admin.status_code == 200
    na_resp = client.get(f"/tasks/{non_admin.json()['id']}/scores", headers=auth("test-admin"))
    assert na_resp.status_code == 200
    na_body = na_resp.json()
    assert na_body["admin_task"] is False
    na_models = {m["model"]: m for m in na_body["models"]}
    assert na_models["muse_code"]["eligible"] is False
    assert na_models["muse_code"]["reason"] == "agent model: takes only admin-created tasks"

    serialized = resp.text + na_resp.text
    for secret in ("test-admin", "test-qwen", "test-muse-code", "dummy-xai-key", "dummy-anthropic-key"):
        assert secret not in serialized


def test_dashboard_bridge_only_open_task_contract(client, db_path):
    muse_task = client.post(
        "/tasks",
        json={
            "title": "bridge check muse",
            "description": "Synthetic task awaiting bridge claim",
            "needs": {"only": ["muse"]},
        },
        headers=auth("test-admin"),
    )
    assert muse_task.status_code == 200
    muse_tid = muse_task.json()["id"]

    duet_task = client.post(
        "/tasks",
        json={
            "title": "bridge check claude_duet",
            "description": "Synthetic task awaiting bridge claim",
            "needs": {"only": ["claude_duet"]},
        },
        headers=auth("test-admin"),
    )
    assert duet_task.status_code == 200
    duet_tid = duet_task.json()["id"]

    tasks_resp = client.get("/tasks?limit=50", headers=auth("test-admin"))
    assert tasks_resp.status_code == 200
    by_id = {t["id"]: t for t in tasks_resp.json()["tasks"]}
    assert by_id[muse_tid]["status"] == "open"
    assert json.loads(by_id[muse_tid]["needs_json"]) == {"only": ["muse"]}
    assert by_id[duet_tid]["status"] == "open"
    assert json.loads(by_id[duet_tid]["needs_json"]) == {"only": ["claude_duet"]}

    dash_resp = client.get("/dashboard/data", headers=auth("test-admin"))
    assert dash_resp.status_code == 200
    dash_by_id = {t["id"]: t for t in dash_resp.json()["recent_tasks"]}
    assert dash_by_id[muse_tid]["status"] == "open"
    assert dash_by_id[duet_tid]["status"] == "open"

    for tid, target in ((muse_tid, "muse"), (duet_tid, "claude_duet")):
        detail_resp = client.get(f"/tasks/{tid}", headers=auth("test-admin"))
        assert detail_resp.status_code == 200
        assert detail_resp.json()["task"]["status"] == "open"
        assert json.loads(detail_resp.json()["task"]["needs_json"]) == {"only": [target]}
        assert "test-admin" not in detail_resp.text

        scores_resp = client.get(f"/tasks/{tid}/scores", headers=auth("test-admin"))
        assert scores_resp.status_code == 200
        body = scores_resp.json()
        assert body["status"] == "open"
        assert body["winner"] is None
        by_model = {m["model"]: m for m in body["models"]}
        assert by_model[target]["eligible"] is False
        assert by_model[target]["reason"] == "bridge model: only a bridge claim picks it"
        for other_name, other_row in by_model.items():
            if other_name != target:
                assert other_row["eligible"] is False
                assert other_row["reason"] == "not in the task's only list"
        assert "test-admin" not in scores_resp.text

    assert "test-admin" not in tasks_resp.text
    assert "test-admin" not in dash_resp.text


def test_dashboard_perplexity_pinned_only_bridge_contract(client, db_path):
    unpinned = client.post(
        "/tasks",
        json={"title": "general perplexity check"},
        headers=auth("test-admin"),
    )
    assert unpinned.status_code == 200
    unpinned_scores = client.get(f"/tasks/{unpinned.json()['id']}/scores", headers=auth("test-admin"))
    assert unpinned_scores.status_code == 200
    unpinned_models = {m["model"]: m for m in unpinned_scores.json()["models"]}
    assert unpinned_models["perplexity"]["eligible"] is False
    assert unpinned_models["perplexity"]["reason"] == "manual model: takes only tasks pinned to it"

    pinned = client.post(
        "/tasks",
        json={"title": "pinned perplexity check", "needs": {"only": ["perplexity"]}},
        headers=auth("test-admin"),
    )
    assert pinned.status_code == 200
    pinned_scores = client.get(f"/tasks/{pinned.json()['id']}/scores", headers=auth("test-admin"))
    assert pinned_scores.status_code == 200
    body = pinned_scores.json()
    assert body["status"] == "open"
    assert body["winner"] is None
    pinned_models = {m["model"]: m for m in body["models"]}
    assert pinned_models["perplexity"]["eligible"] is False
    assert pinned_models["perplexity"]["reason"] == "bridge model: only a bridge claim picks it"
    for other_name, other_row in pinned_models.items():
        if other_name != "perplexity":
            assert other_row["eligible"] is False
            assert other_row["reason"] == "not in the task's only list"

    serialized = unpinned_scores.text + pinned_scores.text
    assert "test-admin" not in serialized


def test_dashboard_meeting_endpoints_graceful_fallback(client):
    list_resp = client.get("/meetings", headers=auth("test-admin"))
    assert list_resp.status_code in (200, 404, 405)
    assert "test-admin" not in list_resp.text
    if list_resp.status_code == 200:
        list_body = list_resp.json()
        assert isinstance(list_body, list) or isinstance(list_body.get("meetings"), list)

    create_resp = client.post(
        "/meetings",
        json={"topic": "synthetic brainstorm check"},
        headers=auth("test-admin"),
    )
    assert create_resp.status_code in (200, 201, 404, 405)
    assert "test-admin" not in create_resp.text
    if create_resp.status_code in (200, 201):
        created = create_resp.json()
        mid = created.get("id") if isinstance(created, dict) else None
        if mid is not None:
            detail_resp = client.get(f"/meetings/{mid}", headers=auth("test-admin"))
            assert detail_resp.status_code == 200
            detail_body = detail_resp.json()
            for key in ("topic", "status", "speakers", "turns"):
                assert key in detail_body
            assert "test-admin" not in detail_resp.text


def test_dashboard_swarm_parallel_children_and_synthesis_dependency(client, db_path):
    child1 = client.post(
        "/tasks",
        json={
            "title": "Swarm: synthetic topic [qwen_local]",
            "description": "synthetic topic",
            "tags": ["swarm"],
            "needs": {"only": ["qwen_local"]},
        },
        headers=auth("test-admin"),
    )
    assert child1.status_code == 200
    c1_id = child1.json()["id"]

    child2 = client.post(
        "/tasks",
        json={
            "title": "Swarm: synthetic topic [stub]",
            "description": "synthetic topic",
            "tags": ["swarm"],
            "needs": {"only": ["stub"]},
        },
        headers=auth("test-admin"),
    )
    assert child2.status_code == 200
    c2_id = child2.json()["id"]

    synth = client.post(
        "/tasks",
        json={
            "title": "Swarm synthesis: synthetic topic",
            "description": "Synthesize answers",
            "tags": ["swarm", "synthesis"],
            "needs": {"only": ["stub"]},
            "depends_on": [c1_id, c2_id],
        },
        headers=auth("test-admin"),
    )
    assert synth.status_code == 200
    synth_id = synth.json()["id"]

    tasks_resp = client.get("/tasks?limit=50", headers=auth("test-admin"))
    assert tasks_resp.status_code == 200
    by_id = {t["id"]: t for t in tasks_resp.json()["tasks"]}
    assert json.loads(by_id[c1_id]["tags"]) == ["swarm"]
    assert json.loads(by_id[synth_id]["tags"]) == ["swarm", "synthesis"]
    assert json.loads(by_id[synth_id]["depends_on"]) == [c1_id, c2_id]

    # Synthesis must stay blocked until BOTH children are done.
    claim_stub_1 = client.post("/tasks/claim", json={"model": "stub"}, headers=auth("test-stub"))
    assert claim_stub_1.status_code == 200
    assert claim_stub_1.json()["id"] == c2_id

    res2 = client.post(f"/tasks/{c2_id}/result", json={"result": "stub child answer"}, headers=auth("test-stub"))
    assert res2.status_code == 200

    # c1 is still open, so stub cannot claim synthesis yet.
    claim_stub_blocked = client.post("/tasks/claim", json={"model": "stub"}, headers=auth("test-stub"))
    assert claim_stub_blocked.status_code == 204

    claim_qwen = client.post("/tasks/claim", json={"model": "qwen_local"}, headers=auth("test-qwen"))
    assert claim_qwen.status_code == 200
    assert claim_qwen.json()["id"] == c1_id
    res1 = client.post(f"/tasks/{c1_id}/result", json={"result": "qwen child answer"}, headers=auth("test-qwen"))
    assert res1.status_code == 200

    # Now both dependencies are done, so synthesis is claimable and can complete.
    claim_synth = client.post("/tasks/claim", json={"model": "stub"}, headers=auth("test-stub"))
    assert claim_synth.status_code == 200
    assert claim_synth.json()["id"] == synth_id
    res_synth = client.post(
        f"/tasks/{synth_id}/result",
        json={"result": "final synthesis"},
        headers=auth("test-stub"),
    )
    assert res_synth.status_code == 200
    assert res_synth.json()["status"] == "done"

    final_tasks_resp = client.get("/tasks?limit=50", headers=auth("test-admin"))
    assert final_tasks_resp.status_code == 200
    final_by_id = {t["id"]: t for t in final_tasks_resp.json()["tasks"]}
    assert final_by_id[c1_id]["result"] == "qwen child answer"
    assert final_by_id[c2_id]["result"] == "stub child answer"
    assert final_by_id[synth_id]["result"] == "final synthesis"

    assert "test-admin" not in tasks_resp.text
    assert "test-admin" not in final_tasks_resp.text


def test_dashboard_stalled_meeting_waiting_on_contract(client):
    created = client.post(
        "/meetings",
        json={"topic": "synthetic stall check", "speakers": ["qwen_local", "copilot"], "max_rounds": 1},
        headers=auth("test-admin"),
    )
    assert created.status_code == 200
    meeting = created.json()
    mid = meeting["id"]
    waiting = meeting["waiting_on"]
    assert waiting == {"speaker": "qwen_local", "task_id": waiting["task_id"]}
    turn_tid = waiting["task_id"]

    cancel_resp = client.post(f"/tasks/{turn_tid}/cancel", headers=auth("test-admin"))
    assert cancel_resp.status_code == 200
    assert cancel_resp.json()["status"] == "canceled"

    detail_resp = client.get(f"/meetings/{mid}", headers=auth("test-admin"))
    assert detail_resp.status_code == 200
    detail = detail_resp.json()
    task_resp = client.get(f"/tasks/{turn_tid}", headers=auth("test-admin"))
    assert task_resp.status_code == 200
    assert task_resp.json()["task"]["status"] == "canceled"

    # Supports both current stalled waiting_on and future backend auto-skip on cancel.
    if detail.get("waiting_on") and detail["waiting_on"].get("task_id") == turn_tid:
        assert detail["waiting_on"]["speaker"] == "qwen_local"
    else:
        assert any(
            t.get("speaker") == "qwen_local" and "canceled" in str(t.get("body", ""))
            for t in detail.get("turns", [])
        )

    assert "test-admin" not in detail_resp.text
    assert "test-admin" not in task_resp.text
