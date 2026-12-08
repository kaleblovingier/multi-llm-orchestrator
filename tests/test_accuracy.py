"""Accuracy feedback: outcome rows, the feedback endpoint, and the blended
accuracy the router uses (backlog 1)."""

from __future__ import annotations

import sqlite3

import pytest

from hub import db
from hub.config import reset_settings
from hub.router import model_accuracy, pick_task_for_model, route
from tests.conftest import auth

CLOSE_RACE = {"only": ["grok", "grokbot"]}  # 0.871 vs 0.861 on static accuracy alone


def _seed(db_path, model, tag, success, n):
    con = db.connect(db_path)
    con.executemany(
        "INSERT INTO model_outcomes (task_id, model, tag, success, created_at) VALUES (0, ?, ?, ?, 0)",
        [(model, tag, success)] * n,
    )
    con.close()


def _outcomes(db_path):
    con = db.connect(db_path)
    rows = con.execute("SELECT task_id, model, tag, success FROM model_outcomes ORDER BY id").fetchall()
    con.close()
    return [tuple(r) for r in rows]


def _row(tag, samples, successes, rated=0, rating_sum=None, model="m"):
    return {"model": model, "tag": tag, "samples": samples, "successes": successes,
            "rated": rated, "rating_sum": rating_sum}


def test_migration_adds_model_outcomes_to_an_old_db(tmp_path, monkeypatch):
    path = str(tmp_path / "old.db")
    monkeypatch.setenv("DB_PATH", path)
    reset_settings()
    con = sqlite3.connect(path)
    con.execute(
        "CREATE TABLE tasks (id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT, tags TEXT, needs_json TEXT,"
        " status TEXT, claimed_by TEXT, claimed_at REAL, updated_at REAL, attempts INTEGER DEFAULT 0, result TEXT)"
    )
    con.execute("INSERT INTO tasks (title, status) VALUES ('old', 'done')")
    con.commit()
    con.close()
    db.init(path)
    con = sqlite3.connect(path)
    cols = {row[1] for row in con.execute("PRAGMA table_info(model_outcomes)")}
    old = con.execute("SELECT title, status FROM tasks").fetchall()
    con.close()
    assert cols == {"id", "task_id", "model", "tag", "success", "rating", "note", "created_at"}
    assert old == [("old", "done")]


def test_finished_tasks_record_one_outcome_each(db_path):
    done = db.create_task("tagged", tags='["code", "review"]', created_by="admin", db_path=db_path)
    db.claim("qwen_local", done["id"], db_path=db_path)
    db.complete_task(done["id"], "ok", model="qwen_local", db_path=db_path)

    failed = db.create_task("untagged", created_by="admin", db_path=db_path)  # MAX_ATTEMPTS=3: two reopens, then failed
    for _ in range(3):
        db.claim("qwen_local", failed["id"], db_path=db_path)
        db.fail_task(failed["id"], model="qwen_local", db_path=db_path)

    stale = db.create_task("stale", tags="ops", created_by="admin", db_path=db_path)
    for _ in range(3):
        db.claim("grokbot", stale["id"], db_path=db_path)
        db.reap_task(stale["id"], db_path=db_path)

    # Only admin-created tasks count, so a client can't score its own model with tasks it made.
    own = db.create_task("self-scored", needs_json='{"only": ["grokbot"]}', created_by="grokbot", db_path=db_path)
    db.claim("grokbot", own["id"], db_path=db_path)
    db.complete_task(own["id"], "ok", model="grokbot", db_path=db_path)

    assert _outcomes(db_path) == [
        (done["id"], "qwen_local", "code", 1),
        (failed["id"], "qwen_local", "general", 0),
        (stale["id"], "grokbot", "ops", 0),
    ]


def test_feedback_endpoint(client, db_path):
    admin = auth("test-admin")
    body = {"title": "2+2", "tags": ["math"], "needs": {"only": ["qwen_local"]}}
    task = client.post("/tasks", json=body, headers=admin).json()
    url = f"/tasks/{task['id']}/feedback"
    assert client.post(url, json={"rating": 5}).status_code == 401
    assert client.post(url, json={"rating": 5}, headers=auth("test-qwen")).status_code == 403
    assert client.post("/tasks/9999/feedback", json={"rating": 5}, headers=admin).status_code == 404
    assert client.post(url, json={"rating": 5}, headers=admin).status_code == 409  # still open

    claimed = client.post("/tasks/claim", json={"model": "qwen_local"}, headers=auth("test-qwen")).json()
    client.post(f"/tasks/{claimed['id']}/result", json={"result": "4"}, headers=auth("test-qwen"))
    for bad in (0, 6):
        assert client.post(url, json={"rating": bad}, headers=admin).status_code == 422
    r = client.post(url, json={"rating": 4, "note": "right"}, headers=admin)
    assert r.status_code == 200
    out = r.json()
    assert (out["model"], out["tag"], out["success"], out["rating"], out["note"]) == ("qwen_local", "math", 1, 4, "right")

    acc = client.get("/status", headers=admin).json()["models"]["qwen_local"]["accuracy"]
    effective = 0.95 * 0.65 + 0.05 * (0.7 * 1.0 + 0.3 * (4 - 1) / 4)  # 1 sample: w = 1/20
    assert acc == {"samples": 1, "success_rate": 1.0, "avg_rating": 4.0, "effective": pytest.approx(effective)}
    assert client.get("/dashboard/data", headers=admin).json()["models"]["qwen_local"]["accuracy"] == acc

    # A task that finished before outcomes were recorded has nothing to rate.
    legacy = db.create_task("finished before outcomes", db_path=db_path)
    con = db.connect(db_path)
    con.execute("UPDATE tasks SET status='done' WHERE id=?", (legacy["id"],))
    con.close()
    assert client.post(f"/tasks/{legacy['id']}/feedback", json={"rating": 3}, headers=admin).status_code == 409


def test_blend_math():
    assert model_accuracy("m", 0.8, [_row("general", 7, 7, model="other")]) == {
        "samples": 0, "success_rate": 0.0, "avg_rating": None, "effective": 0.8,
    }
    # 10 samples, half succeeded, rated 5 and 1: observed = 0.7*0.5 + 0.3*(3-1)/4 = 0.5, weight 0.5.
    assert model_accuracy("m", 0.8, [_row("general", 10, 5, 2, 6)])["effective"] == pytest.approx(0.65)
    # At 20+ samples the static value no longer counts; unrated uses the success rate twice.
    assert model_accuracy("m", 0.8, [_row("general", 40, 40)])["effective"] == pytest.approx(1.0)
    # A tag with 5+ samples is used on its own; a thinner tag falls back to the whole model.
    rows = [_row("code", 5, 0), _row("chat", 15, 15), _row("misc", 4, 4)]
    assert model_accuracy("m", 0.8, rows, tag="code")["effective"] == pytest.approx(0.75 * 0.8)
    assert model_accuracy("m", 0.8, rows, tag="chat")["samples"] == 15
    assert model_accuracy("m", 0.8, rows, tag="misc")["samples"] == 24


def test_bad_outcomes_lose_a_close_race(db_path):
    assert route(CLOSE_RACE, db_path=db_path)[0] == "grok"
    _seed(db_path, "grok", "general", 0, 10)
    assert route(CLOSE_RACE, db_path=db_path)[0] == "grokbot"


def test_per_tag_stats_take_over_at_5_samples(db_path):
    _seed(db_path, "grok", "code", 0, 5)
    _seed(db_path, "grok", "chat", 1, 45)
    assert route(CLOSE_RACE, db_path=db_path, tag="code")[0] == "grokbot"  # bad at code
    assert route(CLOSE_RACE, db_path=db_path, tag="docs")[0] == "grok"  # fine overall: 45/50
    task = db.create_task("refactor", tags='["code"]', needs_json='{"only": ["grok", "grokbot"]}', db_path=db_path)
    assert pick_task_for_model("grok", db_path=db_path) is None
    assert pick_task_for_model("grokbot", db_path=db_path)["id"] == task["id"]
