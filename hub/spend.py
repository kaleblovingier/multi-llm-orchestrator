"""Monthly spend caps, daily call caps, and per-minute rate limits."""

from __future__ import annotations

import threading
import time
from collections import deque
from datetime import datetime, timezone
from typing import Optional

from hub.config import get_settings
from hub import db


class BudgetExceeded(Exception):
    """spent + estimate would exceed the provider's monthly cap."""


class RateLimited(Exception):
    """Global per-minute model-call rate limit hit."""


_rate_lock = threading.Lock()
_rate_window: deque[float] = deque()
_provider_rate_lock = threading.Lock()
_provider_rate_windows: dict[str, deque[float]] = {}


def month_key(ts: float | None = None) -> str:
    dt = datetime.fromtimestamp(ts or time.time(), tz=timezone.utc)
    return dt.strftime("%Y-%m")


def day_key(ts: float | None = None) -> str:
    dt = datetime.fromtimestamp(ts or time.time(), tz=timezone.utc)
    return dt.strftime("%Y-%m-%d")


def _ensure_spend_row(con, provider: str, cap: float | None) -> dict:
    month = month_key()
    row = con.execute(
        "SELECT * FROM spend WHERE provider=? AND month=?",
        (provider, month),
    ).fetchone()
    if row is None:
        con.execute(
            "INSERT INTO spend (provider, month, spent_usd, cap_usd) VALUES (?,?,0,?)",
            (provider, month, cap),
        )
        row = con.execute(
            "SELECT * FROM spend WHERE provider=? AND month=?",
            (provider, month),
        ).fetchone()
    elif row["cap_usd"] != cap:  # config wins, so a raised or lowered cap applies this month
        con.execute(
            "UPDATE spend SET cap_usd=? WHERE provider=? AND month=?",
            (cap, provider, month),
        )
        row = con.execute(
            "SELECT * FROM spend WHERE provider=? AND month=?",
            (provider, month),
        ).fetchone()
    return db.row_to_dict(row)  # type: ignore[return-value]


def get_spend(provider: str, db_path: Optional[str] = None) -> dict | None:
    con = db.connect(db_path)
    try:
        cap = get_settings().cap_for(provider)
        con.execute("BEGIN IMMEDIATE")
        row = _ensure_spend_row(con, provider, cap)
        con.execute("COMMIT")
        return row
    except Exception:
        con.execute("ROLLBACK")
        raise
    finally:
        con.close()


def _ensure_daily_row(con, provider: str, cap: float | None) -> dict:
    day = day_key()
    row = con.execute(
        "SELECT * FROM daily_spend WHERE provider=? AND day=?",
        (provider, day),
    ).fetchone()
    if row is None:
        con.execute(
            "INSERT INTO daily_spend (provider, day, spent, cap) VALUES (?,?,0,?)",
            (provider, day, cap),
        )
        row = con.execute(
            "SELECT * FROM daily_spend WHERE provider=? AND day=?",
            (provider, day),
        ).fetchone()
    elif row["cap"] != cap:  # config wins, so a changed daily cap applies today
        con.execute(
            "UPDATE daily_spend SET cap=? WHERE provider=? AND day=?",
            (cap, provider, day),
        )
        row = con.execute(
            "SELECT * FROM daily_spend WHERE provider=? AND day=?",
            (provider, day),
        ).fetchone()
    return db.row_to_dict(row)  # type: ignore[return-value]


def get_daily_spend(provider: str, db_path: Optional[str] = None) -> dict | None:
    con = db.connect(db_path)
    try:
        cap = get_settings().daily_cap_for(provider)
        con.execute("BEGIN IMMEDIATE")
        row = _ensure_daily_row(con, provider, cap)
        con.execute("COMMIT")
        return row
    except Exception:
        con.execute("ROLLBACK")
        raise
    finally:
        con.close()


def daily_over_cap(provider: str, db_path: Optional[str] = None) -> bool:
    cap = get_settings().daily_cap_for(provider)
    if cap is None:
        return False
    row = get_daily_spend(provider, db_path)
    if not row or row["cap"] is None:
        return False
    return float(row["spent"]) >= float(row["cap"])


def check_daily_budget(
    provider: str,
    estimate: float,
    db_path: Optional[str] = None,
) -> dict:
    cap = get_settings().daily_cap_for(provider)
    if cap is None:
        return {"ok": True, "spent": 0.0, "cap": None, "estimate": estimate}
    with db.transaction(db_path) as con:
        row = _ensure_daily_row(con, provider, cap)
        spent = float(row["spent"])
        cap_val = row["cap"]
        if cap_val is not None and spent + estimate > float(cap_val):
            raise BudgetExceeded(
                f"Provider {provider} daily cap {cap_val} exceeded (spent={spent}, estimate={estimate})"
            )
    return {"ok": True, "spent": spent, "cap": cap_val, "estimate": estimate}


def record_daily_actual(
    provider: str,
    actual: float,
    db_path: Optional[str] = None,
    task_id: int = 0,
    model: str = "hub",
) -> dict:
    if actual <= 0:
        return {"spent": 0.0, "cap": None, "alert": False}
    settings = get_settings()
    cap = settings.daily_cap_for(provider)
    if cap is None:
        return {"spent": 0.0, "cap": None, "alert": False}
    day = day_key()
    alert = False
    with db.transaction(db_path) as con:
        row = _ensure_daily_row(con, provider, cap)
        new_spent = float(row["spent"]) + float(actual)
        cap_val = row["cap"]
        con.execute(
            "UPDATE daily_spend SET spent=? WHERE provider=? AND day=?",
            (new_spent, provider, day),
        )
        if cap_val is not None and float(cap_val) > 0:
            ratio = new_spent / float(cap_val)
            if ratio >= 1.0:
                models = [
                    n
                    for n, s in settings.enabled_models().items()
                    if s["provider"] == provider
                ]
                for m in models:
                    con.execute(
                        "UPDATE model_stats SET available=0 WHERE model=?",
                        (m,),
                    )
            if ratio >= 0.8:
                existing = con.execute(
                    """
                    SELECT id FROM events
                     WHERE kind='spend_alert' AND model=? AND body LIKE ?
                     LIMIT 1
                    """,
                    (provider, f"%daily {day}%"),
                ).fetchone()
                if not existing:
                    alert = True
                    con.execute(
                        "INSERT INTO events (task_id, model, kind, body, ts) VALUES (?,?,?,?,?)",
                        (
                            task_id,
                            provider,
                            "spend_alert",
                            f"{provider} daily spend at {ratio:.0%} of cap for daily {day} "
                            f"(spent={new_spent}, cap={cap_val})",
                            time.time(),
                        ),
                    )
        out = {"spent": new_spent, "cap": cap_val, "alert": alert}
    return out


def provider_over_cap(provider: str, db_path: Optional[str] = None) -> bool:
    if provider == "local":
        return False
    if daily_over_cap(provider, db_path):
        return True
    settings = get_settings()
    cap = settings.cap_for(provider)
    if cap is None:
        return False
    row = get_spend(provider, db_path)
    if not row or row["cap_usd"] is None:
        return False
    return float(row["spent_usd"]) >= float(row["cap_usd"])


def estimate_cost(provider: str, cap_type: str, tokens: int | None = None) -> float:
    """Estimate units (USD or 1 call) for a planned model call."""
    if provider == "local" or cap_type == "none":
        return 0.0
    if cap_type == "calls":
        return 1.0
    price = get_settings().price_per_mtok(provider)
    if price <= 0:
        raise BudgetExceeded(f"No USD price set for {provider}; refusing to estimate the call as $0")
    if not tokens:
        return 0.0
    return (tokens / 1_000_000.0) * price


def check_rate_limit() -> None:
    settings = get_settings()
    limit = settings.rate_limit_per_minute
    if limit <= 0:
        return
    now = time.time()
    with _rate_lock:
        while _rate_window and now - _rate_window[0] >= 60:
            _rate_window.popleft()
        if len(_rate_window) >= limit:
            raise RateLimited(f"Rate limit of {limit} model calls per minute exceeded")
        _rate_window.append(now)


def check_provider_rate_limit(provider: str) -> None:
    settings = get_settings()
    limit = settings.provider_rate_limit_per_minute(provider)
    if limit <= 0:
        return
    now = time.time()
    with _provider_rate_lock:
        window = _provider_rate_windows.setdefault(provider, deque())
        while window and now - window[0] >= 60:
            window.popleft()
        if len(window) >= limit:
            raise RateLimited(
                f"Provider {provider} rate limit of {limit} calls per minute exceeded"
            )
        window.append(now)


def reset_rate_limit() -> None:
    with _rate_lock:
        _rate_window.clear()
    with _provider_rate_lock:
        _provider_rate_windows.clear()


def check_budget(
    provider: str,
    cap_type: str,
    estimate: float,
    db_path: Optional[str] = None,
) -> dict:
    """Refuse if spent + estimate would exceed the cap. Local / no-cap always ok."""
    if provider == "local" or cap_type == "none":
        return {"ok": True, "spent": 0.0, "cap": None, "estimate": 0.0}
    settings = get_settings()
    cap = settings.cap_for(provider)
    with db.transaction(db_path) as con:
        row = _ensure_spend_row(con, provider, cap)
        spent = float(row["spent_usd"])
        cap_val = row["cap_usd"]
        if cap_val is not None and spent + estimate > float(cap_val):
            raise BudgetExceeded(
                f"Provider {provider} cap {cap_val} exceeded (spent={spent}, estimate={estimate})"
            )
    return {"ok": True, "spent": spent, "cap": cap_val, "estimate": estimate}


def record_actual(
    provider: str,
    cap_type: str,
    actual: float,
    db_path: Optional[str] = None,
    task_id: int = 0,
    model: str = "hub",
) -> dict:
    """Add actual cost/calls and emit an 80% alert event once per provider/month."""
    if provider == "local" or cap_type == "none" or actual <= 0:
        return {"spent": 0.0, "cap": None, "alert": False}
    settings = get_settings()
    cap = settings.cap_for(provider)
    month = month_key()
    alert = False
    with db.transaction(db_path) as con:
        row = _ensure_spend_row(con, provider, cap)
        new_spent = float(row["spent_usd"]) + float(actual)
        cap_val = row["cap_usd"]
        con.execute(
            "UPDATE spend SET spent_usd=? WHERE provider=? AND month=?",
            (new_spent, provider, month),
        )
        if cap_val is not None and float(cap_val) > 0:
            ratio = new_spent / float(cap_val)
            if ratio >= 1.0:
                models = [
                    n
                    for n, s in settings.enabled_models().items()
                    if s["provider"] == provider
                ]
                for m in models:
                    con.execute(
                        "UPDATE model_stats SET available=0 WHERE model=?",
                        (m,),
                    )
            if ratio >= 0.8:
                existing = con.execute(
                    """
                    SELECT id FROM events
                     WHERE kind='spend_alert' AND model=? AND body LIKE ?
                     LIMIT 1
                    """,
                    (provider, f"%{month}%"),
                ).fetchone()
                if not existing:
                    alert = True
                    con.execute(
                        "INSERT INTO events (task_id, model, kind, body, ts) VALUES (?,?,?,?,?)",
                        (
                            task_id,
                            provider,
                            "spend_alert",
                            f"{provider} spend at {ratio:.0%} of cap for {month} "
                            f"(spent={new_spent}, cap={cap_val})",
                            time.time(),
                        ),
                    )
        out = {"spent": new_spent, "cap": cap_val, "alert": alert}
    return out


def provider_hard_blocked(provider: str, db_path: Optional[str] = None) -> bool:
    """True if the latest provider event is an explicit unavailable block (e.g. 403 credits)."""
    con = db.connect(db_path)
    try:
        row = con.execute(
            """
            SELECT kind FROM events
             WHERE kind IN ('provider_unavailable', 'provider_available')
               AND model=?
             ORDER BY ts DESC, id DESC
             LIMIT 1
            """,
            (provider,),
        ).fetchone()
        return bool(row and row["kind"] == "provider_unavailable")
    finally:
        con.close()


def mark_provider_unavailable(
    provider: str,
    reason: str,
    task_id: int = 0,
    db_path: Optional[str] = None,
) -> None:
    """Mark every model for this provider unavailable. Does not increment failures."""
    db.set_provider_available(provider, False, db_path=db_path)
    db.post_event(
        task_id,
        provider,
        "provider_unavailable",
        reason,
        db_path=db_path,
        touch_task=False,
    )


def mark_provider_available(
    provider: str,
    reason: str = "marked available",
    task_id: int = 0,
    db_path: Optional[str] = None,
) -> None:
    """Clear a hard block and re-enable models unless they are over cap or zero-spend locked."""
    db.post_event(
        task_id,
        provider,
        "provider_available",
        reason,
        db_path=db_path,
        touch_task=False,
    )
    restore_availability_for_new_month(db_path=db_path)


def restore_availability_for_new_month(db_path: Optional[str] = None) -> None:
    """Re-enable models whose provider is under cap, unless hard-blocked or zero-spend locked."""
    settings = get_settings()
    month = month_key()
    from hub.config import is_bridge_model, is_paid_provider

    with db.transaction(db_path) as con:
        for name, stats in settings.enabled_models().items():
            if is_bridge_model(name):
                # Bridge models are claim-tied (copilot: block-tied), not spend-locked.
                db._sync_bridge_availability_on(con, name)
                continue
            provider = stats["provider"]
            if provider == "local" or stats["cap_type"] == "none":
                continue
            cap = settings.cap_for(provider)
            row = con.execute(
                "SELECT * FROM spend WHERE provider=? AND month=?",
                (provider, month),
            ).fetchone()
            # Compare against the configured cap, not the one stored when the row was made.
            spent = float(row["spent_usd"]) if row is not None else 0.0
            over = cap is not None and spent >= cap
            daily_cap = settings.daily_cap_for(provider)
            if not over and daily_cap is not None:
                day = day_key()
                drow = con.execute(
                    "SELECT * FROM daily_spend WHERE provider=? AND day=?",
                    (provider, day),
                ).fetchone()
                dspent = float(drow["spent"]) if drow is not None else 0.0
                over = dspent >= daily_cap
            locked = db._provider_blocked_on(con, provider) or over or (settings.zero_spend and is_paid_provider(stats))
            con.execute(
                "UPDATE model_stats SET available=? WHERE model=?",
                (0 if locked else 1, name),
            )


def guard_call(
    provider: str,
    cap_type: str,
    estimate: float,
    db_path: Optional[str] = None,
) -> None:
    """Rate-limit + budget check before an outbound model call."""
    check_rate_limit()
    check_provider_rate_limit(provider)
    check_daily_budget(provider, estimate, db_path)
    check_budget(provider, cap_type, estimate, db_path)
