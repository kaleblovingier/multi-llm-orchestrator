"""Atomic claim under concurrent threads."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed

from hub import db


def test_atomic_claim_under_concurrency(db_path):
    task = db.create_task("only one winner", needs_json='{"context": 0.5}', db_path=db_path)
    task_id = task["id"]
    n = 16

    def attempt(_i: int):
        return db.claim("stub", task_id, db_path=db_path)

    results = []
    with ThreadPoolExecutor(max_workers=n) as pool:
        futs = [pool.submit(attempt, i) for i in range(n)]
        for fut in as_completed(futs):
            results.append(fut.result())

    wins = [r for r in results if r is not None]
    assert len(wins) == 1, f"expected exactly one successful claim, got {len(wins)}"
    assert wins[0]["status"] == "claimed"
    assert wins[0]["claimed_by"] == "stub"
    assert wins[0]["attempts"] == 0

    latest = db.get_task(task_id, db_path=db_path)
    assert latest["status"] == "claimed"
    assert latest["claimed_by"] == "stub"
    assert latest["attempts"] == 0


def test_second_claim_on_same_task_fails(db_path):
    task = db.create_task("serial", db_path=db_path)
    first = db.claim("stub", task["id"], db_path=db_path)
    second = db.claim("qwen_local", task["id"], db_path=db_path)
    assert first is not None
    assert second is None


def test_attempts_count_only_failures_and_timeouts(db_path):
    task = db.create_task("retry policy", db_path=db_path)
    claimed = db.claim("stub", task["id"], db_path=db_path)
    assert claimed["attempts"] == 0
    released = db.release_claim(task["id"], model="stub", reason="503", db_path=db_path)
    assert released["status"] == "open"
    assert released["attempts"] == 0
    claimed = db.claim("stub", task["id"], db_path=db_path)
    failed = db.fail_task(task["id"], model="stub", db_path=db_path)
    assert failed["attempts"] == 1
    assert failed["status"] == "open"
