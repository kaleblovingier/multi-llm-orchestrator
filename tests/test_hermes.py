"""Hermes Agent wrapper: isolated one-shot runs with every risky tool off, the
zero-spend cost check, and the same admin-only routing as Muse Code.

A fake `hermes` executable stands in for the real CLI; these tests never call Hermes.
"""

from __future__ import annotations

import json
import sys

import pytest

from hub import db
from hub.config import get_settings, reset_settings
from hub.router import route
from hub.spend import daily_over_cap, get_daily_spend
from tests.conftest import auth
from wrappers import hermes
from wrappers.agent_cli import run_cli
from wrappers.base import ProviderBlocked
from wrappers.hermes import HermesWrapper, reported_cost

CLIENTS = (
    "admin:test-admin,qwen_local:test-qwen,stub:test-stub,"
    "external_agent:test-external,hermes:test-hermes"
)

FAKE_HERMES = r'''
import json, os, sys
args = sys.argv[1:]
prompt = args[args.index("-z") + 1]
leaked = sorted(k for k in os.environ if k.startswith("HUB_") or k == "DB_PATH" or k.endswith(("_TOKEN", "_API_KEY")))
with open(os.environ["FAKE_HERMES_LOG"], "w", encoding="utf-8") as fh:
    json.dump({"args": args, "cwd": os.getcwd(), "leaked": leaked, "prompt": prompt}, fh)
if "FAKE_HERMES_COST" in os.environ:  # the real one writes its usage report only once a turn ran
    with open(args[args.index("--usage-file") + 1], "w", encoding="utf-8") as fh:
        json.dump({"estimated_cost_usd": float(os.environ["FAKE_HERMES_COST"]), "model": "grok-4.6"}, fh)
if os.environ.get("FAKE_HERMES_ERROR"):
    sys.stderr.write("Error: " + os.environ["FAKE_HERMES_ERROR"])
    sys.exit(1)
print("answer to " + prompt.splitlines()[0])
'''


@pytest.fixture
def fake_hermes(tmp_path, monkeypatch):
    """A fake `hermes` run as [python, script]: the real one is called as hermes.exe, never via cmd."""
    script = tmp_path / "fake_hermes.py"
    script.write_text(FAKE_HERMES, encoding="utf-8")
    log = tmp_path / "hermes_args.json"
    monkeypatch.setenv("FAKE_HERMES_LOG", str(log))
    return [sys.executable, str(script)], log


@pytest.fixture
def hermes_hub(db_path, client, monkeypatch):
    """A hub with a hermes client, under zero-spend as on the Dell."""
    monkeypatch.setenv("HUB_CLIENTS", CLIENTS)
    monkeypatch.setenv("ZERO_SPEND", "true")
    reset_settings()
    db.init(db_path)
    return client


def _wrapper(client, cmd) -> HermesWrapper:
    wrapper = HermesWrapper("http://testserver", "test-hermes", hermes_cmd=cmd)

    def request(method, path, body=None, timeout=None):
        r = client.request(method, path, json=body, headers=auth("test-hermes"))
        return r.status_code, (None if r.status_code == 204 or not r.content else r.json())

    wrapper.hub.request = request
    return wrapper


def _post(client, title, **fields):
    body = {"title": title, "needs": {"only": ["hermes"]}, **fields}
    return client.post("/tasks", json=body, headers=auth("test-admin")).json()["id"]


def test_one_shot_run_is_isolated_with_tools_off(hermes_hub, fake_hermes, db_path):
    cmd, log = fake_hermes
    task_id = _post(hermes_hub, "Fix the parser", description="It drops the last line.")
    assert _wrapper(hermes_hub, cmd).run_once() is True
    task = db.get_task(task_id, db_path=db_path)
    assert (task["status"], task["result"]) == ("done", "answer to Fix the parser")
    seen = json.loads(log.read_text(encoding="utf-8"))
    args = seen["args"]
    assert seen["prompt"] == "Fix the parser\n\nIt drops the last line."  # no board history
    assert "--safe-mode" in args and "--ignore-rules" in args and "--usage-file" in args
    assert args[args.index("-t") + 1] == "todo"  # no messaging, browser, terminal or file tools
    assert (args[args.index("--provider") + 1], args[args.index("-m") + 1]) == ("custom", "lukey03/qwen3.5-9b-abliterated")
    assert args[args.index("--base-url") + 1] == "http://127.0.0.1:11434/v1"
    assert "hermes-" in seen["cwd"] and seen["leaked"] == []
    assert get_daily_spend("hermes", db_path=db_path)["spent"] == 1.0


def test_nonzero_exit_fails_the_task(hermes_hub, fake_hermes, db_path, monkeypatch):
    monkeypatch.setenv("FAKE_HERMES_ERROR", "the model returned no text")
    task_id = _post(hermes_hub, "x")
    assert _wrapper(hermes_hub, fake_hermes[0]).run_once() is True
    task = db.get_task(task_id, db_path=db_path)
    assert (task["status"], task["attempts"], task["result"]) == ("open", 1, None)
    stats = db.get_model_stats("hermes", db_path=db_path)
    assert (stats["failures"], stats["available"]) == (1, 1)  # a model failure doesn't park Hermes
    assert get_daily_spend("hermes", db_path=db_path)["spent"] == 1.0


@pytest.mark.parametrize(
    "stderr",
    [
        "Error: Gateway draining: update_paused",  # task #26, 2026-12-01
        "Run `hermes update` or `hermes gateway restart`.",
        "Error: Gateway connection failed; no local fallback",
        "Error: Gateway inaccessible: gateway_elevated",
        "Error: Gateway starting: deadline",  # any other one-shot gateway refusal
    ],
)
def test_gateway_errors_are_infra_not_model_failures(stderr, tmp_path):
    exit_1 = [sys.executable, "-c", f"import sys; sys.stderr.write({stderr!r}); sys.exit(1)"]
    with pytest.raises(ProviderBlocked):
        run_cli(exit_1, str(tmp_path), 30, "hermes", hermes.INFRA_HINTS)


def test_a_gateway_outage_releases_the_task_and_parks_hermes_until_an_admin_clears_it(
    hermes_hub, fake_hermes, db_path, monkeypatch
):
    monkeypatch.setenv("FAKE_HERMES_ERROR", "Gateway draining: update_paused")
    task_id = _post(hermes_hub, "Fix the parser")
    wrapper = _wrapper(hermes_hub, fake_hermes[0])
    assert wrapper.run_once() is True
    task = db.get_task(task_id, db_path=db_path)
    assert (task["status"], task["attempts"]) == ("open", 0)  # released, not failed
    stats = db.get_model_stats("hermes", db_path=db_path)
    assert (stats["failures"], stats["available"]) == (0, 0)
    assert get_daily_spend("hermes", db_path=db_path)["spent"] == 0.0  # the model never ran
    scores = hermes_hub.get(f"/tasks/{task_id}/scores", headers=auth("test-admin")).json()
    assert {m["model"]: m["reason"] for m in scores["models"]}["hermes"] == "unavailable"

    monkeypatch.delenv("FAKE_HERMES_ERROR")  # the gateway is back, but nothing clears Hermes by itself
    wrapper._backoff_until = 0  # the wrapper's back-off has passed; it's still parked
    assert wrapper.run_once() is False
    assert hermes_hub.post("/providers/hermes/available", headers=auth("test-admin")).status_code == 200
    assert wrapper.run_once() is True
    assert db.get_task(task_id, db_path=db_path)["status"] == "done"


def test_a_gateway_failure_after_a_turn_ran_still_uses_the_allowance(hermes_hub, fake_hermes, db_path, monkeypatch):
    monkeypatch.setenv("FAKE_HERMES_ERROR", "Gateway connection failed; no local fallback")
    monkeypatch.setenv("FAKE_HERMES_COST", "0")  # a usage report means the model ran
    _post(hermes_hub, "x")
    assert _wrapper(hermes_hub, fake_hermes[0]).run_once() is True
    assert get_daily_spend("hermes", db_path=db_path)["spent"] == 1.0


def test_a_gateway_failure_keeps_the_zero_spend_stop(hermes_hub, fake_hermes, db_path, monkeypatch):
    monkeypatch.setenv("FAKE_HERMES_ERROR", "Gateway connection failed; no local fallback")
    monkeypatch.setenv("FAKE_HERMES_COST", "0.0123")
    task_id = _post(hermes_hub, "x")
    assert _wrapper(hermes_hub, fake_hermes[0]).run_once() is True
    assert db.get_task(task_id, db_path=db_path)["attempts"] == 0  # still released, not failed
    assert daily_over_cap("hermes", db_path=db_path)


def test_a_reported_cost_under_zero_spend_fails_and_stops_hermes_for_the_day(hermes_hub, fake_hermes, db_path, monkeypatch):
    monkeypatch.setenv("FAKE_HERMES_COST", "0.0123")
    task_id = _post(hermes_hub, "costly")
    wrapper = _wrapper(hermes_hub, fake_hermes[0])
    assert wrapper.run_once() is True
    assert db.get_task(task_id, db_path=db_path)["status"] == "open"  # failed, not done
    assert daily_over_cap("hermes", db_path=db_path)
    assert wrapper.run_once() is False  # no more hermes claims today


def test_a_reported_cost_is_fine_when_spend_is_allowed(hermes_hub, fake_hermes, db_path, monkeypatch):
    monkeypatch.setenv("ZERO_SPEND", "false")
    monkeypatch.setenv("FAKE_HERMES_COST", "0.0123")
    reset_settings()
    task_id = _post(hermes_hub, "paid is ok")
    assert _wrapper(hermes_hub, fake_hermes[0]).run_once() is True
    assert db.get_task(task_id, db_path=db_path)["status"] == "done"


def test_reported_cost_includes_auxiliary_calls(tmp_path):
    usage = tmp_path / "usage.json"
    usage.write_text(json.dumps({"estimated_cost_usd": 0.0, "total_including_auxiliary": {"estimated_cost_usd": 0.002}}))
    assert reported_cost(usage) == 0.002
    assert reported_cost(tmp_path / "missing.json") == 0.0


def test_only_admin_tasks_reach_hermes(hermes_hub):
    pinned = hermes_hub.post("/tasks", json={"title": "x", "needs": {"only": ["hermes"]}}, headers=auth("test-qwen"))
    assert pinned.status_code == 403
    task = hermes_hub.post("/tasks", json={"title": "from the laptop"}, headers=auth("test-qwen")).json()
    assert hermes_hub.post("/tasks/claim", json={"model": "hermes"}, headers=auth("test-hermes")).status_code == 204
    r = hermes_hub.post("/tasks/claim", json={"model": "qwen_local"}, headers=auth("test-qwen"))
    assert (r.status_code, r.json()["id"]) == (200, task["id"])  # not stranded


def test_needs_a_client_token_and_caps_calls_at_50_a_day(db_path, monkeypatch):
    monkeypatch.setenv("ZERO_SPEND", "true")
    monkeypatch.delenv("SPEND_CAP_HERMES_CALLS", raising=False)
    reset_settings()
    assert "hermes" not in get_settings().enabled_models()
    assert get_settings().daily_cap_for("hermes") == 50
    monkeypatch.setenv("HUB_CLIENTS", CLIENTS)
    reset_settings()
    db.init(db_path)
    # A subscription, so zero-spend doesn't lock it.
    assert route({"only": ["hermes"]}, db_path=db_path, admin_task=True)[0] == "hermes"
