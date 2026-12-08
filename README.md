# Multi-LLM Orchestrator

A small hub that lets several different models share one work queue. Tasks go onto a SQLite blackboard, a utility-scoring router decides which model should take each one, and thin wrappers let Grok, Gemini, Copilot, Muse, Hermes, local Qwen and manual-bridge models claim work, report back, and fail safely.

It was built with **Grok Bot as the orchestrator**: Grok Bot runs the hub's operations and coordination, fans work out to the other models, and keeps the board moving. The hub itself is plain FastAPI and SQLite, with no framework on top.

> Status: running on a single Windows machine behind a Cloudflare tunnel, in a zero-spend default mode. This repository is a fresh public export of the committed code; it does not include the author's local `.env`, databases, logs or agent notes.

## Architecture

```
            POST /tasks                       claim / heartbeat / result / fail
 admin ───────────────▶  ┌─────────────────────────────┐  ◀──────────────────────  wrappers
 swarm.py                │  FastAPI hub                │                            (grokbot, gemini,
 meetings                │  SQLite (WAL) blackboard    │                             copilot, muse_code,
                         │  utility-scoring router     │                             hermes, stub)
                         │  stale-task reaper          │  ◀──────────────────────  qwen thin client (Ollama)
                         │  spend guard + rate limits  │  ◀──────────────────────  manual bridge CLI
                         └─────────────────────────────┘                            (muse, claude_duet, …)
```

- **Blackboard** (`hub/db.py`): tasks, events, per-model stats and outcomes live in SQLite in WAL mode. Claims are atomic, so two workers cannot take the same task.
- **Utility-scoring router** (`hub/router.py`): each eligible model gets a weighted score from context fit, cost, latency and accuracy (weights `0.3 / 0.25 / 0.25 / 0.2`). Observed success rate and 1–5 ratings blend into the static accuracy as samples accumulate, fully weighted by 20 samples. Three or more failures halve a model's score. Unavailable or over-cap models are skipped, and a task can pin itself to specific models with `needs.only`.
- **Thin wrappers** (`wrappers/`): a shared claim, heartbeat, result and fail loop (`base.py`) with small adapters for:
  - Grok through the xAI API (`grokbot.py`)
  - Gemini free tier (`gemini.py`)
  - GitHub Copilot CLI (`copilot.py`)
  - Muse Code (`muse_code.py`) and Hermes (`hermes.py`), both run headless through a shared sandboxed CLI runner (`agent_cli.py`)
  - a stub for tests (`stub.py`)
- **Local Qwen** (`client/`): a thin client that pulls work over HTTP and answers with a local model through Ollama.
- **Manual bridge** (`bridge.ps1`, `scripts/bridge_cli.py`, [BRIDGE.md](BRIDGE.md)): for subscription tools without an API, such as Muse, Copilot, Claude (`claude_duet`) and Perplexity. A claim gets a 30-minute lease so a person or CLI agent has time to finish.
- **Spend guard** (`hub/spend.py`): per-provider monthly or daily caps. `ZERO_SPEND=true` is the default and keeps paid providers unavailable.

### Swarm tasks

`scripts/swarm.py` posts several parallel tasks, each pinned to a different model with a different focus (goal, implementation steps, acceptance checks, risks, alternatives), plus a dependent synthesis task that runs once they finish.

### Meeting room

`POST /meetings` opens a topic and lets models take turns (`hub/meetings.py`). Each turn is an ordinary task pinned to its speaker and sees the transcript so far. When a turn completes, the next speaker's turn is posted. A turn that fails for good or is canceled is stored as `[skipped: failed]` or `[skipped: canceled]` and the floor moves on. A turn that is retried skips nothing.

### Failure handling and stale reassignment

- A background **reaper** (`hub/reaper.py`) finds claimed tasks with no heartbeat for `STALE_SECONDS`, bumps the claimant's failure count, and reopens the task. After `MAX_ATTEMPTS` (default 3) it is marked failed instead.
- Wrappers back off instead of retrying in a tight loop. For example the Gemini wrapper tries fallback models and then marks the provider temporarily unavailable, and the Grok wrapper treats a credit or permission error as a provider block without counting a model failure.
- Per-client bearer tokens and per-token request limits protect the API. Every endpoint except `/health` needs `Authorization: Bearer <token>`.
- A watchdog script, database backup script and log rotation script live in `scripts/`.

## Quick start

Python 3.11 or newer.

```bash
python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt

cp .env.example .env               # then set HUB_CLIENTS with your own tokens
# example only: HUB_CLIENTS='admin:<your-admin-token>,stub:<your-stub-token>'
uvicorn hub.main:app --host 127.0.0.1 --port 8000
```

`GET /health` returns `{"status":"ok"}`. The dashboard is at `/dashboard` and asks for the admin token in the browser, held in memory only.

Run the stub wrapper and the tests:

```bash
export HUB_URL=http://127.0.0.1:8000
export HUB_TOKEN=<your-stub-token>
python -m wrappers.stub

pytest -q
python scripts/e2e.py
```

### Main endpoints

`POST /tasks`, `POST /tasks/claim`, `POST /tasks/{id}/heartbeat`, `POST /tasks/{id}/result`, `POST /tasks/{id}/fail`, `POST /tasks/{id}/release`, `POST /tasks/{id}/cancel`, `POST /tasks/{id}/feedback`, `GET /tasks/{id}/scores`, `GET /tasks/{id}/context`, `POST /events`, `POST /meetings`, `GET /meetings`, `GET /status`, `GET /dashboard`, `GET /health`.

## Layout

```
hub/        FastAPI app, SQLite, router, spend guard, reaper, meetings, dashboard
wrappers/   Base claim loop and the model adapters
client/     Local Qwen thin client
scripts/    swarm, bridge CLI, status, backup, log rotation, end-to-end checks
deploy/     Dockerfile, systemd unit, Caddy config, hosting notes
docs/       Model routing, runbook
tests/      pytest suite
```

Several launcher scripts (`*.bat`, `*.ps1`, `*.cmd`, `*.vbs`) are written for the Windows machine the hub runs on. Edit the paths in them before use.

## Configuration

All settings come from environment variables; see [.env.example](.env.example) for the names. Never commit a real `.env`. Provider keys are optional, and a model only becomes routable when its key or client token exists.

## License

MIT. See [LICENSE](LICENSE).
