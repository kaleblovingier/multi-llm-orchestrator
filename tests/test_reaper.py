"""Reaper marks stale claimed tasks open again (or failed at max attempts)."""

from __future__ import annotations

import time

from hub import db
from hub.reaper import reap_once


def test_reaper_stale_reopens(db_path, monkeypatch):
    monkeypatch.setenv("STALE_SECONDS", "0.2")
    monkeypatch.setenv("MAX_ATTEMPTS", "3")
    from hub.config import reset_settings

    reset_settings()
    db.init(db_path)

    task = db.create_task("reap me", db_path=db_path)
    claimed = db.claim("stub", task["id"], db_path=db_path)
    assert claimed["status"] == "claimed"

    # Not stale yet.
    assert reap_once(db_path, stale_seconds=0.2) == []
    still = db.get_task(task["id"], db_path=db_path)
    assert still["status"] == "claimed"

    time.sleep(0.25)
    reaped = reap_once(db_path, stale_seconds=0.2)
    assert len(reaped) == 1
    assert reaped[0]["status"] == "open"
    assert reaped[0]["claimed_by"] is None
    assert reaped[0]["attempts"] == 1

    stats = db.get_model_stats("stub", db_path=db_path)
    assert stats["failures"] == 1

    # Reassignment: a different model can claim the reopened task.
    again = db.claim("qwen_local", task["id"], db_path=db_path)
    assert again is not None
    assert again["claimed_by"] == "qwen_local"
    assert again["attempts"] == 1


def test_reaper_fails_at_max_attempts(db_path, monkeypatch):
    monkeypatch.setenv("STALE_SECONDS", "0.05")
    monkeypatch.setenv("MAX_ATTEMPTS", "3")
    from hub.config import reset_settings

    reset_settings()
    db.init(db_path)

    task = db.create_task("exhaust", db_path=db_path)
    for who in ("stub", "qwen_local", "grokbot"):
        claimed = db.claim(who, task["id"], db_path=db_path)
        assert claimed is not None
        time.sleep(0.06)
        reaped = reap_once(db_path, stale_seconds=0.05)
        assert len(reaped) == 1
        last = reaped[0]

    assert last["status"] == "failed"
    assert last["attempts"] == 3
    # Cannot be claimed again.
    assert db.claim("stub", task["id"], db_path=db_path) is None


def test_heartbeat_prevents_reap(db_path, monkeypatch):
    monkeypatch.setenv("STALE_SECONDS", "0.2")
    from hub.config import reset_settings

    reset_settings()
    db.init(db_path)
    task = db.create_task("keep alive", db_path=db_path)
    db.claim("stub", task["id"], db_path=db_path)
    time.sleep(0.12)
    assert db.heartbeat(task["id"], model="stub", db_path=db_path)
    time.sleep(0.12)
    # From the last heartbeat, 0.12s < 0.2s stale window.
    assert reap_once(db_path, stale_seconds=0.2) == []
    assert db.get_task(task["id"], db_path=db_path)["status"] == "claimed"
