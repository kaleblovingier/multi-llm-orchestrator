"""Shared fixtures: temp DB, isolated settings, FastAPI test client."""

from __future__ import annotations

import os

import pytest
from fastapi.testclient import TestClient

# Point the hub at a throwaway DB and known tokens before hub modules cache settings.
os.environ.setdefault("HUB_CLIENTS", "admin:test-admin,grokbot:test-grokbot,qwen_local:test-qwen,stub:test-stub,external_agent:test-external")
os.environ.setdefault("STUB_ENABLED", "true")
os.environ.setdefault("STALE_SECONDS", "120")
os.environ.setdefault("REAPER_INTERVAL", "15")
os.environ.setdefault("MAX_ATTEMPTS", "3")
os.environ.setdefault("RATE_LIMIT_PER_MINUTE", "10000")
os.environ.setdefault("TOKEN_RATE_LIMIT_PER_MINUTE", "10000")
os.environ.setdefault("SETTINGS_RELOAD_SECONDS", "0")
# Tests must never make paid or live Gemini calls, even if a key is present on the box.
os.environ["XAI_API_KEY"] = ""
os.environ["GEMINI_API_KEY"] = ""
# Existing router/spend tests expect paid models to be eligible unless a test says otherwise.
os.environ["ZERO_SPEND"] = "false"
# Pin test caps before hub.config loads the real .env, whose caps of 0 would lock paid models.
for _cap in ("SPEND_CAP_XAI_USD", "SPEND_CAP_ANTHROPIC_USD", "SPEND_CAP_GROKBOT_CALLS"):
    os.environ[_cap] = "1000"
os.environ.setdefault("SUMMARIZER", "qwen_local")


@pytest.fixture
def db_path(tmp_path, monkeypatch):
    path = str(tmp_path / "blackboard.db")
    monkeypatch.setenv("DB_PATH", path)
    monkeypatch.setenv(
        "HUB_CLIENTS",
        "admin:test-admin,grokbot:test-grokbot,qwen_local:test-qwen,stub:test-stub,external_agent:test-external",
    )
    monkeypatch.setenv("STUB_ENABLED", "true")
    monkeypatch.setenv("MAX_ATTEMPTS", "3")
    monkeypatch.setenv("RATE_LIMIT_PER_MINUTE", "10000")
    monkeypatch.setenv("TOKEN_RATE_LIMIT_PER_MINUTE", "10000")
    monkeypatch.setenv("SETTINGS_RELOAD_SECONDS", "0")
    monkeypatch.setenv("XAI_API_KEY", "")
    monkeypatch.setenv("GEMINI_API_KEY", "")
    monkeypatch.setenv("ZERO_SPEND", "false")
    monkeypatch.setenv("SUMMARIZER", "qwen_local")
    from hub.config import reset_settings
    from hub.spend import reset_rate_limit
    from hub.auth import reset_token_rate_limit

    reset_settings()
    reset_rate_limit()
    reset_token_rate_limit()
    from hub import db

    db.init(path)
    yield path
    reset_settings()
    reset_rate_limit()
    reset_token_rate_limit()


@pytest.fixture
def client(db_path, monkeypatch):
    # Don't let the test client's lifespan start a long-lived reaper against a live clock
    # unless a test wants it. We still start it; tests that need a short timeout set env
    # and call reap_once themselves.
    from hub.main import app

    with TestClient(app) as tc:
        yield tc


def auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}
