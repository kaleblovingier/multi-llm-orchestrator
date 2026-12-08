"""Adding GEMINI_API_KEY to .env should enable Gemini without a hub restart."""

from __future__ import annotations

from pathlib import Path

from hub import db
from hub.config import apply_dotenv, refresh_settings, reset_settings
from hub.router import route


def test_refresh_settings_enables_gemini_when_key_added(db_path, tmp_path, monkeypatch):
    # Treat no keys as process-protected so the test .env can set GEMINI_API_KEY.
    env = tmp_path / ".env"
    env.write_text("ZERO_SPEND=true\nSTUB_ENABLED=true\n", encoding="utf-8")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    apply_dotenv(env, protect_keys=set())
    reset_settings()
    db.init(db_path)

    from hub.config import get_settings

    assert "gemini" not in get_settings().enabled_models()

    env.write_text(
        "ZERO_SPEND=true\nSTUB_ENABLED=true\nGEMINI_API_KEY=test-key-not-real\n",
        encoding="utf-8",
    )
    changed = refresh_settings(env, protect_keys=set())
    assert changed is True
    # refresh_settings calls db.init() against the default DB_PATH; point it
    # at the fixture db by initializing again after settings change.
    db.init(db_path)
    from hub.spend import restore_availability_for_new_month

    restore_availability_for_new_month(db_path)

    settings = get_settings()
    assert "gemini" in settings.enabled_models()
    assert db.get_model_stats("gemini", db_path=db_path)["available"] == 1
    winner, _ = route({"context": 0.9}, db_path=db_path)
    assert winner == "gemini"
