"""Router must actually use task_needs, and failures >= 3 must halve the score."""

from __future__ import annotations

import pytest

from hub import db
from hub.config import MODELS, WEIGHTS
from hub.router import context_fit, route, score_model


def test_weights():
    assert WEIGHTS == {"context": 0.3, "cost": 0.25, "latency": 0.25, "accuracy": 0.2}


def test_route_high_context_uses_window_fit(db_path):
    # With starter stats, grok edges claude on a full-window task: slightly
    # smaller context score, but lower cost and latency. qwen/stub lose because
    # context_fit(0.5 or 0.6, 1.0) is well below grok's 0.9.
    winner, score = route({"context": 1.0}, db_path=db_path)
    assert winner == "grok"
    assert score > 0
    from hub.router import scores_for
    scores = scores_for({"context": 1.0}, db_path=db_path)
    assert scores["grok"] > scores["qwen_local"]
    assert scores["grok"] > scores["stub"]


def test_route_uses_needs_not_a_constant_winner(db_path):
    # Same candidates, different needs => different winner. This is the bug
    # in the v1 skeleton, where route() ignored task_needs.
    pair = ["claude", "qwen_local"]
    high, _ = route({"context": 1.0, "only": pair}, db_path=db_path)
    low, _ = route({"context": 0.2, "only": pair}, db_path=db_path)
    assert high == "claude"
    assert low == "qwen_local"


def test_skips_unavailable_models(db_path):
    db.set_model_available("claude", False, db_path=db_path)
    winner, _ = route({"context": 1.0}, db_path=db_path)
    assert winner != "claude"
    assert winner is not None


def test_failure_penalty_at_three_not_four(db_path):
    stats = MODELS["claude"]
    live = {"failures": 0, "accuracy": stats["accuracy"], "available": 1}
    needs = {"context": 1.0}
    base = score_model(stats, needs, live)

    live2 = dict(live, failures=2)
    assert score_model(stats, needs, live2) == base

    live3 = dict(live, failures=3)
    assert score_model(stats, needs, live3) == pytest.approx(base * 0.5)

    live4 = dict(live, failures=4)
    assert score_model(stats, needs, live4) == pytest.approx(base * 0.5)


def test_failure_penalty_changes_route(db_path):
    # Seed 3 failures on claude; a high-context task should go elsewhere.
    with db.transaction(db_path) as con:
        con.execute("UPDATE model_stats SET failures=3 WHERE model='claude'")
    winner, _ = route({"context": 1.0}, db_path=db_path)
    assert winner != "claude"


def test_context_fit():
    assert context_fit(0.5, 0.0) == 1.0
    assert context_fit(1.0, 1.0) == 1.0
    assert context_fit(0.5, 1.0) == 0.5
    assert context_fit(1.0, 0.2) == 1.0


def test_stub_off_by_default_so_qwen_gets_work(db_path, monkeypatch):
    # The stub is a test double with no wrapper running in production. If it is
    # on by default it outscores qwen_local and tasks sit open forever.
    monkeypatch.delenv("STUB_ENABLED")
    monkeypatch.setenv("ZERO_SPEND", "true")
    from hub.config import reset_settings

    reset_settings()
    db.init(db_path)
    winner, _ = route({}, db_path=db_path)
    assert winner == "qwen_local"


def test_normal_task_goes_to_qwen_not_stub_when_both_available(db_path, monkeypatch):
    # Even switched on, the stub is a test model: a real model must get the work.
    monkeypatch.setenv("STUB_ENABLED", "true")
    monkeypatch.setenv("ZERO_SPEND", "true")
    from hub.config import reset_settings
    from hub.router import scores_for

    reset_settings()
    db.init(db_path)
    scores = scores_for({}, db_path=db_path)
    assert scores["stub"] > scores["qwen_local"]  # raw score still favours the stub
    winner, _ = route({}, db_path=db_path)
    assert winner == "qwen_local"


def test_stub_still_wins_when_no_real_model_is_available(db_path, monkeypatch):
    monkeypatch.setenv("ZERO_SPEND", "true")  # paid models out; tests have no Gemini key
    from hub.config import reset_settings

    reset_settings()
    db.init(db_path)
    db.set_model_available("qwen_local", False, db_path=db_path)
    winner, _ = route({}, db_path=db_path)
    assert winner == "stub"
