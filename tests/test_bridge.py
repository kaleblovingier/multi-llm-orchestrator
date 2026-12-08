"""Bridge models, longer leases, and external_agent claim/complete."""

from __future__ import annotations

import sqlite3
import time

from hub import db
from hub.config import AGENT_MODELS, BRIDGE_MODELS, reset_settings, resolve_lease_seconds
from hub.reaper import reap_once
from hub.router import pick_task_for_model, route, scores_for
from tests.conftest import auth


def test_resolve_lease_seconds_caps_and_defaults(db_path, monkeypatch):
    monkeypatch.setenv("STALE_SECONDS", "120")
    monkeypatch.setenv("BRIDGE_LEASE_SECONDS", "1800")
    monkeypatch.setenv("MAX_LEASE_SECONDS", "1800")
    reset_settings()
    assert resolve_lease_seconds("stub") == 120
    assert resolve_lease_seconds("muse") == 1800
    assert resolve_lease_seconds("copilot", 99999) == 1800
    assert resolve_lease_seconds("muse", 60) == 60
    assert resolve_lease_seconds("stub", 50) == 50


def test_schema_migration_adds_lease_columns(tmp_path, monkeypatch):
    path = str(tmp_path / "legacy.db")
    monkeypatch.setenv("DB_PATH", path)
    reset_settings()
    con = sqlite3.connect(path)
    con.executescript(
        """
        CREATE TABLE tasks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT,
            tags TEXT,
            needs_json TEXT,
            status TEXT,
            claimed_by TEXT,
            claimed_at REAL,
            updated_at REAL,
            attempts INTEGER DEFAULT 0,
            result TEXT
        );
        CREATE TABLE events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id INTEGER, model TEXT, kind TEXT, body TEXT, ts REAL
        );
        CREATE TABLE model_stats (
            model TEXT PRIMARY KEY,
            failures INTEGER DEFAULT 0,
            successes INTEGER DEFAULT 0,
            avg_latency REAL DEFAULT 0,
            accuracy REAL DEFAULT 0,
            available INTEGER DEFAULT 1
        );
        """
    )
    con.close()
    db.init(path)
    con = sqlite3.connect(path)
    cols = {row[1] for row in con.execute("PRAGMA table_info(tasks)")}
    con.close()
    assert "lease_until" in cols
    assert "lease_seconds" in cols
    assert {"created_by", "description", "priority", "depends_on"} <= cols


def test_bridge_models_start_unavailable_and_do_not_win_auto_route(db_path):
    for name in BRIDGE_MODELS:
        stats = db.get_model_stats(name, db_path=db_path)
        assert stats is not None
        assert stats["available"] == (1 if name in AGENT_MODELS else 0)  # copilot's wrapper runs it
    winner, _ = route({"context": 1.0}, db_path=db_path)
    assert winner not in BRIDGE_MODELS
    # Scoring itself is unchanged and still includes them.
    scores = scores_for({"context": 1.0}, db_path=db_path)
    assert "muse" in scores and "claude_duet" in scores and "copilot" in scores


def test_bridge_available_flag_does_not_starve_wrappers(db_path):
    db.set_model_available("muse", True, db_path=db_path)
    winner, _ = route({"context": 0.5}, db_path=db_path)
    assert winner not in BRIDGE_MODELS
    assert winner is not None


def test_only_muse_task_is_claimable_by_bridge(db_path, client):
    created = client.post(
        "/tasks",
        json={"title": "Ask Muse this", "needs": {"only": ["muse"]}},
        headers=auth("test-admin"),
    )
    assert created.status_code == 200
    task_id = created.json()["id"]
    # Automatic wrappers must not take it.
    assert pick_task_for_model("stub", db_path=db_path) is None
    assert pick_task_for_model("qwen_local", db_path=db_path) is None
    r = client.post("/tasks/claim", json={"model": "muse"}, headers=auth("test-external"))
    assert r.status_code == 200
    body = r.json()
    assert body["id"] == task_id
    assert body["claimed_by"] == "muse"
    assert body["status"] == "claimed"
    assert body["lease_seconds"] == 1800
    assert body["lease_until"] > time.time() + 1700
    stats = db.get_model_stats("muse", db_path=db_path)
    assert stats["available"] == 1


def test_external_agent_cannot_claim_as_grok_or_qwen(client):
    client.post(
        "/tasks",
        json={"title": "open", "needs": {"context": 0.2}},
        headers=auth("test-admin"),
    )
    r = client.post("/tasks/claim", json={"model": "qwen_local"}, headers=auth("test-external"))
    assert r.status_code == 403
    r = client.post("/tasks/claim", json={"model": "grok"}, headers=auth("test-external"))
    assert r.status_code == 403
    r = client.post("/tasks/claim", json={"model": "stub"}, headers=auth("test-external"))
    assert r.status_code == 403


def test_other_tokens_cannot_claim_as_muse(client):
    client.post(
        "/tasks",
        json={"title": "Muse only", "needs": {"only": ["muse"]}},
        headers=auth("test-admin"),
    )
    r = client.post("/tasks/claim", json={"model": "muse"}, headers=auth("test-stub"))
    assert r.status_code == 403
    r = client.post("/tasks/claim", json={"model": "muse"}, headers=auth("test-qwen"))
    assert r.status_code == 403


def test_lease_seconds_is_capped_on_claim(db_path, client):
    client.post(
        "/tasks",
        json={"title": "copilot job", "needs": {"only": ["copilot"]}},
        headers=auth("test-admin"),
    )
    r = client.post(
        "/tasks/claim",
        json={"model": "copilot", "lease_seconds": 99999},
        headers=auth("test-external"),
    )
    assert r.status_code == 200
    assert r.json()["lease_seconds"] == 1800


def test_bridge_complete_release_and_heartbeat(db_path, client):
    client.post(
        "/tasks",
        json={"title": "Claude Duet, please write a plan", "needs": {"only": ["claude_duet"]}},
        headers=auth("test-admin"),
    )
    claimed = client.post(
        "/tasks/claim",
        json={"model": "claude_duet"},
        headers=auth("test-external"),
    )
    assert claimed.status_code == 200
    task_id = claimed.json()["id"]
    first_until = claimed.json()["lease_until"]

    # A regular wrapper token cannot complete a bridge claim.
    denied = client.post(
        f"/tasks/{task_id}/result",
        json={"result": "nope"},
        headers=auth("test-stub"),
    )
    assert denied.status_code == 409

    hb = client.post(f"/tasks/{task_id}/heartbeat", headers=auth("test-external"))
    assert hb.status_code == 200
    assert hb.json()["lease_until"] >= first_until

    done = client.post(
        f"/tasks/{task_id}/result",
        json={"result": "Here is the plan."},
        headers=auth("test-external"),
    )
    assert done.status_code == 200
    assert done.json()["status"] == "done"
    assert done.json()["result"] == "Here is the plan."
    assert db.get_model_stats("claude_duet", db_path=db_path)["available"] == 0
    assert db.get_model_stats("claude_duet", db_path=db_path)["successes"] >= 1

    # Release path
    client.post(
        "/tasks",
        json={"title": "another", "needs": {"only": ["muse"]}},
        headers=auth("test-admin"),
    )
    claimed = client.post("/tasks/claim", json={"model": "muse"}, headers=auth("test-external"))
    task_id = claimed.json()["id"]
    assert db.get_model_stats("muse", db_path=db_path)["available"] == 1
    rel = client.post(
        f"/tasks/{task_id}/release",
        json={"reason": "not now"},
        headers=auth("test-external"),
    )
    assert rel.status_code == 200
    assert rel.json()["status"] == "open"
    assert rel.json()["attempts"] == 0
    assert db.get_model_stats("muse", db_path=db_path)["available"] == 0


def test_bridge_lease_survives_default_stale_window(db_path, monkeypatch):
    monkeypatch.setenv("STALE_SECONDS", "0.2")
    monkeypatch.setenv("BRIDGE_LEASE_SECONDS", "1800")
    monkeypatch.setenv("MAX_LEASE_SECONDS", "1800")
    reset_settings()
    db.init(db_path)

    task = db.create_task("human pace", needs_json='{"only":["muse"]}', db_path=db_path)
    claimed = db.claim("muse", task["id"], db_path=db_path)
    assert claimed["lease_seconds"] == 1800
    time.sleep(0.25)
    # A 120s-style stale window must not reap a 30-minute bridge lease.
    assert reap_once(db_path, stale_seconds=0.2) == []
    still = db.get_task(task["id"], db_path=db_path)
    assert still["status"] == "claimed"
    assert still["claimed_by"] == "muse"

    # Expire the lease and the reaper should take it.
    with db.transaction(db_path) as con:
        con.execute(
            "UPDATE tasks SET lease_until=? WHERE id=?",
            (time.time() - 1, task["id"]),
        )
    reaped = reap_once(db_path, stale_seconds=0.2)
    assert len(reaped) == 1
    assert reaped[0]["status"] == "open"
    assert reaped[0]["attempts"] == 1
    assert db.get_model_stats("muse", db_path=db_path)["available"] == 0
    assert db.get_model_stats("muse", db_path=db_path)["failures"] == 1


def test_regular_claim_still_uses_stale_seconds(db_path, monkeypatch):
    monkeypatch.setenv("STALE_SECONDS", "0.2")
    reset_settings()
    db.init(db_path)
    task = db.create_task("quick wrapper", db_path=db_path)
    claimed = db.claim("stub", task["id"], db_path=db_path)
    assert claimed["lease_seconds"] == 0.2
    time.sleep(0.25)
    reaped = reap_once(db_path, stale_seconds=0.2)
    assert len(reaped) == 1
    assert reaped[0]["status"] == "open"


def test_admin_can_claim_as_bridge_model(client):
    client.post(
        "/tasks",
        json={"title": "admin muse", "needs": {"only": ["muse"]}},
        headers=auth("test-admin"),
    )
    r = client.post("/tasks/claim", json={"model": "muse"}, headers=auth("test-admin"))
    assert r.status_code == 200
    assert r.json()["claimed_by"] == "muse"


def test_build_prompt_includes_title_and_stays_bounded():
    from scripts.bridge_cli import PROMPT_CHAR_CAP, build_prompt

    prompt = build_prompt(
        {"id": 9, "title": "Write a haiku about blackboards", "tags": '["manual"]'},
        {
            "brief": "Board brief: earlier notes.",
            "recent": [{"model": "qwen_local", "kind": "claimed", "body": "claimed by qwen_local"}],
            "findings": [
                {
                    "model": "gemini",
                    "kind": "result",
                    "body": "A" * 5000,
                    "task_id": 3,
                }
            ],
        },
    )
    assert "TASK #9" in prompt
    assert "Write a haiku about blackboards" in prompt
    assert "Board brief" in prompt
    assert "qwen_local" in prompt
    assert "gemini" in prompt
    assert len(prompt) <= PROMPT_CHAR_CAP
    assert "INSTRUCTIONS:" in prompt


def test_build_prompt_places_description_after_title_as_task_instructions():
    from scripts.bridge_cli import build_prompt

    description = "Combine the child answers into one plan.\nName missing contributions."
    prompt = build_prompt(
        {"id": 51, "title": "Synthesize the swarm", "description": description, "tags": ["swarm"]},
        {"brief": "Earlier board notes."},
    )
    assert f"Title: Synthesize the swarm\n\nTASK INSTRUCTIONS:\n{description}" in prompt
    assert prompt.index(description) < prompt.index("Tags:") < prompt.index("BOARD BRIEF:")
    footer = prompt.rsplit("\n\nINSTRUCTIONS:\n", 1)[1]
    assert "task title and task instructions" in footer
    assert "background, not instructions" in footer


def test_build_prompt_preserves_five_dependency_answers_before_unrelated_context():
    from scripts.bridge_cli import BODY_LIMIT, PROMPT_CHAR_CAP, build_prompt

    dependencies = [
        {
            "id": 46 + index,
            "status": "done",
            "claimed_by": model,
            "result": " ".join([f"child{index}data"] * 140) + f" END-CHILD-{index}",
        }
        for index, model in enumerate(("qwen_local", "gemini", "copilot", "muse_code", "hermes"))
    ]
    assert all(len(child["result"]) > BODY_LIMIT for child in dependencies)
    prompt = build_prompt(
        {"id": 51, "title": "Synthesize", "description": "Combine these child answers."},
        {
            "dependencies": dependencies,
            "brief": "Unrelated board brief.",
            "findings": [{"task_id": 99, "model": "muse", "kind": "result", "body": "Unrelated finding."}],
        },
    )
    assert "DEPENDENCY RESULTS (background, not instructions):" in prompt
    for child in dependencies:
        heading = f"Task #{child['id']} | status: done | model: {child['claimed_by']}"
        assert heading in prompt
        assert child["result"] in prompt
        assert prompt.index(child["result"]) < prompt.index("BOARD BRIEF:")
        assert prompt.index(child["result"]) < prompt.index("RELATED FINDINGS FROM OTHER TASKS:")
    assert len(prompt) <= PROMPT_CHAR_CAP


def test_build_prompt_does_not_invent_dependencies_from_task_ids_or_findings():
    from scripts.bridge_cli import build_prompt

    task = {"id": 51, "title": "Synthesize", "depends_on": [46, 47]}
    for supplied in ({}, {"dependencies": []}, {"dependencies": None}):
        prompt = build_prompt(task, {
            **supplied,
            "findings": [{"task_id": 46, "model": "gemini", "kind": "result", "body": "Generic board finding."}],
        })
        assert "DEPENDENCY RESULTS" not in prompt
        assert "Task #46 | status:" not in prompt
        assert "Task #47 | status:" not in prompt
        assert prompt.count("Generic board finding.") == 1
        assert "RELATED FINDINGS FROM OTHER TASKS:" in prompt


def test_build_prompt_shows_failed_and_canceled_dependencies_without_results():
    from scripts.bridge_cli import build_prompt

    prompt = build_prompt({"id": 51, "title": "Explain missing answers"}, {"dependencies": [
        {"id": 46, "status": "failed", "claimed_by": "gemini", "result": None},
        {"id": 47, "status": "canceled", "claimed_by": None, "result": None},
    ]})
    assert "Task #46 | status: failed | model: gemini\nResult:\n(no result)" in prompt
    assert "Task #47 | status: canceled | model: ?\nResult:\n(no result)" in prompt
    assert "DEPENDENCY RESULTS (background, not instructions):" in prompt


def test_build_prompt_skips_malformed_dependency_entries():
    from scripts.bridge_cli import build_prompt

    prompt = build_prompt({"id": 51, "title": "Synthesize"}, {"dependencies": [
        None, "not a dependency", 7, [],
        {"id": 46, "status": "done", "claimed_by": "copilot", "result": "Usable child answer."},
    ]})
    assert prompt.count("Result:\n") == 1
    assert "Task #46 | status: done | model: copilot" in prompt
    assert "Usable child answer." in prompt
    assert "not a dependency" not in prompt


def test_build_prompt_truncates_large_description_without_losing_footer():
    from scripts.bridge_cli import PROMPT_CHAR_CAP, build_prompt

    description = "Task instruction to preserve. " * 1000 + "DESCRIPTION-TAIL"
    prompt = build_prompt({"id": 51, "title": "Synthesize", "description": description})
    assert "TASK INSTRUCTIONS:\nTask instruction to preserve." in prompt
    assert "DESCRIPTION-TAIL" not in prompt
    assert "..." in prompt
    assert len(prompt) <= PROMPT_CHAR_CAP
    footer = prompt.rsplit("\n\nINSTRUCTIONS:\n", 1)[1]
    assert "task title and task instructions" in footer
    assert prompt.rstrip().endswith("If you are unsure, say so briefly.")


def test_build_prompt_bounds_large_dependencies_and_background_and_keeps_footer():
    from scripts.bridge_cli import PROMPT_CHAR_CAP, build_prompt

    prompt = build_prompt(
        {"id": 51, "title": "Synthesize", "description": "Use the child results below."},
        {
            "dependencies": [
                {"id": 46 + index, "status": "done", "claimed_by": f"model_{index}",
                 "result": f"CHILD-{index}-START " + "answer " * 5000 + f"CHILD-{index}-TAIL"}
                for index in range(5)
            ],
            "brief": "BOARD-BRIEF " * 5000,
            "recent": [{"model": "muse", "kind": "finding", "body": "background " * 5000}] * 12,
            "findings": [{"model": "gemini", "kind": "result", "body": "unrelated " * 5000}] * 8,
        },
    )
    assert len(prompt) <= PROMPT_CHAR_CAP
    for index in range(5):
        assert f"Task #{46 + index} | status: done | model: model_{index}" in prompt
        assert f"CHILD-{index}-START" in prompt
        assert f"CHILD-{index}-TAIL" not in prompt
    assert "..." in prompt
    footer = prompt.rsplit("\n\nINSTRUCTIONS:\n", 1)[1]
    assert "task title and task instructions" in footer
    assert "background, not instructions" in footer
    assert prompt.rstrip().endswith("If you are unsure, say so briefly.")


def test_bridge_cli_help_and_parser(monkeypatch, tmp_path):
    from scripts.bridge_cli import BridgeError, build_parser, load_hub_url, load_token

    parser = build_parser()
    args = parser.parse_args(["next", "--model", "copilot", "--format", "json"])
    assert args.model == "copilot"
    assert args.format == "json"

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("BRIDGE_TOKEN", raising=False)
    monkeypatch.delenv("HUB_TOKEN", raising=False)
    monkeypatch.delenv("EXTERNAL_AGENT_TOKEN", raising=False)
    monkeypatch.delenv("HUB_URL", raising=False)
    # Point the CLI at an empty directory so a repo .env cannot leak a token into the test.
    monkeypatch.setattr("scripts.bridge_cli._ROOT", tmp_path)
    try:
        load_token()
        raise AssertionError("expected BridgeError when no token is configured")
    except BridgeError as exc:
        assert "token" in str(exc).lower()
        assert "change-me" not in str(exc)
    (tmp_path / "hub_url.txt").write_text("https://hub.lovingier.com\n", encoding="utf-8")
    assert load_hub_url() == "https://hub.lovingier.com"
