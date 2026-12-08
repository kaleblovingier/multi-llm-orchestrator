# Model Routing — First-Call Models per Lane

Status: DRAFT — awaiting owner approval.

Maps operational lanes in the Multi-LLM Orchestrator to model IDs in [hub/config.py](../hub/config.py) under the zero-spend policy and free-tier limits. The hub runs on Kaleb's Dell (`127.0.0.1:8000`) behind the named Cloudflare tunnel at `https://hub.lovingier.com` (see [START_HERE_DELL.md](../START_HERE_DELL.md) and [README.md](../README.md)).

---

## 1. Zero-Spend Guardrail (`hub/config.py`)

- **`ZERO_SPEND=true` (active default):** [hub/config.py](../hub/config.py) treats paid cloud APIs (`grok`, `grokbot`, `claude`) as paid providers via `is_paid_provider()`. While `ZERO_SPEND=true`, any unset `SPEND_CAP_*` environment variable defaults to `0.0` in `Settings.cap_for()`, locking paid providers until Kaleb sets explicit monthly caps and switches `ZERO_SPEND=false`.
- **Free active hub workers under zero-spend:**
  - `qwen_local` (`provider="local"`, `cap_type="none"`): local Ollama on the Dell (`lukey03/qwen3.5-9b-abliterated:latest` / `qwen3.5:9b`); default `SUMMARIZER=qwen_local`.
  - `gemini` (`provider="google"`, `GEMINI_FREE_TIER=true`): active when `GEMINI_API_KEY` is configured in `.env`, capped at `GEMINI_DAILY_CALL_CAP=200` and `GEMINI_RATE_LIMIT_PER_MINUTE=10`. Primary model `gemini-3.8-flash` with fallbacks `gemini-3.5-flash-lite`, `gemini-3.1-flash-lite`.
  - `stub` (`provider="local"`, `cap_type="none"`): automated tests and isolated dev hubs only (`STUB_ENABLED=true`).
- **Bridge models (`BRIDGE_MODELS`):** `muse`, `copilot`, and `claude_duet` run via [bridge.ps1](../bridge.ps1) / [scripts/bridge_cli.py](../scripts/bridge_cli.py) using the `external_agent` token with a 30-minute lease (`BRIDGE_LEASE_SECONDS=1800`). They stay out of automatic routing (`available=0` when idle) and only claim tasks posted with `-Only <model>` (see [BRIDGE.md](../BRIDGE.md)).

---

## 2. First-Call Models per Lane

| Lane | First-Call (Zero-Spend / Free Limits) | Hub `config.py` Model ID(s) | Runtime Path | Backup / Escalation |
|---|---|---|---|---|
| **Local Triage & Board Summarization** | `qwen_local` (Ollama on Dell; offline, low token budget) | `qwen_local` (`stub` in tests) | `client/qwen_client.py` | `gemini` (if `SUMMARIZER=gemini` and free-tier key set) |
| **Coding & Hub Engineering** | **Claude Code** / **Google Antigravity** (local repo work) or `gemini` (free-tier API tasks) | `claude_duet` (bridge), `copilot` (bridge), `gemini` | Local workspace / `scripts/bridge_cli.py` / `wrappers/gemini.py` | `claude` (only when funded and `ZERO_SPEND=false`) |
| **Research, Context & Verification** | `gemini` (large-context tasks via `-NeedsContext 0.9`, free tier) | `gemini` | `wrappers/gemini.py` | `muse` / `claude_duet` via bridge (`-Only`) |
| **Writing, Briefs & Handoffs** | `claude_duet` / `muse` via bridge (docs, checklists) | `claude_duet`, `muse` | `bridge.ps1` / `scripts/bridge_cli.py` | `gemini` (technical docs) or `qwen_local` (short summaries) |
| **Deploy, Tunnel & Watchdog Ops** | Grok Bot ops scripts + local PowerShell health/watchdog | `grokbot` (locked at 0), local scripts | `scripts/watchdog.ps1`, `status.ps1`, `start_all.bat` | Manual verification via `.\status.ps1` and `GET /status` |
| **Critique, Code Review & Safety Gates** | Second-model review (**Claude Code** / **Antigravity** / `copilot` bridge) | `claude_duet`, `copilot`, `claude` (locked) | Local git review / bridge (`-Only`) | `grok` / `grokbot` (only when funded and `ZERO_SPEND=false`) |

---

## 3. Hub `config.py` Model & Cap Reference

| `config.py` ID | Provider | Cap Env Var (`CAP_ENV`) | Price / Limit Env Var | Hub Role & Status |
|---|---|---|---|---|
| `qwen_local` | `local` (`cap_type: none`) | — | — | Active free worker & default `SUMMARIZER` (`cost: 0.0`, `context: 0.5`) |
| `gemini` | `google` (`calls` on free tier) | `GEMINI_DAILY_CALL_CAP` (`200`) | `GEMINI_RATE_LIMIT_PER_MINUTE` (`10`) | Active free-tier worker when `GEMINI_API_KEY` is set (`context: 0.9`) |
| `stub` | `local` (`cap_type: none`) | — | — | Automated tests / dev only (`STUB_ENABLED=true`) |
| `muse` | `muse` (`calls`) | `SPEND_CAP_MUSE_CALLS` | — | Bridge model (`BRIDGE_MODELS`); targeted via `-Only muse` |
| `copilot` | `github` (`calls`) | `SPEND_CAP_COPILOT_CALLS` | — | Bridge model (`BRIDGE_MODELS`); targeted via `-Only copilot` |
| `claude_duet` | `claude_duet` (`calls`) | `SPEND_CAP_CLAUDE_DUET_CALLS` | — | Bridge model (`BRIDGE_MODELS`); targeted via `-Only claude_duet` |
| `grok` | `xai` (`usd`) | `SPEND_CAP_XAI_USD` | `PRICE_XAI_USD_PER_MTOK` | Locked at `$0` under `ZERO_SPEND=true` |
| `grokbot` | `grokbot` (`calls`) | `SPEND_CAP_GROKBOT_CALLS` | — | Locked at `0` calls under `ZERO_SPEND=true` |
| `claude` | `anthropic` (`usd`) | `SPEND_CAP_ANTHROPIC_USD` | `PRICE_ANTHROPIC_USD_PER_MTOK` | Locked at `$0` under `ZERO_SPEND=true` |

---

## 4. Routing Rules Under Free Limits

1. **Keep free-tier work on free paths:** Use `qwen_local` for short offline work and local summarization, `gemini` (free tier) for larger-context hub tasks (`-NeedsContext 0.9`), and the bridge (`-Only muse|copilot|claude_duet`) for subscription tools.
2. **Respect ownership boundaries:** Check who owns a module before editing files so two models do not cross-edit the same module simultaneously.
3. **Verify before promoting:** Confirm wrapper availability and queue health via `.\status.ps1` or `GET /status` before assuming a lane is online.
4. **Hard backstops before unlocking paid calls:** Before setting `ZERO_SPEND=false`, the operator sets monthly caps in each provider's billing console *and* in `.env` (`SPEND_CAP_*` + `PRICE_*`).

---

## 5. Rating Results & Accuracy Blending

- **Automatic outcomes & 1–5 feedback:** Completed tasks (`done`) record `success=1` and failed tasks (`failed`) record `success=0` against the model and the task's first tag (defaulting to `general`). Admins can attach a 1–5 rating and optional note to finished tasks via `POST /tasks/{id}/feedback` (`.\rate_task.ps1` or `/dashboard`).
- **Blend formula:** The router blends static config accuracy with observed performance using sample weight `w = min(samples, 20) / 20`, so the static weight fades linearly as a model reaches 20 samples:
  - `observed = 0.7 * success_rate + 0.3 * ((avg_rating - 1) / 4)` when rated, or `observed = success_rate` when unrated.
  - `effective = (1 - w) * static_accuracy + w * observed`.
- **Per-tag vs per-model scope:** Once a `(model, tag)` pair reaches 5 samples, the router uses that tag's stats for tasks carrying that tag; otherwise it falls back to the model's overall stats. The existing `3+` failures halving penalty remains in effect.
