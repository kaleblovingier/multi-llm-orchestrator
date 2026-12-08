"""Hub configuration. Tokens and caps come from env / a dotenv file."""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path

from dotenv import load_dotenv

# Load .env from the project root if present, without overriding real env.
# Snapshot process-env keys first so a later reload can update values that
# originally came from the file (e.g. a GEMINI_API_KEY added after startup).
_ROOT = Path(__file__).resolve().parent.parent
_BOOT_ENV_KEYS = frozenset(os.environ.keys())
load_dotenv(_ROOT / ".env", override=False)

WEIGHTS = {"context": 0.3, "cost": 0.25, "latency": 0.25, "accuracy": 0.2}

# Starter relative stats from the v2 architecture draft.
# cost/latency: lower is better. Dollar prices are NOT stored here.
MODELS = {
    "grok": {
        "provider": "xai",
        "cap_type": "usd",
        "context": 0.9,
        "cost": 0.3,
        "latency": 0.2,
        "accuracy": 0.85,
    },
    "grokbot": {
        "provider": "grokbot",
        "cap_type": "calls",
        "context": 0.8,
        "cost": 0.2,
        "latency": 0.3,
        "accuracy": 0.8,
    },
    "claude": {
        "provider": "anthropic",
        "cap_type": "usd",
        "context": 1.0,
        "cost": 0.5,
        "latency": 0.4,
        "accuracy": 0.9,
    },
    "claude_duet": {
        "provider": "claude_duet",
        "cap_type": "calls",
        "context": 0.9,
        "cost": 0.5,
        "latency": 0.4,
        "accuracy": 0.88,
    },
    "gemini": {
        "provider": "google",
        "cap_type": "usd",
        "context": 0.9,
        "cost": 0.3,
        "latency": 0.25,
        "accuracy": 0.85,
    },
    "muse": {
        "provider": "muse",
        "cap_type": "calls",
        "context": 0.7,
        "cost": 0.2,
        "latency": 0.3,
        "accuracy": 0.75,
    },
    # Muse Code run headless by wrappers/muse_code.py; separate from the manual `muse` bridge.
    "muse_code": {
        "provider": "muse_code",
        "cap_type": "calls",
        "context": 0.9,
        "cost": 0.2,
        "latency": 0.4,
        "accuracy": 0.9,
    },
    # Hermes Agent one-shot runs (wrappers/hermes.py) on the xAI Grok OAuth subscription.
    "hermes": {
        "provider": "hermes",
        "cap_type": "calls",
        "context": 0.9,
        "cost": 0.2,
        "latency": 0.4,
        "accuracy": 0.9,
    },
    "copilot": {
        "provider": "copilot",
        "cap_type": "calls",
        "context": 0.6,
        "cost": 0.2,
        "latency": 0.2,
        "accuracy": 0.7,
    },
    # The Comet browser: no headless command, so a manual bridge model with no wrapper or API key.
    "perplexity": {
        "provider": "perplexity",
        "cap_type": "calls",
        "context": 0.8,
        "cost": 0.2,
        "latency": 0.4,
        "accuracy": 0.85,
    },
    "qwen_local": {
        "provider": "local",
        "cap_type": "none",
        "context": 0.5,
        "cost": 0.0,
        "latency": 0.6,
        "accuracy": 0.65,
    },
    "stub": {
        "provider": "local",
        "cap_type": "none",
        "context": 0.6,
        "cost": 0.0,
        "latency": 0.1,
        "accuracy": 0.5,
    },
}

# Subscription-only tools used through the clipboard/CLI bridge (no API spend).
# They stay out of automatic routing until the bridge claims as that model.
BRIDGE_MODELS = frozenset({"muse", "copilot", "claude_duet", "perplexity"})
# Bridge models with no headless command (Perplexity is the Comet browser): even a bridge claim
# gets only a task pinned to them with only=[...], so an ordinary task never waits on a person.
PINNED_ONLY_MODELS = frozenset({"perplexity"})
BRIDGE_CLIENT_ID = "external_agent"

# Headless agent CLIs run by wrappers on the owner's subscriptions. Each one is routable only once
# its hub client token exists, takes only admin-created tasks (its agent can read local files),
# isn't locked by zero-spend (no per-call spend), and has its own daily call cap:
# provider -> (env var, default calls per day).
AGENT_MODELS = frozenset({"muse_code", "hermes", "copilot"})
AGENT_DAILY_CAPS = {
    "muse_code": ("SPEND_CAP_MUSE_CODE_CALLS", 50),
    "hermes": ("SPEND_CAP_HERMES_CALLS", 50),
    "copilot": ("SPEND_CAP_COPILOT_CALLS", 20),
}


# Automatic wrappers poll POST /tasks/claim about every 2s and heartbeat a claimed task about every
# 15s. Manual bridges (muse, claude_duet, perplexity) do neither on their own.
AUTOMATIC_WRAPPERS = frozenset({"copilot", "gemini", "qwen_local", "muse_code", "hermes"})


def is_bridge_model(name: str | None) -> bool:
    return bool(name) and name in BRIDGE_MODELS


# Map provider -> env var for the monthly cap. Empty env means a cap of 0 (no spend).
CAP_ENV = {
    "xai": "SPEND_CAP_XAI_USD",
    "anthropic": "SPEND_CAP_ANTHROPIC_USD",
    "google": "SPEND_CAP_GOOGLE_USD",
    "grokbot": "SPEND_CAP_GROKBOT_CALLS",
    "claude_duet": "SPEND_CAP_CLAUDE_DUET_CALLS",
    "muse": "SPEND_CAP_MUSE_CALLS",
    "github": "SPEND_CAP_COPILOT_CALLS",
}

# USD per million tokens — fill from each provider's pricing page. Empty = USD calls are refused.
PRICE_ENV = {
    "xai": "PRICE_XAI_USD_PER_MTOK",
    "anthropic": "PRICE_ANTHROPIC_USD_PER_MTOK",
    "google": "PRICE_GOOGLE_USD_PER_MTOK",
}


def _float_env(name: str, default: float) -> float:
    raw = os.environ.get(name, "")
    if raw is None or str(raw).strip() == "":
        return default
    return float(raw)


def _int_env(name: str, default: int) -> int:
    raw = os.environ.get(name, "")
    if raw is None or str(raw).strip() == "":
        return default
    return int(raw)


def _optional_float(name: str) -> float | None:
    raw = os.environ.get(name, "")
    if raw is None or str(raw).strip() == "":
        return None
    return float(raw)


def _list_env(name: str, default: str) -> list[str]:
    raw = os.environ.get(name, default)
    if raw is None or str(raw).strip() == "":
        raw = default
    return [part.strip() for part in str(raw).split(",") if part.strip()]


def parse_dotenv_file(path: Path) -> dict[str, str]:
    """Parse KEY=value lines from a .env file. Does not print values."""
    out: dict[str, str] = {}
    if not path.is_file():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if not key:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
            value = value[1:-1]
        out[key] = value
    return out


def apply_dotenv(path: Path | None = None, *, protect_keys: frozenset[str] | set[str] | None = None) -> bool:
    """Apply .env keys that were not set in the real process environment.

    Returns True if any os.environ value changed. Never logs secret values.
    """
    env_path = path or (_ROOT / ".env")
    protect = _BOOT_ENV_KEYS if protect_keys is None else frozenset(protect_keys)
    values = parse_dotenv_file(env_path)
    changed = False
    for key, value in values.items():
        if key in protect:
            continue
        if os.environ.get(key) != value:
            os.environ[key] = value
            changed = True
    return changed


def refresh_settings(path: Path | None = None, *, protect_keys: frozenset[str] | set[str] | None = None) -> bool:
    """Re-read .env, rebuild Settings, and sync model availability. Returns True if env changed."""
    changed = apply_dotenv(path, protect_keys=protect_keys)
    if changed:
        reset_settings()
        try:
            from hub import db
            from hub.spend import restore_availability_for_new_month

            db.init()
            restore_availability_for_new_month()
        except Exception:
            pass
    return changed



def _truthy(name: str, default: str = "true") -> bool:
    return os.environ.get(name, default).lower() not in {"0", "false", "no"}


def gemini_free_tier_enabled() -> bool:
    return _truthy("GEMINI_FREE_TIER", "true")


def is_paid_provider(stats: dict | str) -> bool:
    """True for cloud/subscription providers (not local Qwen/stub, not free-tier Gemini)."""
    if isinstance(stats, str):
        stats = MODELS.get(stats) or {"provider": stats, "cap_type": "usd"}
    if stats.get("provider") == "local" or stats.get("cap_type") == "none":
        return False
    if stats.get("provider") == "google" and gemini_free_tier_enabled():
        return False
    # Agent subscriptions: a daily call cap limits them, not zero-spend or a dollar cap.
    if stats.get("provider") in AGENT_DAILY_CAPS:
        return False
    return True


def parse_clients(raw: str | None) -> dict[str, str]:
    """Parse 'id:token,id2:token2' into {token: client_id}."""
    if not raw or not raw.strip():
        return {}
    out: dict[str, str] = {}
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        if ":" not in part:
            raise ValueError(f"Client entry must be id:token, got {part!r}")
        client_id, token = part.split(":", 1)
        client_id, token = client_id.strip(), token.strip()
        if not client_id or not token:
            raise ValueError(f"Empty id or token in {part!r}")
        out[token] = client_id
    return out


class Settings:
    def __init__(self) -> None:
        self.db_path: str = os.environ.get("DB_PATH", "blackboard.db")
        self.lounge_path: str = os.environ.get("LOUNGE_PATH") or str(_ROOT / "docs" / "LOUNGE.md")
        self.host: str = os.environ.get("HUB_HOST", "0.0.0.0")
        self.port: int = _int_env("HUB_PORT", 8000)
        self.stale_seconds: float = _float_env("STALE_SECONDS", 120.0)
        self.reaper_interval: float = _float_env("REAPER_INTERVAL", 15.0)
        self.max_attempts: int = _int_env("MAX_ATTEMPTS", 3)
        self.rate_limit_per_minute: int = _int_env("RATE_LIMIT_PER_MINUTE", 60)
        # Off unless asked for: the stub outscores qwen_local and has no live wrapper.
        self.stub_enabled: bool = _truthy("STUB_ENABLED", "false")
        # Interim zero-spend: paid caps default to 0 and paid models start unavailable
        # until a real cap is set and ZERO_SPEND is turned off.
        self.zero_spend: bool = os.environ.get("ZERO_SPEND", "true").lower() not in {
            "0",
            "false",
            "no",
        }
        raw_sum = os.environ.get("SUMMARIZER", "qwen_local").strip().lower()
        if raw_sum not in {"qwen_local", "grokbot", "gemini", "none"}:
            raw_sum = "qwen_local"
        self.summarizer: str = raw_sum
        self.xai_api_key: str = os.environ.get("XAI_API_KEY", "")
        self.xai_model: str = os.environ.get("XAI_MODEL", "grok-3")
        self.xai_base_url: str = os.environ.get("XAI_BASE_URL", "https://api.x.ai/v1")
        # Gemini free-tier wrapper. Default model is the current free Flash id.
        self.gemini_api_key: str = os.environ.get("GEMINI_API_KEY", "")
        self.gemini_model: str = os.environ.get("GEMINI_MODEL", "gemini-3.8-flash")
        self.gemini_free_tier: bool = gemini_free_tier_enabled()
        self.gemini_daily_call_cap: int = _int_env("GEMINI_DAILY_CALL_CAP", 200)
        self.gemini_rate_limit_per_minute: int = _int_env("GEMINI_RATE_LIMIT_PER_MINUTE", 10)
        self.agent_daily_caps: dict[str, float] = {
            provider: float(_int_env(env, default)) for provider, (env, default) in AGENT_DAILY_CAPS.items()
        }
        # Current free-tier lighter models, tried in order after the primary on 503/UNAVAILABLE.
        self.gemini_fallback_models: list[str] = _list_env(
            "GEMINI_FALLBACK_MODELS",
            "gemini-3.5-flash-lite,gemini-3.1-flash-lite",
        )
        self.settings_reload_seconds: float = _float_env("SETTINGS_RELOAD_SECONDS", 60.0)
        self.token_rate_limit_per_minute: int = _int_env("TOKEN_RATE_LIMIT_PER_MINUTE", 60)
        # Longer lease for human-in-the-loop / CLI bridge claims (reaper uses lease_until).
        self.bridge_lease_seconds: float = _float_env("BRIDGE_LEASE_SECONDS", 1800.0)
        self.max_lease_seconds: float = _float_env("MAX_LEASE_SECONDS", 1800.0)
        self.clients: dict[str, str] = parse_clients(os.environ.get("HUB_CLIENTS", ""))
        # Optional tokens file: each line "client_id:token" or "client_id token"
        tokens_file = os.environ.get("HUB_TOKENS_FILE", "")
        if tokens_file:
            self.clients.update(_load_tokens_file(tokens_file))

    def cap_for(self, provider: str) -> float | None:
        # Free-tier Gemini is limited by GEMINI_DAILY_CALL_CAP, not a monthly USD cap.
        if provider == "google" and self.gemini_free_tier:
            return None
        env = CAP_ENV.get(provider)
        if not env:
            return None
        val = _optional_float(env)
        # A blank cap is 0, not unlimited, so a missing .env line can never spend.
        return 0.0 if val is None else val

    def daily_cap_for(self, provider: str) -> float | None:
        if provider == "google":
            return float(self.gemini_daily_call_cap)
        return self.agent_daily_caps.get(provider)

    def provider_rate_limit_per_minute(self, provider: str) -> int:
        if provider == "google":
            return self.gemini_rate_limit_per_minute
        return 0

    def price_per_mtok(self, provider: str) -> float:
        env = PRICE_ENV.get(provider)
        if not env:
            return 0.0
        return _optional_float(env) or 0.0

    def enabled_models(self) -> dict:
        models: dict = {}
        for name, stats in MODELS.items():
            if name == "stub" and not self.stub_enabled:
                continue
            # Gemini is only routable when an API key is configured.
            if name == "gemini" and not self.gemini_api_key:
                continue
            # An agent model is only routable once its client token is configured.
            # Bridge-promoted agents (copilot) stay visible without their own
            # token so the external_agent fallback can still claim them.
            if name in AGENT_MODELS and name not in self.clients.values() and not is_bridge_model(name):
                continue
            entry = dict(stats)
            if name == "gemini" and self.gemini_free_tier:
                # Notion starter cost is 0.3; treat as 0 while the free tier is on.
                entry["cost"] = 0.0
                entry["cap_type"] = "calls"
                entry["free_tier"] = True
            models[name] = entry
        return models


def _load_tokens_file(path: str) -> dict[str, str]:
    mapping: dict[str, str] = {}
    text = Path(path).read_text(encoding="utf-8")
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if ":" in line:
            client_id, token = line.split(":", 1)
        else:
            client_id, token = line.split(None, 1)
        mapping[token.strip()] = client_id.strip()
    return mapping


def resolve_lease_seconds(model: str, requested: float | None = None) -> float:
    """Return a lease length in seconds, capped for requested or manual-bridge leases."""
    settings = get_settings()
    # Allow sub-second leases so tests (and a tight STALE_SECONDS) still work.
    floor = 0.05
    cap = max(floor, float(settings.max_lease_seconds))
    if requested is not None:
        return min(max(floor, float(requested)), cap)
    # Copilot is a bridge model too, but its wrapper heartbeats, so a dead one shouldn't hold a task 30 min.
    if is_bridge_model(model) and model not in AUTOMATIC_WRAPPERS:
        return min(max(floor, float(settings.bridge_lease_seconds)), cap)
    return max(floor, float(settings.stale_seconds))


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


def reset_settings() -> Settings:
    get_settings.cache_clear()
    return get_settings()
