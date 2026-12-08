"""Backlog 5: task priority, depends_on, and cancel."""

from __future__ import annotations

import json

from hub import db
from tests.conftest import auth

ADMIN = auth("test-admin")
QWEN = auth("test-qwen")


def _create(client, title, **fields):
    body = {"title": title, "needs": {"only": ["qwen_local"]}, **fields}
    r = client.post("/tasks", json=body, headers=ADMIN)
    assert r.status_code == 200, r.text
    return r.json()["id"]


def _claim(client):
    r = client.post("/tasks/claim", json={"model": "qwen_local"}, headers=QWEN)
    return r.json()["id"] if r.status_code == 200 else None


def _finish(client, task_id):
    assert client.post(f"/tasks/{task_id}/result", json={"result": "ok"}, headers=QWEN).status_code == 200


def test_higher_priority_is_claimed_first_then_oldest(client):
    low = _create(client, "low")
    high = _create(client, "high", priority=5)
    mid = _create(client, "mid", priority=2)
    high_later = _create(client, "high, newer", priority=5)
    assert [_claim(client) for _ in range(5)] == [high, high_later, mid, low, None]


def test_only_admin_sets_priority_and_inputs_are_bounded(client):
    def create(headers, **fields):
        return client.post("/tasks", json={"title": "x", **fields}, headers=headers).status_code

    assert create(QWEN, priority=5) == 403  # a non-admin client can't jump the queue
    assert create(QWEN) == 200
    assert create(ADMIN, priority=101) == 422
    assert create(ADMIN, priority=-101) == 422
    assert create(ADMIN, depends_on=list(range(1, 52))) == 422  # at most 50
    assert create(ADMIN, depends_on=[2**63]) == 422  # past SQLite's integer range


def test_depends_on_blocks_a_claim_until_every_dependency_is_done(client):
    a = _create(client, "a")
    b = _create(client, "b")
    c = _create(client, "c", depends_on=[a, b], priority=9)
    assert _claim(client) == a  # c outranks a but is blocked
    _finish(client, a)
    assert _claim(client) == b  # still blocked on b
    _finish(client, b)
    assert _claim(client) == c
    unknown = client.post("/tasks", json={"title": "x", "depends_on": [9999]}, headers=ADMIN)
    assert unknown.status_code == 422


def test_cancel_takes_open_or_claimed_tasks_only(client, db_path):
    claimed = _create(client, "being worked on")
    assert _claim(client) == claimed
    waiting = _create(client, "waiting")

    def cancel(task_id, headers=ADMIN):
        return client.post(f"/tasks/{task_id}/cancel", headers=headers)

    assert client.post(f"/tasks/{waiting}/cancel").status_code == 401
    assert cancel(waiting, QWEN).status_code == 403
    assert cancel(9999).status_code == 404
    for task_id in (waiting, claimed):
        r = cancel(task_id)
        assert (r.status_code, r.json()["status"]) == (200, "canceled")
    assert _claim(client) is None  # canceled tasks are never claimed
    late = client.post(f"/tasks/{claimed}/result", json={"result": "late"}, headers=QWEN)
    assert late.status_code == 409  # the worker that held it can't finish it now

    done = _create(client, "done")
    assert _claim(client) == done
    _finish(client, done)
    failed = db.create_task("failed", db_path=db_path)
    con = db.connect(db_path)
    con.execute("UPDATE tasks SET status='failed' WHERE id=?", (failed["id"],))
    con.close()
    for task_id in (done, failed["id"], waiting):  # done, failed, already canceled
        assert cancel(task_id).status_code == 409


def test_tasks_and_status_show_the_new_fields(client):
    a = _create(client, "a", priority=3)
    b = _create(client, "b", depends_on=[a])
    assert client.post(f"/tasks/{a}/cancel", headers=ADMIN).status_code == 200
    rows = {t["id"]: t for t in client.get("/tasks", headers=ADMIN).json()["tasks"]}
    assert rows[a]["priority"] == 3
    assert json.loads(rows[b]["depends_on"]) == [a]
    status = client.get("/status", headers=ADMIN).json()
    assert status["tasks"]["canceled"] == 1
    assert status["blocked"] == 0  # a canceled dependency has settled, so b is no longer blocked
