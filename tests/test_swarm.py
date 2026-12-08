"""Swarm scheduling against a fake hub, without model or live hub calls."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

import pytest

from scripts import swarm


TOKEN = "test-swarm-admin-private-token"
MODELS = ("qwen_local", "gemini", "copilot", "muse_code", "hermes")


@pytest.fixture(autouse=True)
def isolated_credentials(tmp_path, monkeypatch):
    """Token discovery must never read the repository's real .env."""
    repo = tmp_path / "repo"
    current = tmp_path / "current"
    repo.mkdir()
    current.mkdir()
    monkeypatch.chdir(current)
    monkeypatch.setattr(swarm.bridge_cli, "_ROOT", repo)
    for name in ("HUB_CLIENTS", "HUB_TOKEN", "BRIDGE_TOKEN", "EXTERNAL_AGENT_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    return SimpleNamespace(repo=repo, current=current)


@pytest.fixture
def fake_hub(monkeypatch):
    state = SimpleNamespace(requests=[], responses={})

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            index = len(state.requests)
            state.requests.append((self.command, self.path, body, dict(self.headers)))
            status, payload = state.responses.get(index, (200, {"id": 101 + index}))
            if self.path != "/tasks":
                status, payload = 404, {"detail": "unexpected endpoint"}
            data = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    state.url = f"http://127.0.0.1:{server.server_port}"
    monkeypatch.setenv("HUB_CLIENTS", f"external_agent:not-admin, admin: {TOKEN}")
    # The fake hub is plain HTTP; no certificate-store loading is needed.
    monkeypatch.setattr(swarm.bridge_cli, "_ssl_context", lambda: None)
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def run_swarm(hub, *arguments):
    return swarm.main(["Plan a useful change: caf\u00e9 \u96ea", "--hub", hub.url + "/", *arguments])


def test_cli_defaults():
    args = swarm.build_parser().parse_args(["A goal"])
    assert args.models == list(MODELS)
    assert args.synth == "qwen_local"
    assert args.hub == "http://127.0.0.1:8000"


def test_default_fanout_posts_pinned_children_before_dependent_synthesis(fake_hub, capsys):
    assert run_swarm(fake_hub) == 0
    assert len(fake_hub.requests) == 6
    children = [row[2] for row in fake_hub.requests[:-1]]
    synthesis = fake_hub.requests[-1][2]
    for model, child in zip(MODELS, children):
        piece = child["description"].splitlines()[1].split(": ", 1)[1].rstrip(".")
        assert child["title"] == f"Swarm ({piece}): Plan a useful change: caf\u00e9 \u96ea"
        assert child["needs"] == {"only": [model]}
        assert child["tags"] == ["swarm"]
        assert not child.get("depends_on")
        assert "answer only your piece" in child["description"].lower()
        assert "under 150 words" in child["description"].lower()
        assert "do not greet" in child["description"].lower()
    focuses = [child["description"].splitlines()[1].split(": ", 1)[1] for child in children]
    assert len(set(focuses)) == len(MODELS)
    assert synthesis["title"] == "Synthesize swarm: Plan a useful change: caf\u00e9 \u96ea"
    assert synthesis["needs"] == {"only": ["qwen_local"]}
    assert synthesis["tags"] == ["swarm", "synthesis"]
    assert synthesis["depends_on"] == [101, 102, 103, 104, 105]
    assert "combine the child results into one plan" in synthesis["description"].lower()
    assert "do not restate each answer in full" in synthesis["description"].lower()
    for task_id in synthesis["depends_on"]:
        assert str(task_id) in synthesis["description"]
    for method, path, _body, headers in fake_hub.requests:
        assert (method, path) == ("POST", "/tasks")
        assert headers["Authorization"] == f"Bearer {TOKEN}"
        assert headers.get("User-Agent")
        assert not headers["User-Agent"].startswith("Python-urllib/")
    captured = capsys.readouterr()
    assert captured.err == ""
    for model, task_id in zip(MODELS, range(101, 106)):
        assert f"Child {model}: #{task_id}" in captured.out
    assert "Synthesis: #106" in captured.out
    assert TOKEN not in captured.out


def test_custom_models_and_synth_keep_requested_order(fake_hub, capsys):
    assert run_swarm(fake_hub, "--models", "gemini, copilot ", "--synth", "hermes") == 0
    bodies = [row[2] for row in fake_hub.requests]
    assert [body["needs"] for body in bodies] == [
        {"only": ["gemini"]}, {"only": ["copilot"]}, {"only": ["hermes"]},
    ]
    assert bodies[-1]["depends_on"] == [101, 102]
    assert "Synthesis: #103" in capsys.readouterr().out


def test_child_http_error_stops_before_synthesis_and_preserves_printed_ids(fake_hub, capsys):
    fake_hub.responses[1] = (403, {"detail": TOKEN})
    assert run_swarm(fake_hub, "--models", "qwen_local,gemini,copilot") == 1
    assert len(fake_hub.requests) == 2
    assert all(row[2]["tags"] == ["swarm"] for row in fake_hub.requests)
    captured = capsys.readouterr()
    assert "Child qwen_local: #101" in captured.out
    assert "#102" not in captured.out
    assert "Synthesis:" not in captured.out
    assert "403" in captured.err
    assert TOKEN not in captured.out + captured.err
    assert "Traceback" not in captured.out + captured.err


def test_synthesis_http_error_does_not_retry_or_hide_children(fake_hub, capsys):
    fake_hub.responses[2] = (503, {"detail": TOKEN})
    assert run_swarm(fake_hub, "--models", "qwen_local,gemini") == 1
    assert len(fake_hub.requests) == 3
    captured = capsys.readouterr()
    assert "Child qwen_local: #101" in captured.out
    assert "Child gemini: #102" in captured.out
    assert "Synthesis:" not in captured.out
    assert "503" in captured.err
    assert TOKEN not in captured.out + captured.err


@pytest.mark.parametrize("payload", [
    {"id": True}, {"id": 0}, {"id": "101"}, {"id": 2**63}, [], {"detail": TOKEN},
    b'{"invalid": test-swarm-admin-private-token}',
])
def test_invalid_child_response_stops_without_synthesis(fake_hub, capsys, payload):
    fake_hub.responses[0] = (200, payload)
    assert run_swarm(fake_hub) == 1
    assert len(fake_hub.requests) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err
    assert TOKEN not in captured.err
    assert "Traceback" not in captured.err


def test_invalid_synthesis_id_is_not_reported_as_success(fake_hub, capsys):
    fake_hub.responses[1] = (200, {"id": False, "detail": TOKEN})
    assert run_swarm(fake_hub, "--models", "qwen_local") == 1
    assert len(fake_hub.requests) == 2
    captured = capsys.readouterr()
    assert "Child qwen_local: #101" in captured.out
    assert "Synthesis:" not in captured.out
    assert TOKEN not in captured.out + captured.err


@pytest.mark.parametrize("error_type", [OSError, ValueError, swarm.bridge_cli.BridgeError])
def test_request_exceptions_are_sanitized(fake_hub, monkeypatch, capsys, error_type):
    def failed_request(*_args, **_kwargs):
        raise error_type(TOKEN)

    monkeypatch.setattr(swarm.bridge_cli, "request", failed_request)
    assert run_swarm(fake_hub) == 1
    assert fake_hub.requests == []
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err
    assert TOKEN not in captured.err
    assert "Traceback" not in captured.err


def test_admin_environment_takes_precedence_without_reading_dotenv(monkeypatch):
    monkeypatch.setenv("HUB_CLIENTS", f"qwen_local:not-admin, admin: {TOKEN} ")

    def unexpected_dotenv():
        pytest.fail("environment credentials must win before dotenv discovery")

    monkeypatch.setattr(swarm.bridge_cli, "_find_dotenv", unexpected_dotenv)
    assert swarm.load_admin_token() == TOKEN


@pytest.mark.parametrize("location", ["current", "repo"])
def test_admin_dotenv_uses_bridge_discovery_and_ignores_external_tokens(
    isolated_credentials, monkeypatch, location,
):
    folder = getattr(isolated_credentials, location)
    (folder / ".env").write_text(
        f'# test credentials only\nHUB_CLIENTS="external_agent:external, admin:{TOKEN}"\n'
        'HUB_TOKEN="wrapper-token"\nBRIDGE_TOKEN="bridge-token"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("HUB_TOKEN", "environment-wrapper-token")
    monkeypatch.setenv("BRIDGE_TOKEN", "environment-bridge-token")
    assert swarm.load_admin_token() == TOKEN


def test_current_directory_dotenv_wins_over_repo_dotenv(isolated_credentials):
    (isolated_credentials.current / ".env").write_text(f"HUB_CLIENTS=admin:{TOKEN}\n", encoding="utf-8")
    (isolated_credentials.repo / ".env").write_text("HUB_CLIENTS=admin:other-admin\n", encoding="utf-8")
    assert swarm.load_admin_token() == TOKEN


@pytest.mark.parametrize("clients", [None, "external_agent:not-admin", "admin:   "])
def test_no_admin_fails_before_posting_even_with_external_credentials(
    fake_hub, isolated_credentials, monkeypatch, capsys, clients,
):
    if clients is None:
        monkeypatch.delenv("HUB_CLIENTS")
    else:
        monkeypatch.setenv("HUB_CLIENTS", clients)
        # An explicitly configured process must not fall through to the file.
        (isolated_credentials.current / ".env").write_text(
            f"HUB_CLIENTS=admin:{TOKEN}\n", encoding="utf-8",
        )
    monkeypatch.setenv("HUB_TOKEN", TOKEN)
    monkeypatch.setenv("BRIDGE_TOKEN", TOKEN)
    assert run_swarm(fake_hub) == 1
    assert fake_hub.requests == []
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "admin" in captured.err.lower()
    assert TOKEN not in captured.err


@pytest.mark.parametrize("arguments", [
    ["   "], ["goal", "--models", ""], ["goal", "--models", "qwen_local,,gemini"],
    ["goal", "--models", "gemini,gemini"], ["goal", "--models", "bad/model"],
    ["goal", "--models", ",".join(f"model_{i}" for i in range(51))],
    ["goal", "--synth", ""], ["goal", "--hub", "ftp://localhost"],
    ["goal", "--hub", "http://user:password@localhost"],
])
def test_invalid_arguments_are_rejected_before_credentials_or_network(monkeypatch, arguments):
    def unexpected_work(*_args, **_kwargs):
        pytest.fail("invalid arguments must not read credentials or post tasks")

    monkeypatch.setattr(swarm, "load_admin_token", unexpected_work)
    monkeypatch.setattr(swarm.bridge_cli, "request", unexpected_work)
    with pytest.raises(SystemExit) as exc:
        swarm.main(arguments)
    assert exc.value.code == 2


def test_ctrl_c_returns_cleanly_without_posting_synthesis(fake_hub, monkeypatch, capsys):
    original_request = swarm.bridge_cli.request

    def interrupted_request(*args, **kwargs):
        if fake_hub.requests:
            raise KeyboardInterrupt
        return original_request(*args, **kwargs)

    monkeypatch.setattr(swarm.bridge_cli, "request", interrupted_request)
    assert run_swarm(fake_hub) == 130
    assert len(fake_hub.requests) == 1
    captured = capsys.readouterr()
    assert "Child qwen_local: #101" in captured.out
    assert "Synthesis:" not in captured.out
    assert TOKEN not in captured.out + captured.err
    assert "Traceback" not in captured.out + captured.err

def test_child_titles_include_each_piece_and_synthesis_stays_on_children(fake_hub):
    assert run_swarm(fake_hub, "--models", "gemini,copilot") == 0
    children = [row[2] for row in fake_hub.requests[:-1]]
    synthesis = fake_hub.requests[-1][2]
    assert children[0]["title"].startswith("Swarm (")
    assert children[0]["title"] != children[1]["title"]
    assert "use only the child answers" in synthesis["description"].lower()
    assert "do not invent a new topic" in synthesis["description"].lower()
    assert "name that child as missing" in synthesis["description"].lower()


def test_custom_slices_and_extra_model_gets_counter_evidence(fake_hub):
    assert run_swarm(
        fake_hub,
        "--models", "gemini,copilot,muse_code",
        "--slice", "risks",
        "--slice", "checks",
    ) == 0
    children = [row[2] for row in fake_hub.requests[:-1]]
    assert children[0]["title"] == "Swarm (risks): Plan a useful change: caf\u00e9 \u96ea"
    assert children[1]["title"] == "Swarm (checks): Plan a useful change: caf\u00e9 \u96ea"
    assert "strongest counter-evidence" in children[2]["title"]
    assert "strongest counter-evidence" in children[2]["description"]


def test_dry_run_prints_prompts_without_credentials_or_network(monkeypatch, capsys):
    def unexpected_work(*_args, **_kwargs):
        pytest.fail("dry-run must not read credentials or post tasks")

    monkeypatch.setattr(swarm, "load_admin_token", unexpected_work)
    monkeypatch.setattr(swarm.bridge_cli, "request", unexpected_work)
    assert swarm.main([
        "Plan a useful change",
        "--models", "gemini,copilot",
        "--slice", "risks",
        "--dry-run",
    ]) == 0
    out = capsys.readouterr().out
    assert "Child gemini" in out
    assert "Title: Swarm (risks): Plan a useful change" in out
    assert "Child copilot" in out
    assert "strongest counter-evidence" in out
    assert "depends_on: children in model order" in out
    assert "do not invent a new topic" in out.lower()


def test_duplicate_slices_are_rejected_before_network(monkeypatch, capsys):
    def unexpected_work(*_args, **_kwargs):
        pytest.fail("duplicate slices must not post tasks")

    monkeypatch.setattr(swarm, "load_admin_token", unexpected_work)
    monkeypatch.setattr(swarm.bridge_cli, "request", unexpected_work)
    assert swarm.main(["goal", "--models", "gemini,copilot", "--slice", "risks", "--slice", "Risks"]) == 1
    assert "repeat" in capsys.readouterr().err.lower()

