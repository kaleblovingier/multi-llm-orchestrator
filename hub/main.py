"""FastAPI hub: blackboard, router, spend guard, reaper."""

from __future__ import annotations

import json
import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse, JSONResponse, Response

from hub import db, lounge, meetings
from hub.auth import Client, require_admin, require_client
from hub.config import AGENT_MODELS, BRIDGE_CLIENT_ID, MODELS, get_settings, is_bridge_model
from hub.context import build_context
from hub.reaper import Reaper
from hub.refresh import SettingsReloader
from hub.router import _only_from_needs, explain_task, model_accuracy, pick_task_for_model
from hub.schemas import (
    ClaimRequest,
    EventCreate,
    FailRequest,
    FeedbackRequest,
    LoungeNote,
    MeetingCreate,
    ProviderUnavailableRequest,
    ReleaseRequest,
    ResultRequest,
    TaskCreate,
)
from hub.spend import (
    BudgetExceeded,
    RateLimited,
    day_key,
    mark_provider_available,
    mark_provider_unavailable,
    month_key,
    record_actual,
    restore_availability_for_new_month,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("hub")

_reaper = Reaper()
_settings_reloader = SettingsReloader()


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init()
    _reaper.db_path = get_settings().db_path
    _reaper.start()
    _settings_reloader.start()
    log.info("hub started db=%s", get_settings().db_path)
    try:
        yield
    finally:
        _settings_reloader.stop()
        _reaper.stop()


app = FastAPI(title="Multi-LLM Orchestrator Hub", version="0.2.0", lifespan=lifespan)

_DASHBOARD_HTML_PATH = Path(__file__).resolve().parent / "static" / "dashboard.html"


def _tags_to_str(tags: list[str] | str) -> str:
    if isinstance(tags, list):
        return json.dumps(tags)
    return tags or ""


def _with_accuracy(models: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Replace each model's stored accuracy with its blended accuracy object."""
    outcomes = db.outcome_counts()
    for name, entry in models.items():
        static = (MODELS.get(name) or {}).get("accuracy", entry.get("accuracy") or 0.0)
        entry["accuracy"] = model_accuracy(name, static, outcomes)
    return models


def _with_unavailable_reason(models: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Add the provider block's reason to each unavailable model; null when it isn't blocked."""
    latest = db.latest_provider_events()
    for name, entry in models.items():
        event = latest.get((MODELS.get(name) or {}).get("provider"))
        blocked = not entry.get("available") and event and event["kind"] == "provider_unavailable"
        if blocked:
            entry["unavailable_reason"] = event["body"]
        elif entry.get("wrapper_silent"):
            entry["unavailable_reason"] = "wrapper not polling"
        else:
            entry["unavailable_reason"] = None
    return models


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/dashboard", response_class=HTMLResponse)
def dashboard() -> HTMLResponse:
    return HTMLResponse(
        content=_DASHBOARD_HTML_PATH.read_text(encoding="utf-8"),
        headers={
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
        },
    )


@app.get("/dashboard/data")
def dashboard_data(
    limit: int = Query(default=20, ge=1, le=100),
    client: Client = Depends(require_admin),
) -> JSONResponse:
    settings = get_settings()
    restore_availability_for_new_month()
    today = day_key()
    counts, models, recent_tasks, daily_spend = db.get_dashboard_snapshot(
        tasks_limit=limit,
        day=today,
    )
    daily_by_provider = {str(r["provider"]): r for r in daily_spend if r.get("provider")}
    enabled = settings.enabled_models()
    for name, entry in models.items():
        meta = enabled.get(name) or MODELS.get(name) or {}
        provider = meta.get("provider")
        drow = daily_by_provider.get(provider) if provider else None
        configured_cap = settings.daily_cap_for(provider) if provider else None
        cap_val = (
            configured_cap
            if configured_cap is not None
            else (drow.get("cap") if drow else None)
        )
        entry["provider"] = provider or "unknown"
        entry["daily_calls_used"] = (
            float(drow["spent"]) if drow and drow.get("spent") is not None else 0.0
        )
        entry["daily_calls_cap"] = float(cap_val) if cap_val is not None else None
    return JSONResponse(
        content={
            "status": "ok",
            "generated_at": time.time(),
            "day": today,
            "zero_spend": settings.zero_spend,
            "summarizer": settings.summarizer,
            "gemini_free_tier": settings.gemini_free_tier,
            "gemini_configured": bool(settings.gemini_api_key),
            "tasks": counts,
            "models": _with_accuracy(models),
            "daily_spend": daily_spend,
            "recent_tasks": recent_tasks,
        },
        headers={"Cache-Control": "no-store"},
    )


@app.get("/status")
def status(client: Client = Depends(require_client)) -> dict[str, Any]:
    settings = get_settings()
    restore_availability_for_new_month()
    return {
        "status": "ok",
        "zero_spend": settings.zero_spend,
        "summarizer": settings.summarizer,
        "gemini_free_tier": settings.gemini_free_tier,
        "gemini_configured": bool(settings.gemini_api_key),
        "tasks": db.task_status_counts(),
        "blocked": db.count_blocked_tasks(),  # open tasks waiting on depends_on
        "models": _with_unavailable_reason(_with_accuracy(db.all_model_stats())),
        "spend": db.spend_summary(month_key()),
        "daily_spend": db.daily_spend_summary(day_key()),
    }


@app.get("/lounge")
def get_lounge(client: Client = Depends(require_admin)) -> dict[str, Any]:
    """Crew lounge sections from docs/LOUNGE.md (LOUNGE_PATH); never creates the file."""
    return {"sections": lounge.read_sections(Path(get_settings().lounge_path))}


@app.post("/lounge")
def post_lounge(body: LoungeNote, client: Client = Depends(require_admin)) -> dict[str, Any]:
    """Add a dated note to an author's lounge section; returns every section."""
    author, note = body.author.strip(), body.note.strip()
    if not author or not note:
        raise HTTPException(status_code=422, detail="author and note can't be blank")
    path = Path(get_settings().lounge_path)
    lounge.add_note(path, author, note)
    return {"sections": lounge.read_sections(path)}


@app.post("/meetings")
def create_meeting(body: MeetingCreate, client: Client = Depends(require_admin)) -> dict[str, Any]:
    """Start a meeting. Admin only: its turns are admin tasks, which the agent models take."""
    topic = body.topic.strip()
    if not topic:
        raise HTTPException(status_code=422, detail="topic can't be blank")
    enabled = get_settings().enabled_models()
    speakers = body.speakers or [s for s in meetings.DEFAULT_SPEAKERS if s in enabled]
    refused = [s for s in speakers if s not in meetings.SPEAKERS or s not in enabled]
    if refused or not speakers:
        raise HTTPException(
            status_code=422,
            detail=f"speakers must be enabled models from {sorted(meetings.SPEAKERS)}; refused: {refused}",
        )
    return meetings.create_meeting(topic, speakers, body.max_rounds)


@app.get("/meetings")
def list_meetings(
    limit: int = Query(default=20, ge=1, le=100),
    client: Client = Depends(require_admin),
) -> dict[str, Any]:
    return {"meetings": meetings.list_meetings(limit)}


@app.get("/meetings/{meeting_id}")
def get_meeting(meeting_id: int, client: Client = Depends(require_admin)) -> dict[str, Any]:
    meeting = meetings.get_meeting(meeting_id)
    if not meeting:
        raise HTTPException(status_code=404, detail="Meeting not found")
    return meeting


@app.get("/tasks")
def list_tasks(
    status: str | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    client: Client = Depends(require_client),
) -> dict[str, Any]:
    return {"tasks": db.list_tasks(status=status, limit=limit)}


@app.get("/tasks/{task_id}")
def get_task(
    task_id: int,
    events_limit: int = Query(default=20, ge=1, le=100),
    client: Client = Depends(require_client),
) -> dict[str, Any]:
    task, events_raw = db.get_task_with_events(task_id, events_limit=events_limit)
    if task is None:
        raise HTTPException(status_code=404, detail="Task not found")
    return {"task": task, "events": list(reversed(events_raw))}


@app.post("/tasks")
def create_task(body: TaskCreate, client: Client = Depends(require_client)) -> dict[str, Any]:
    # Agent models run file-reading agents, so only the admin client may hand them work.
    pinned_agents = AGENT_MODELS & (_only_from_needs(body.needs or {}) or set())
    if pinned_agents and not client.admin:
        raise HTTPException(
            status_code=403,
            detail=f"Only the admin client can create tasks for {', '.join(sorted(pinned_agents))}",
        )
    if body.priority and not client.admin:
        raise HTTPException(status_code=403, detail="Only the admin client can set priority")
    unknown = [dep for dep in body.depends_on if not db.get_task(dep)]
    if unknown:
        raise HTTPException(status_code=422, detail=f"depends_on has unknown task ids: {unknown}")
    task = db.create_task(
        title=body.title,
        tags=_tags_to_str(body.tags),
        needs_json=json.dumps(body.needs or {}),
        description=body.description,
        created_by=client.client_id,
        priority=body.priority,
        depends_on=body.depends_on,
    )
    db.post_event(task["id"], client.client_id, "created", body.title, touch_task=False)
    return task


@app.get("/tasks/{task_id}/scores")
def task_scores(task_id: int, client: Client = Depends(require_admin)) -> dict[str, Any]:
    """Routing Explainer: each model's score breakdown for this task and why any is left out."""
    task = db.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    return explain_task(task)


@app.post("/tasks/{task_id}/cancel")
def cancel_task(task_id: int, client: Client = Depends(require_admin)) -> dict[str, Any]:
    """Cancel an open or claimed task; a worker still holding it can't post a result."""
    if not db.get_task(task_id):
        raise HTTPException(status_code=404, detail="Task not found")
    task = db.cancel_task(task_id, by=client.client_id)
    if not task:
        raise HTTPException(status_code=409, detail="Only open or claimed tasks can be canceled")
    return task


@app.post("/tasks/{task_id}/feedback")
def task_feedback(
    task_id: int,
    body: FeedbackRequest,
    client: Client = Depends(require_admin),
) -> dict[str, Any]:
    """Rate a finished task 1-5; the router blends ratings into the model's accuracy."""
    task = db.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    if task["status"] not in ("done", "failed"):
        raise HTTPException(status_code=409, detail="Task is not finished")
    outcome = db.rate_outcome(task_id, body.rating, body.note)
    if not outcome:
        raise HTTPException(
            status_code=409,
            detail="Task has no recorded outcome (only admin-created tasks finished after the upgrade count)",
        )
    return outcome


def _model_for_claimed_task(client: Client, task_id: int) -> str | None:
    """Restrict non-admin updates to the caller's model, or a bridge claim."""
    if client.admin:
        return None
    if client.client_id == BRIDGE_CLIENT_ID:
        existing = db.get_task(task_id)
        if existing and is_bridge_model(existing.get("claimed_by")):
            return existing["claimed_by"]
    return client.client_id


@app.post("/tasks/claim")
def claim_task(body: ClaimRequest, client: Client = Depends(require_client)):
    if not client.can_act_as(body.model):
        raise HTTPException(status_code=403, detail="Token is not allowed to claim as this model")
    # Record the poll before routing, including when this poll returns 204.
    # Otherwise a wrapper that went silent could not make itself eligible again.
    db.record_wrapper_poll(body.model)
    task = pick_task_for_model(body.model)
    if not task:
        return Response(status_code=204)
    claimed = db.claim(body.model, task["id"], lease_seconds=body.lease_seconds)
    if not claimed:
        return Response(status_code=204)
    return claimed


@app.post("/tasks/{task_id}/heartbeat")
def heartbeat(task_id: int, client: Client = Depends(require_client)) -> dict[str, Any]:
    model = _model_for_claimed_task(client, task_id)
    row = db.heartbeat(task_id, model=model)
    if not row:
        raise HTTPException(status_code=409, detail="Task is not claimed by this model")
    return row


@app.post("/tasks/{task_id}/result")
def result(task_id: int, body: ResultRequest, client: Client = Depends(require_client)) -> dict[str, Any]:
    model = _model_for_claimed_task(client, task_id)
    row = db.complete_task(task_id, body.result, model=model)
    if not row:
        raise HTTPException(status_code=409, detail="Task is not claimed by this model")
    who = row.get("claimed_by") or client.client_id
    _record_task_spend(who, body.cost, task_id)
    return row


@app.post("/tasks/{task_id}/release")
def release(task_id: int, body: ReleaseRequest, client: Client = Depends(require_client)) -> dict[str, Any]:
    """Return a claimed task to open without counting a model failure (e.g. provider 403)."""
    model = _model_for_claimed_task(client, task_id)
    row = db.release_claim(task_id, model=model, reason=body.reason)
    if not row:
        raise HTTPException(status_code=409, detail="Task is not claimed by this model")
    return row


@app.post("/providers/{provider}/unavailable")
def provider_unavailable(
    provider: str,
    body: ProviderUnavailableRequest,
    client: Client = Depends(require_client),
) -> dict[str, Any]:
    settings = get_settings()
    models = [n for n, s in settings.enabled_models().items() if s["provider"] == provider]
    if not models:
        raise HTTPException(status_code=404, detail="Unknown provider")
    if not client.admin and not any(client.can_act_as(m) for m in models):
        raise HTTPException(status_code=403, detail="Token is not allowed to disable this provider")
    mark_provider_unavailable(provider, body.reason or "marked unavailable", task_id=0)
    return {"provider": provider, "available": False, "reason": body.reason}


@app.post("/providers/{provider}/available")
def provider_available(
    provider: str,
    client: Client = Depends(require_client),
) -> dict[str, Any]:
    settings = get_settings()
    models = [n for n, s in settings.enabled_models().items() if s["provider"] == provider]
    if not models:
        raise HTTPException(status_code=404, detail="Unknown provider")
    if not client.admin and not any(client.can_act_as(m) for m in models):
        raise HTTPException(status_code=403, detail="Token is not allowed to enable this provider")
    mark_provider_available(provider, "marked available", task_id=0)
    return {"provider": provider, "available": True}


@app.post("/tasks/{task_id}/fail")
def fail(task_id: int, body: FailRequest, client: Client = Depends(require_client)) -> dict[str, Any]:
    model = _model_for_claimed_task(client, task_id)
    existing = db.get_task(task_id)
    if not existing:
        raise HTTPException(status_code=404, detail="Task not found")
    who = model or existing.get("claimed_by") or client.client_id
    row = db.fail_task(task_id, model=who)
    if not row:
        raise HTTPException(status_code=409, detail="Task cannot be failed in its current state")
    db.post_event(task_id, who, "fail", body.error or "failed", touch_task=False)
    return row


@app.post("/events")
def create_event(body: EventCreate, client: Client = Depends(require_client)) -> dict[str, Any]:
    model = body.model or client.client_id
    if not client.can_act_as(model) and body.model:
        raise HTTPException(status_code=403, detail="Token is not allowed to post as this model")
    if body.task_id and not db.get_task(body.task_id):
        raise HTTPException(status_code=404, detail="Task not found")
    return db.post_event(body.task_id, model, body.kind, body.body)


@app.get("/tasks/{task_id}/context")
def task_context(
    task_id: int,
    window: int = Query(default=5, ge=1, le=50),
    client: Client = Depends(require_client),
) -> dict[str, Any]:
    payload = build_context(task_id, window=window)
    if payload["task"] is None:
        raise HTTPException(status_code=404, detail="Task not found")
    return payload


@app.exception_handler(BudgetExceeded)
async def budget_handler(_request, exc: BudgetExceeded):
    return JSONResponse(status_code=402, content={"detail": str(exc)})


@app.exception_handler(RateLimited)
async def rate_handler(_request, exc: RateLimited):
    return JSONResponse(status_code=429, content={"detail": str(exc)})


def _record_task_spend(model: str, cost: float, task_id: int) -> None:
    settings = get_settings()
    meta = settings.enabled_models().get(model)
    if not meta or cost <= 0:
        return
    try:
        record_actual(meta["provider"], meta["cap_type"], cost, task_id=task_id, model=model)
    except Exception:
        log.exception("failed to record spend for %s", model)


def run() -> None:
    import uvicorn

    settings = get_settings()
    uvicorn.run("hub.main:app", host=settings.host, port=settings.port, factory=False)


if __name__ == "__main__":
    run()
