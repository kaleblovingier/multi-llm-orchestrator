from scripts.status import format_status, _classify


def test_classify_wrapper_command_lines():
    assert _classify("python -m uvicorn hub.main:app --host 127.0.0.1", "python") == "hub"
    assert _classify(r"C:\py.exe client\qwen_client.py", "python") == "qwen"
    assert _classify("python -m wrappers.gemini", "python") == "gemini"
    assert _classify("cloudflared tunnel --url http://127.0.0.1:8000", "cloudflared") == "cloudflared"
    assert _classify("python scripts\\watch_tunnel_url.py", "python") == "tunnel-url-watch"
    assert _classify(
        r"powershell -NoProfile -File C:\repo\scripts\watchdog.ps1",
        "powershell",
    ) == "watchdog"


def test_format_status_contains_sections_and_no_secrets(db_path, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    # Point status helper at the test db via env; it also looks at repo .env.
    from hub import db

    db.create_task("status sample", db_path=db_path)
    text = format_status()
    assert "health:" in text
    assert "tunnel:" in text
    assert "wrappers:" in text
    assert "models:" in text
    assert "last 5 tasks:" in text
    assert "test-admin" not in text
    assert "GEMINI_API_KEY" not in text
    assert "Bearer" not in text


def test_status_has_queue_and_probe_lines(db_path, monkeypatch, tmp_path):
    from hub import db
    import scripts.status as st

    db.create_task("queued one", db_path=db_path)
    monkeypatch.setattr(st, "_get", lambda url, timeout=5.0: (False, "URLError"))
    text = st.format_status()
    assert "queue: open=1" in text
    assert "ollama: DOWN (URLError)" in text
    assert "public /health:" in text
    assert "gemini key:" in text


def test_format_task_shows_full_result(db_path):
    from hub import db
    import scripts.status as st

    t = db.create_task("full result please", db_path=db_path)
    tid = t["id"] if isinstance(t, dict) else t
    text = st.format_task(int(tid))
    assert "full result please" in text
    assert "status=open" in text
    assert "not found" in st.format_task(99999)


def test_admin_token_reads_env_and_never_leaks(monkeypatch):
    import scripts.status as st

    assert st._admin_token() == "test-admin"
    monkeypatch.setenv("HUB_CLIENTS", "stub:only-stub")
    assert st._admin_token() == ""


def test_format_status_uses_hub_api_without_db_access(client, db_path, monkeypatch, tmp_path):
    from hub import db
    import scripts.status as st
    from tests.conftest import auth

    t = db.create_task("api status task", db_path=db_path)
    assert db.claim("stub", t["id"], db_path=db_path) is not None
    assert db.complete_task(t["id"], "api-result-ok", model="stub", db_path=db_path) is not None

    def fake_api_get(path: str, timeout: float = 3.0):
        resp = client.get(path, headers=auth("test-admin"))
        return resp.status_code, resp.json()

    # Point DB_PATH to a non-existent file so SQLite cannot supply these values.
    monkeypatch.setenv("DB_PATH", str(tmp_path / "missing.db"))
    monkeypatch.setattr(st, "_hub_api_get", fake_api_get)
    monkeypatch.setattr(st, "_health", lambda: '{"status":"ok"}')
    monkeypatch.setattr(st, "_get", lambda url, timeout=5.0: (False, "URLError"))

    text = st.format_status()
    assert "queue: open=0 claimed=0 done=1 failed=0" in text
    assert "stub: available=1 failures=0" in text
    assert f"#{t['id']} done claimed_by=stub result=api-result-ok" in text
    assert "test-admin" not in text
    assert "Bearer" not in text


def test_format_status_falls_back_to_db_when_hub_down(db_path, monkeypatch):
    from hub import db
    import scripts.status as st

    t = db.create_task("fallback task", db_path=db_path)
    monkeypatch.setattr(st, "_hub_api_get", lambda path, timeout=3.0: (None, None))
    monkeypatch.setattr(st, "_health", lambda: "unreachable (URLError)")
    monkeypatch.setattr(st, "_get", lambda url, timeout=5.0: (False, "URLError"))

    text = st.format_status()
    assert "queue: open=1 claimed=0 done=0 failed=0" in text
    assert f"#{t['id']} open claimed_by=- result=-" in text


def test_format_task_uses_hub_api_and_handles_404_and_fallback(client, db_path, monkeypatch, tmp_path):
    from hub import db
    import scripts.status as st
    from tests.conftest import auth

    t = db.create_task("api single task", db_path=db_path)
    tid = int(t["id"])
    assert db.claim("stub", tid, db_path=db_path) is not None
    assert db.complete_task(tid, "single-output", model="stub", db_path=db_path) is not None

    def fake_api_get(path: str, timeout: float = 3.0):
        resp = client.get(path, headers=auth("test-admin"))
        return resp.status_code, resp.json()

    monkeypatch.setenv("DB_PATH", str(tmp_path / "missing.db"))
    monkeypatch.setattr(st, "_hub_api_get", fake_api_get)

    text = st.format_task(tid)
    assert f"task #{tid}  status=done  claimed_by=stub" in text
    assert "title: api single task" in text
    assert "single-output" in text
    assert st.format_task(99999) == "task #99999 not found\n"

    # Older hub without GET /tasks/{id} or downed hub falls back to local DB.
    monkeypatch.setenv("DB_PATH", db_path)
    monkeypatch.setattr(st, "_hub_api_get", lambda path, timeout=3.0: (404, {"detail": "Not Found"}))
    assert "single-output" in st.format_task(tid)

    monkeypatch.setattr(st, "_hub_api_get", lambda path, timeout=3.0: (None, None))
    assert "single-output" in st.format_task(tid)


def test_format_status_shows_accuracy_columns_and_na_fallbacks(db_path, monkeypatch):
    import scripts.status as st

    def fake_api_get(path: str, timeout: float = 3.0):
        if path == "/status":
            return 200, {
                "tasks": {"open": 0, "claimed": 0, "done": 1, "failed": 0},
                "models": {
                    "gemini": {
                        "available": 1,
                        "failures": 0,
                        "accuracy": {
                            "samples": 10,
                            "success_rate": 0.8,
                            "avg_rating": 4.5,
                            "effective": 0.78,
                        },
                    },
                    "qwen_local": {
                        "available": 1,
                        "failures": 0,
                        "accuracy": {
                            "samples": 3,
                            "success_rate": 1.0,
                            "avg_rating": None,
                            "effective": 0.71,
                        },
                    },
                    "stub": {
                        "available": 1,
                        "failures": 0,
                        "accuracy": 0.65,
                    },
                    "muse": {
                        "available": 0,
                        "failures": 0,
                    },
                },
            }
        if path.startswith("/tasks"):
            return 200, {"tasks": []}
        return None, None

    monkeypatch.setattr(st, "_hub_api_get", fake_api_get)
    monkeypatch.setattr(st, "_health", lambda: '{"status":"ok"}')
    monkeypatch.setattr(st, "_get", lambda url, timeout=5.0: (False, "URLError"))

    text = st.format_status()
    assert "gemini: available=1 failures=0 samples=10 success=80% avg_rating=4.50 effective=0.78" in text
    assert "qwen_local: available=1 failures=0 samples=3 success=100% avg_rating=n/a effective=0.71" in text
    assert "stub: available=1 failures=0 samples=n/a success=n/a avg_rating=n/a effective=n/a" in text
    assert "muse: available=0 failures=0 samples=n/a success=n/a avg_rating=n/a effective=n/a" in text
