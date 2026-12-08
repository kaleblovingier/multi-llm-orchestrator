"""GET /status says why a model is unavailable, from its provider's latest provider_unavailable event."""

from __future__ import annotations

from hub import db
from hub.spend import mark_provider_available, mark_provider_unavailable
from tests.conftest import auth


def _models(client):
    r = client.get("/status", headers=auth("test-admin"))
    assert r.status_code == 200, r.text
    return r.json()["models"]


def test_status_gives_the_reason_only_while_the_provider_is_blocked(client, db_path):
    mark_provider_unavailable("anthropic", "Anthropic 403: credit balance too low", db_path=db_path)
    models = _models(client)
    assert (models["claude"]["available"], models["claude"]["unavailable_reason"]) == (
        0,
        "Anthropic 403: credit balance too low",
    )
    assert models["grok"]["unavailable_reason"] is None  # available

    mark_provider_available("anthropic", db_path=db_path)
    models = _models(client)
    assert (models["claude"]["available"], models["claude"]["unavailable_reason"]) == (1, None)


def test_a_cleared_reason_is_not_shown_for_a_model_down_for_another_reason(client, db_path):
    mark_provider_unavailable("local", "old outage", db_path=db_path)
    mark_provider_available("local", db_path=db_path)
    db.set_model_available("qwen_local", False, db_path=db_path)  # down, but not by a provider block
    qwen = _models(client)["qwen_local"]
    assert (qwen["available"], qwen["unavailable_reason"]) == (0, None)


def test_an_available_model_has_no_reason_even_if_its_provider_was_blocked(client, db_path):
    mark_provider_unavailable("local", "probe", db_path=db_path)
    db.set_model_available("qwen_local", True, db_path=db_path)  # back up without a provider_available event
    qwen = _models(client)["qwen_local"]
    assert (qwen["available"], qwen["unavailable_reason"]) == (1, None)
