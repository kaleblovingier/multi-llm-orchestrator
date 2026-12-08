"""Utility scoring router. Uses task_needs; skips unavailable / over-cap models."""

from __future__ import annotations

import json
from typing import Any, Optional

from hub.config import AGENT_MODELS, PINNED_ONLY_MODELS, WEIGHTS, get_settings, is_bridge_model, is_paid_provider
from hub import db
from hub.refresh import maybe_reload
from hub.spend import provider_over_cap, restore_availability_for_new_month


def context_fit(model_context: float, needed_context: float) -> float:
    """0-1 score: how well this model's window fits the context the task needs."""
    if needed_context <= 0:
        return 1.0
    return min(1.0, model_context / needed_context)


def score_parts(stats: dict[str, Any], task_needs: dict[str, Any], live: dict[str, Any]) -> dict[str, float]:
    """Each weighted term of a model's score, the failure penalty, and the total."""
    needed = float(task_needs.get("context", 0.0) or 0.0)
    parts = {
        "context": WEIGHTS["context"] * context_fit(float(stats.get("context", 0.0)), needed),
        "cost": WEIGHTS["cost"] * (1.0 / (1.0 + float(stats.get("cost", 1.0)))),
        "latency": WEIGHTS["latency"] * (1.0 / (1.0 + float(stats.get("latency", 1.0)))),
        "accuracy": WEIGHTS["accuracy"] * float(live.get("accuracy", stats.get("accuracy", 0.0)) or 0.0),
    }
    # failures >= 3 (not > 3) halves the score
    penalty = 0.5 if int(live.get("failures", 0) or 0) >= 3 else 1.0
    subtotal = parts["context"] + parts["cost"] + parts["latency"] + parts["accuracy"]
    return {**parts, "failure_penalty": penalty, "total": subtotal * penalty}


def score_model(stats: dict[str, Any], task_needs: dict[str, Any], live: dict[str, Any]) -> float:
    return score_parts(stats, task_needs, live)["total"]


def accuracy_stats(rows: list[dict[str, Any]], static: float) -> dict[str, Any]:
    """Blend static and observed accuracy; the static weight fades out as samples reach 20."""
    samples = sum(r["samples"] for r in rows)
    success_rate = sum(r["successes"] or 0 for r in rows) / samples if samples else 0.0
    rated = sum(r["rated"] for r in rows)
    avg_rating = sum(r["rating_sum"] or 0 for r in rows) / rated if rated else None
    observed = 0.7 * success_rate + 0.3 * ((avg_rating - 1) / 4 if avg_rating is not None else success_rate)
    w = min(samples, 20) / 20
    return {
        "samples": samples,
        "success_rate": success_rate,
        "avg_rating": avg_rating,
        "effective": (1 - w) * static + w * observed,
    }


def model_accuracy(
    model: str,
    static: float,
    outcomes: list[dict[str, Any]],
    tag: str | None = None,
) -> dict[str, Any]:
    """A model's accuracy: from this tag's outcomes once it has 5+ samples, else from all of them."""
    mine = [r for r in outcomes if r["model"] == model]
    tagged = [r for r in mine if r["tag"] == tag]
    return accuracy_stats(tagged if sum(r["samples"] for r in tagged) >= 5 else mine, static)


def _parse_needs(needs_json: str | dict | None) -> dict[str, Any]:
    if isinstance(needs_json, dict):
        return needs_json
    if not needs_json:
        return {}
    try:
        data = json.loads(needs_json)
        return data if isinstance(data, dict) else {}
    except json.JSONDecodeError:
        return {}


def _only_from_needs(needs: dict[str, Any]) -> Optional[set[str]]:
    raw = needs.get("only") or needs.get("models")
    if not raw:
        return None
    if isinstance(raw, str):
        return {raw} if raw else None
    if isinstance(raw, (list, tuple, set)):
        return {str(x) for x in raw if x}
    return None


def route(
    task_needs: dict[str, Any] | str | None,
    db_path: Optional[str] = None,
    only: Optional[set[str]] = None,
    force_available: Optional[set[str]] = None,
    admin_task: bool = False,
    tag: str = "general",
) -> tuple[str | None, float]:
    """Pick the best-fit model that is available and under its provider cap.

    Accuracy is each model's effective accuracy for the task's tag: config
    accuracy blended with recorded outcomes and ratings (model_accuracy).

    Agent models (AGENT_MODELS: muse_code, hermes) are considered only when
    admin_task is True (the admin client created the task), since each runs an
    agent that can read local files.

    Bridge models (muse, copilot, claude_duet, perplexity) are ignored unless listed in
    force_available, so they never starve automatic wrappers. scores_for() is
    unchanged and still scores them. Pinned-only models (perplexity) also need
    the task's only list to name them.

    The stub is a test model: it wins only when no real model is eligible,
    even though its raw score beats qwen_local's.
    """
    return _pick(_evaluate(task_needs, db_path, only, force_available, admin_task, tag))


def _why_not(
    name: str,
    stats: dict[str, Any],
    live: dict[str, Any],
    only: Optional[set[str]],
    forced: set[str],
    admin_task: bool,
    db_path: Optional[str],
    explain: bool,
) -> str | None:
    """Why the router won't give this model the task, or None if it may (checks in route order)."""
    if only is not None and name not in only:
        return "not in the task's only list"
    if name in PINNED_ONLY_MODELS and only is None:
        return "manual model: takes only tasks pinned to it"
    if name in AGENT_MODELS and not admin_task:
        return "agent model: takes only admin-created tasks"
    if is_bridge_model(name) and name not in forced:
        return "bridge model: only a bridge claim picks it"
    if not int(live.get("available", 1) or 0) and name not in forced:
        if not explain:  # routing needs only the verdict; skip the extra spend lookups
            return "unavailable"
        if get_settings().zero_spend and is_paid_provider(stats):
            return "paid model, locked by ZERO_SPEND"
        return "over its spend cap" if provider_over_cap(stats["provider"], db_path) else "unavailable"
    # Bridge claims run on subscriptions Kaleb already pays for (no API
    # spend), so zero-spend caps don't block a model the bridge is claiming for.
    bridge_claim = is_bridge_model(name) and name in forced
    if not bridge_claim and provider_over_cap(stats["provider"], db_path):
        return "over its spend cap"
    return None


def _evaluate(
    task_needs: dict[str, Any] | str | None,
    db_path: Optional[str],
    only: Optional[set[str]],
    force_available: Optional[set[str]],
    admin_task: bool,
    tag: str,
    explain: bool = False,
) -> list[dict[str, Any]]:
    """Each enabled model's score breakdown, eligibility, and the reason when it's left out."""
    settings = get_settings()
    needs = _parse_needs(task_needs)
    constrained = _only_from_needs(needs)
    if only is not None and constrained is not None:
        only = set(only) & constrained
    elif constrained is not None:
        only = constrained
    forced = set(force_available or ())
    maybe_reload()
    restore_availability_for_new_month(db_path)
    live_all = db.all_model_stats(db_path)
    outcomes = db.outcome_counts(db_path)
    rows: list[dict[str, Any]] = []
    for name, stats in settings.enabled_models().items():
        live = live_all.get(name) or {"failures": 0, "available": 1, "accuracy": stats["accuracy"]}
        reason = _why_not(name, stats, live, only, forced, admin_task, db_path, explain)
        live = dict(live, accuracy=model_accuracy(name, stats["accuracy"], outcomes, tag)["effective"])
        rows.append({"model": name, "eligible": reason is None, "reason": reason, **score_parts(stats, needs, live)})
    return rows


def _pick(rows: list[dict[str, Any]]) -> tuple[str | None, float]:
    """The highest-scoring eligible model; the stub only when no real model is eligible."""
    best, best_s, stub_s = None, -1.0, None
    for row in rows:
        if not row["eligible"]:
            continue
        if row["model"] == "stub":
            stub_s = row["total"]
        elif row["total"] > best_s:
            best, best_s = row["model"], row["total"]
    if best is None and stub_s is not None:
        return "stub", stub_s
    return best, best_s


def explain_task(task: dict[str, Any], db_path: Optional[str] = None) -> dict[str, Any]:
    """The router's view of a task right now, for the dashboard's Routing Explainer."""
    admin_task = task.get("created_by") == "admin"
    tag = db.first_tag(task.get("tags"))
    rows = _evaluate(task.get("needs_json"), db_path, None, None, admin_task, tag, explain=True)
    winner, _ = _pick(rows)
    for row in rows:
        if row["model"] == "stub" and row["eligible"] and winner != "stub":
            row["eligible"], row["reason"] = False, "test model: used only when no real model is eligible"
    return {
        "task_id": task["id"],
        "status": task["status"],
        "tag": tag,
        "admin_task": admin_task,
        "winner": winner,
        "weights": WEIGHTS,
        "models": rows,
    }


def scores_for(task_needs: dict[str, Any] | str | None, db_path: Optional[str] = None) -> dict[str, float]:
    settings = get_settings()
    needs = _parse_needs(task_needs)
    live_all = db.all_model_stats(db_path)
    out: dict[str, float] = {}
    for name, stats in settings.enabled_models().items():
        live = live_all.get(name) or {"failures": 0, "available": 1, "accuracy": stats["accuracy"]}
        out[name] = score_model(stats, needs, live)
    return out


def pick_task_for_model(model: str, db_path: Optional[str] = None) -> dict[str, Any] | None:
    """Return the oldest open task this model would win, or None."""
    forced = {model} if is_bridge_model(model) else None
    for task in db.list_open_tasks(db_path):
        admin_task = task.get("created_by") == "admin"
        winner, _ = route(
            task.get("needs_json"),
            db_path,
            force_available=forced,
            admin_task=admin_task,
            tag=db.first_tag(task.get("tags")),
        )
        if winner == model:
            return task
    return None
