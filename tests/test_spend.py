"""Spend cap refusal, 80% alert, and over-cap models skipped by the router."""

from __future__ import annotations

import pytest

from hub import db
from hub.router import route
from hub.spend import BudgetExceeded, check_budget, provider_over_cap, record_actual, reset_rate_limit


def test_spend_cap_refusal(db_path, monkeypatch):
    monkeypatch.setenv("SPEND_CAP_GROKBOT_CALLS", "2")
    from hub.config import reset_settings

    reset_settings()
    db.init(db_path)

    check_budget("grokbot", "calls", 1.0, db_path=db_path)
    record_actual("grokbot", "calls", 1.0, db_path=db_path, model="grokbot")
    record_actual("grokbot", "calls", 1.0, db_path=db_path, model="grokbot")

    with pytest.raises(BudgetExceeded):
        check_budget("grokbot", "calls", 1.0, db_path=db_path)

    assert provider_over_cap("grokbot", db_path=db_path)


def test_over_cap_skipped_by_router(db_path, monkeypatch):
    monkeypatch.setenv("SPEND_CAP_GROKBOT_CALLS", "1")
    from hub.config import reset_settings

    reset_settings()
    db.init(db_path)
    record_actual("grokbot", "calls", 1.0, db_path=db_path, model="grokbot")
    assert provider_over_cap("grokbot", db_path=db_path)
    winner, _ = route({"context": 0.5}, db_path=db_path)
    assert winner != "grokbot"


def test_local_qwen_has_no_cap(db_path, monkeypatch):
    monkeypatch.setenv("SPEND_CAP_GROKBOT_CALLS", "1")
    from hub.config import reset_settings

    reset_settings()
    # Even a huge "estimate" is fine for local / qwen.
    out = check_budget("local", "none", 999, db_path=db_path)
    assert out["ok"] is True
    assert not provider_over_cap("local", db_path=db_path)


def test_eighty_percent_alert(db_path, monkeypatch):
    monkeypatch.setenv("SPEND_CAP_GROKBOT_CALLS", "10")
    from hub.config import reset_settings

    reset_settings()
    db.init(db_path)
    out = record_actual("grokbot", "calls", 8.0, db_path=db_path, task_id=0, model="grokbot")
    assert out["alert"] is True
    # Second record in the same month should not emit another alert.
    out2 = record_actual("grokbot", "calls", 0.5, db_path=db_path, task_id=0, model="grokbot")
    assert out2["alert"] is False
    con = db.connect(db_path)
    try:
        rows = con.execute("SELECT * FROM events WHERE kind='spend_alert'").fetchall()
        assert len(rows) == 1
    finally:
        con.close()


def test_rate_limit(db_path, monkeypatch):
    monkeypatch.setenv("RATE_LIMIT_PER_MINUTE", "2")
    from hub.config import reset_settings
    from hub.spend import RateLimited, check_rate_limit

    reset_settings()
    reset_rate_limit()
    check_rate_limit()
    check_rate_limit()
    with pytest.raises(RateLimited):
        check_rate_limit()
    reset_rate_limit()


def test_zero_spend_defaults_paid_cap_zero(db_path, monkeypatch):
    """Until caps are set, paid providers cannot spend and are not routed."""
    monkeypatch.setenv("ZERO_SPEND", "true")
    for key in (
        "SPEND_CAP_XAI_USD",
        "SPEND_CAP_ANTHROPIC_USD",
        "SPEND_CAP_GOOGLE_USD",
        "SPEND_CAP_GROKBOT_CALLS",
        "SPEND_CAP_CLAUDE_DUET_CALLS",
        "SPEND_CAP_MUSE_CALLS",
        "SPEND_CAP_COPILOT_CALLS",
    ):
        monkeypatch.delenv(key, raising=False)
    from hub.config import reset_settings

    reset_settings()
    db.init(db_path)
    from hub.config import get_settings

    settings = get_settings()
    assert settings.zero_spend is True
    assert settings.cap_for("xai") == 0
    assert settings.cap_for("grokbot") == 0
    with pytest.raises(BudgetExceeded):
        check_budget("grokbot", "calls", 1.0, db_path=db_path)
    assert provider_over_cap("grokbot", db_path=db_path)
    assert provider_over_cap("xai", db_path=db_path)
    winner, _ = route({"context": 1.0}, db_path=db_path)
    assert winner in {"stub", "qwen_local"}
    assert db.get_model_stats("grok", db_path=db_path)["available"] == 0
    assert db.get_model_stats("grokbot", db_path=db_path)["available"] == 0
    assert db.get_model_stats("stub", db_path=db_path)["available"] == 1


def test_raised_cap_takes_effect_this_month(db_path, monkeypatch):
    # Zero-spend stores this month's cap as 0. Raising the cap later must take
    # effect now, not next month.
    monkeypatch.setenv("ZERO_SPEND", "true")
    monkeypatch.delenv("SPEND_CAP_GROKBOT_CALLS")
    from hub.config import reset_settings

    reset_settings()
    db.init(db_path)
    assert provider_over_cap("grokbot", db_path=db_path)

    monkeypatch.setenv("ZERO_SPEND", "false")
    monkeypatch.setenv("SPEND_CAP_GROKBOT_CALLS", "5")
    reset_settings()
    winner, _ = route({"only": "grokbot"}, db_path=db_path)
    assert winner == "grokbot"
    check_budget("grokbot", "calls", 1.0, db_path=db_path)


def test_raised_daily_cap_takes_effect_today(db_path, monkeypatch):
    from hub.config import reset_settings
    from hub.spend import daily_over_cap, record_daily_actual

    monkeypatch.setenv("GEMINI_DAILY_CALL_CAP", "1")
    reset_settings()
    record_daily_actual("google", 1.0, db_path=db_path)
    assert daily_over_cap("google", db_path=db_path)

    monkeypatch.setenv("GEMINI_DAILY_CALL_CAP", "5")
    reset_settings()
    assert not daily_over_cap("google", db_path=db_path)


def test_blank_cap_blocks_spend_with_zero_spend_off(db_path, monkeypatch):
    # A missing cap must fail closed: no cap set means no spend, not unlimited.
    monkeypatch.setenv("ZERO_SPEND", "false")
    monkeypatch.delenv("SPEND_CAP_GROKBOT_CALLS")
    from hub.config import reset_settings

    reset_settings()
    db.init(db_path)
    with pytest.raises(BudgetExceeded):
        check_budget("grokbot", "calls", 1.0, db_path=db_path)
    assert provider_over_cap("grokbot", db_path=db_path)


def test_blank_usd_price_refuses_instead_of_estimating_zero(db_path, monkeypatch):
    monkeypatch.delenv("PRICE_ANTHROPIC_USD_PER_MTOK", raising=False)
    from hub.spend import estimate_cost

    with pytest.raises(BudgetExceeded):
        estimate_cost("anthropic", "usd", tokens=1000)
