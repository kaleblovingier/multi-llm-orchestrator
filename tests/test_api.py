from tests.conftest import auth


def test_health_and_auth(client):
    assert client.get("/health").status_code == 200
    assert client.post("/tasks", json={"title": "x"}).status_code == 401
    r = client.post("/tasks", json={"title": "x", "needs": {"context": 0.2}}, headers=auth("test-admin"))
    assert r.status_code == 200
    assert r.json()["status"] == "open"


def test_claim_returns_204_when_none_or_not_best(client):
    # No open tasks: 204
    r = client.post("/tasks/claim", json={"model": "stub"}, headers=auth("test-stub"))
    assert r.status_code == 204
    # A high-context task is scored to claude, so stub should get 204.
    created = client.post(
        "/tasks",
        json={"title": "needs a large window", "needs": {"context": 1.0}},
        headers=auth("test-admin"),
    )
    assert created.status_code == 200
    r = client.post("/tasks/claim", json={"model": "stub"}, headers=auth("test-stub"))
    assert r.status_code == 204
    # Wrong token for a model is 403.
    r = client.post("/tasks/claim", json={"model": "claude"}, headers=auth("test-stub"))
    assert r.status_code == 403


def test_per_token_rate_limit(client, db_path, monkeypatch):
    monkeypatch.setenv("TOKEN_RATE_LIMIT_PER_MINUTE", "2")
    from hub.config import reset_settings
    from hub.auth import reset_token_rate_limit

    reset_settings()
    reset_token_rate_limit()
    headers = auth("test-admin")
    assert client.post("/tasks", json={"title": "a"}, headers=headers).status_code == 200
    assert client.post("/tasks", json={"title": "b"}, headers=headers).status_code == 200
    r = client.post("/tasks", json={"title": "c"}, headers=headers)
    assert r.status_code == 429
    # Health stays open and unauthenticated POSTs are still 401, not 429.
    assert client.get("/health").status_code == 200
    assert client.post("/tasks", json={"title": "no token"}).status_code == 401
    reset_token_rate_limit()
