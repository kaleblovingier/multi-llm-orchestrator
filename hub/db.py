"""SQLite blackboard: tasks, events, model_stats, spend. WAL mode."""

from __future__ import annotations

import json
import re
import sqlite3
import time
from contextlib import contextmanager
from typing import Any, Iterator, Optional

from hub.config import (
    AGENT_MODELS,
    AUTOMATIC_WRAPPERS,
    MODELS,
    get_settings,
    is_bridge_model,
    resolve_lease_seconds,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT,
    tags TEXT,
    needs_json TEXT,
    status TEXT,
    claimed_by TEXT,
    claimed_at REAL,
    updated_at REAL,
    attempts INTEGER DEFAULT 0,
    result TEXT,
    lease_until REAL,
    lease_seconds REAL,
    created_by TEXT,
    description TEXT,
    priority INTEGER DEFAULT 0,
    depends_on TEXT
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER,
    model TEXT,
    kind TEXT,
    body TEXT,
    ts REAL
);
CREATE TABLE IF NOT EXISTS model_stats (
    model TEXT PRIMARY KEY,
    failures INTEGER DEFAULT 0,
    successes INTEGER DEFAULT 0,
    avg_latency REAL DEFAULT 0,
    accuracy REAL DEFAULT 0,
    available INTEGER DEFAULT 1
);
CREATE TABLE IF NOT EXISTS spend (
    provider TEXT,
    month TEXT,
    spent_usd REAL DEFAULT 0,
    cap_usd REAL,
    PRIMARY KEY (provider, month)
);
CREATE TABLE IF NOT EXISTS daily_spend (
    provider TEXT,
    day TEXT,
    spent REAL DEFAULT 0,
    cap REAL,
    PRIMARY KEY (provider, day)
);
CREATE TABLE IF NOT EXISTS model_outcomes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER,
    model TEXT,
    tag TEXT,
    success INTEGER,
    rating INTEGER,
    note TEXT,
    created_at REAL
);
CREATE TABLE IF NOT EXISTS meetings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    topic TEXT,
    status TEXT,
    speakers TEXT,
    round INTEGER,
    max_rounds INTEGER,
    created_at REAL
);
CREATE TABLE IF NOT EXISTS meeting_turns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    meeting_id INTEGER,
    round INTEGER,
    speaker TEXT,
    body TEXT,
    task_id INTEGER,
    created_at REAL
);
"""


def connect(db_path: Optional[str] = None) -> sqlite3.Connection:
    path = db_path or get_settings().db_path
    con = sqlite3.connect(path, timeout=30, check_same_thread=False, isolation_level=None)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA busy_timeout=30000")
    con.execute("PRAGMA foreign_keys=ON")
    con.row_factory = sqlite3.Row
    return con


@contextmanager
def transaction(db_path: Optional[str] = None) -> Iterator[sqlite3.Connection]:
    con = connect(db_path)
    try:
        con.execute("BEGIN IMMEDIATE")
        yield con
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise
    finally:
        con.close()


def init(db_path: Optional[str] = None) -> None:
    settings = get_settings()
    path = db_path or settings.db_path
    con = connect(path)
    try:
        ensure_schema(con)
        now_models = settings.enabled_models()
        from hub.config import is_paid_provider

        for name, stats in now_models.items():
            cap = settings.cap_for(stats["provider"])
            paid_locked = is_paid_provider(stats) and (
                settings.zero_spend or (cap is not None and cap <= 0)
            )
            available = 0 if (paid_locked or is_bridge_model(name)) else 1
            con.execute(
                """
                INSERT INTO model_stats (model, failures, successes, avg_latency, accuracy, available)
                VALUES (?, 0, 0, 0, ?, ?)
                ON CONFLICT(model) DO NOTHING
                """,
                (name, stats["accuracy"], available),
            )
            if paid_locked and not is_bridge_model(name):
                con.execute("UPDATE model_stats SET available=0 WHERE model=?", (name,))
        _sync_bridge_availability_on(con)
        con.close()
    except Exception:
        con.close()
        raise


def ensure_schema(con: sqlite3.Connection) -> None:
    """Create tables and add any new columns to an existing blackboard.db."""
    con.executescript(SCHEMA)
    cols = {row[1] for row in con.execute("PRAGMA table_info(tasks)")}
    if "lease_until" not in cols:
        con.execute("ALTER TABLE tasks ADD COLUMN lease_until REAL")
    if "lease_seconds" not in cols:
        con.execute("ALTER TABLE tasks ADD COLUMN lease_seconds REAL")
    for col, kind in (
        ("created_by", "TEXT"),
        ("description", "TEXT"),
        ("priority", "INTEGER DEFAULT 0"),
        ("depends_on", "TEXT"),
    ):
        if col not in cols:
            con.execute(f"ALTER TABLE tasks ADD COLUMN {col} {kind}")
    stat_cols = {row[1] for row in con.execute("PRAGMA table_info(model_stats)")}
    if "last_poll_at" not in stat_cols:
        con.execute("ALTER TABLE model_stats ADD COLUMN last_poll_at REAL")


def record_wrapper_poll(model: str, db_path: Optional[str] = None) -> None:
    """Remember that this model's wrapper just asked the hub for work."""
    if not model:
        return
    now = time.time()
    con = connect(db_path)
    try:
        con.execute(
            "UPDATE model_stats SET last_poll_at=? WHERE model=?",
            (now, model),
        )
    finally:
        con.close()


def apply_wrapper_liveness(models: dict[str, dict[str, Any]], now: float | None = None) -> dict[str, dict[str, Any]]:
    """Mark an automatic wrapper unavailable when it has gone quiet past the stale window.

    A null last_poll_at means we have not seen a poll since this column existed,
    so leave the stored availability alone. Manual bridges stay claim-tied.
    """
    stale = float(get_settings().stale_seconds)
    now = time.time() if now is None else now
    for name, entry in models.items():
        if name not in AUTOMATIC_WRAPPERS:
            continue
        last = entry.get("last_poll_at")
        if last is None:
            continue
        if now - float(last) > stale:
            entry["available"] = 0
            entry["wrapper_silent"] = True
    return models


def _sync_bridge_availability_on(con: sqlite3.Connection, model: str | None = None) -> None:
    names = [model] if model else list(_bridge_model_names())
    for name in names:
        if not is_bridge_model(name):
            continue
        if name in AGENT_MODELS:
            # A wrapper also runs it (copilot), so idle isn't unavailable; only a provider block is.
            available = not _provider_blocked_on(con, MODELS[name]["provider"])
        else:
            available = con.execute(
                "SELECT 1 FROM tasks WHERE status='claimed' AND claimed_by=? LIMIT 1",
                (name,),
            ).fetchone() is not None
        # Ensure a stats row exists so status views can show the model.
        con.execute(
            """
            INSERT INTO model_stats (model, failures, successes, avg_latency, accuracy, available)
            VALUES (?, 0, 0, 0, 0, ?)
            ON CONFLICT(model) DO UPDATE SET available = excluded.available
            """,
            (name, 1 if available else 0),
        )


def _provider_blocked_on(con: sqlite3.Connection, provider: str) -> bool:
    """True while the provider's latest block event is provider_unavailable (not yet cleared)."""
    ev = con.execute(
        """
        SELECT kind FROM events
         WHERE kind IN ('provider_unavailable', 'provider_available')
           AND model=?
         ORDER BY ts DESC, id DESC
         LIMIT 1
        """,
        (provider,),
    ).fetchone()
    return bool(ev) and ev["kind"] == "provider_unavailable"


def _bridge_model_names() -> list[str]:
    from hub.config import BRIDGE_MODELS

    return list(BRIDGE_MODELS)


def sync_bridge_availability(model: str | None = None, db_path: Optional[str] = None) -> None:
    """Mark a manual bridge model available only while it holds a claimed task (see above for copilot)."""
    with transaction(db_path) as con:
        _sync_bridge_availability_on(con, model)


def row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {k: row[k] for k in row.keys()}


def create_task(
    title: str,
    tags: str = "",
    needs_json: str = "{}",
    db_path: Optional[str] = None,
    description: str = "",
    created_by: Optional[str] = None,
    priority: int = 0,
    depends_on: Optional[list[int]] = None,
) -> dict[str, Any]:
    with transaction(db_path) as con:
        return _insert_task_on(con, title, tags, needs_json, description, created_by, priority, depends_on)


def _insert_task_on(
    con: sqlite3.Connection,
    title: str,
    tags: str = "",
    needs_json: str = "{}",
    description: str = "",
    created_by: Optional[str] = None,
    priority: int = 0,
    depends_on: Optional[list[int]] = None,
) -> dict[str, Any]:
    cur = con.execute(
        """
        INSERT INTO tasks (title, tags, needs_json, status, claimed_by, claimed_at,
                           updated_at, attempts, result, description, created_by,
                           priority, depends_on)
        VALUES (?, ?, ?, 'open', NULL, NULL, ?, 0, NULL, ?, ?, ?, ?)
        """,
        (title, tags, needs_json, time.time(), description, created_by, priority, json.dumps(depends_on or [])),
    )
    row = con.execute("SELECT * FROM tasks WHERE id=?", (cur.lastrowid,)).fetchone()
    return row_to_dict(row)  # type: ignore[return-value]


def get_task(task_id: int, db_path: Optional[str] = None) -> dict[str, Any] | None:
    con = connect(db_path)
    try:
        return row_to_dict(con.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone())
    finally:
        con.close()


def list_tasks(
    status: Optional[str] = None,
    limit: int = 50,
    db_path: Optional[str] = None,
) -> list[dict[str, Any]]:
    con = connect(db_path)
    try:
        if status:
            rows = con.execute(
                "SELECT * FROM tasks WHERE status=? ORDER BY id DESC LIMIT ?",
                (status, limit),
            ).fetchall()
        else:
            rows = con.execute(
                "SELECT * FROM tasks ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [row_to_dict(r) for r in rows]  # type: ignore[misc]
    finally:
        con.close()


def task_status_counts(db_path: Optional[str] = None) -> dict[str, int]:
    counts: dict[str, int] = {"open": 0, "claimed": 0, "done": 0, "failed": 0, "canceled": 0}
    con = connect(db_path)
    try:
        rows = con.execute(
            "SELECT status, COUNT(*) AS count FROM tasks GROUP BY status"
        ).fetchall()
        for r in rows:
            if r["status"] is not None:
                counts[str(r["status"])] = int(r["count"])
        return counts
    finally:
        con.close()


def get_dashboard_snapshot(
    tasks_limit: int = 20,
    day: Optional[str] = None,
    db_path: Optional[str] = None,
) -> tuple[
    dict[str, int],
    dict[str, dict[str, Any]],
    list[dict[str, Any]],
    list[dict[str, Any]],
]:
    """Read queue counts, model stats, recent tasks, and daily spend in one WAL read snapshot."""
    counts: dict[str, int] = {"open": 0, "claimed": 0, "done": 0, "failed": 0}
    con = connect(db_path)
    try:
        con.execute("BEGIN")
        count_rows = con.execute(
            "SELECT status, COUNT(*) AS count FROM tasks GROUP BY status"
        ).fetchall()
        for r in count_rows:
            if r["status"] is not None:
                counts[str(r["status"])] = int(r["count"])

        model_rows = con.execute(
            "SELECT model, failures, successes, avg_latency, accuracy, available, last_poll_at FROM model_stats ORDER BY model ASC"
        ).fetchall()
        models = apply_wrapper_liveness({str(r["model"]): row_to_dict(r) for r in model_rows})  # type: ignore[misc]

        task_rows = con.execute(
            """
            SELECT id, title, tags, status, claimed_by, claimed_at, updated_at, attempts
              FROM tasks
             ORDER BY id DESC
             LIMIT ?
            """,
            (int(tasks_limit),),
        ).fetchall()

        if day is not None:
            daily_rows = con.execute(
                """
                SELECT provider, day, spent, cap
                  FROM daily_spend
                 WHERE day=?
                 ORDER BY provider ASC
                """,
                (day,),
            ).fetchall()
        else:
            daily_rows = []
        con.execute("COMMIT")
        return (
            counts,
            models,
            [row_to_dict(r) for r in task_rows],  # type: ignore[misc]
            [row_to_dict(r) for r in daily_rows],  # type: ignore[misc]
        )
    except Exception:
        con.execute("ROLLBACK")
        raise
    finally:
        con.close()


def get_task_with_events(
    task_id: int,
    events_limit: int = 50,
    db_path: Optional[str] = None,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """Read a task and its most recent events from a single WAL read snapshot."""
    con = connect(db_path)
    try:
        con.execute("BEGIN")
        task_row = con.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        event_rows = con.execute(
            "SELECT * FROM events WHERE task_id=? ORDER BY ts DESC, id DESC LIMIT ?",
            (task_id, events_limit),
        ).fetchall()
        con.execute("COMMIT")
        return row_to_dict(task_row), [row_to_dict(r) for r in event_rows]  # type: ignore[misc]
    except Exception:
        con.execute("ROLLBACK")
        raise
    finally:
        con.close()


def get_task_context_snapshot(
    task_id: int,
    events_limit: int = 50,
    findings_limit: int = 20,
    db_path: Optional[str] = None,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]], list[dict[str, Any]]]:
    """Read a task, its events, and cross-task findings in one WAL read snapshot."""
    con = connect(db_path)
    try:
        con.execute("BEGIN")
        task_row = con.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        event_rows = con.execute(
            "SELECT * FROM events WHERE task_id=? ORDER BY ts DESC, id DESC LIMIT ?",
            (task_id, events_limit),
        ).fetchall()
        finding_rows = con.execute(
            """
            SELECT * FROM events
             WHERE kind IN ('result', 'finding')
               AND task_id != ?
             ORDER BY ts DESC, id DESC
             LIMIT ?
            """,
            (task_id, findings_limit),
        ).fetchall()
        con.execute("COMMIT")
        return (
            row_to_dict(task_row),
            [row_to_dict(r) for r in event_rows],  # type: ignore[misc]
            [row_to_dict(r) for r in finding_rows],  # type: ignore[misc]
        )
    except Exception:
        con.execute("ROLLBACK")
        raise
    finally:
        con.close()


_DEPENDENCIES = (
    "SELECT d.id, d.status, d.claimed_by, d.result"
    "  FROM tasks t, json_each(COALESCE(t.depends_on, '[]')) dep JOIN tasks d ON d.id = dep.value"
    " WHERE t.id=? ORDER BY dep.key"
)


def get_dependencies(task_id: int, db_path: Optional[str] = None) -> list[dict[str, Any]]:
    """The tasks this one depends on, in depends_on order, each with its status and full result."""
    con = connect(db_path)
    try:
        rows = con.execute(_DEPENDENCIES, (task_id,)).fetchall()
        return [row_to_dict(r) for r in rows]  # type: ignore[misc]
    finally:
        con.close()


# True for a task with a dependency that hasn't settled (done, failed or canceled): a dead child
# mustn't block its synthesis forever, which then says who is missing.
_UNMET_DEPS = """EXISTS (
    SELECT 1 FROM json_each(COALESCE(tasks.depends_on, '[]')) dep
     WHERE NOT EXISTS (SELECT 1 FROM tasks d WHERE d.id = dep.value
                          AND d.status IN ('done', 'failed', 'canceled')))"""


def list_open_tasks(db_path: Optional[str] = None, max_attempts: Optional[int] = None) -> list[dict[str, Any]]:
    """Claimable tasks: open, unblocked, highest priority first, then oldest."""
    settings = get_settings()
    limit = settings.max_attempts if max_attempts is None else max_attempts
    con = connect(db_path)
    try:
        rows = con.execute(
            f"SELECT * FROM tasks WHERE status='open' AND attempts < ? AND NOT {_UNMET_DEPS}"
            " ORDER BY priority DESC, id ASC",
            (limit,),
        ).fetchall()
        return [row_to_dict(r) for r in rows]  # type: ignore[misc]
    finally:
        con.close()


def count_blocked_tasks(db_path: Optional[str] = None) -> int:
    """Open tasks still waiting on a dependency."""
    con = connect(db_path)
    try:
        return int(con.execute(f"SELECT COUNT(*) FROM tasks WHERE status='open' AND {_UNMET_DEPS}").fetchone()[0])
    finally:
        con.close()


def cancel_task(task_id: int, by: str = "admin", db_path: Optional[str] = None) -> dict[str, Any] | None:
    """Cancel an open or claimed task; None if it isn't open or claimed."""
    now = time.time()
    with transaction(db_path) as con:
        row = con.execute(
            "SELECT claimed_by FROM tasks WHERE id=? AND status IN ('open', 'claimed')",
            (task_id,),
        ).fetchone()
        if not row:
            return None
        con.execute(
            "UPDATE tasks SET status='canceled', updated_at=?, lease_until=NULL, lease_seconds=NULL WHERE id=?",
            (now, task_id),
        )
        con.execute(
            "INSERT INTO events (task_id, model, kind, body, ts) VALUES (?,?,?,?,?)",
            (task_id, by, "canceled", f"canceled by {by}", now),
        )
        if is_bridge_model(row["claimed_by"]):
            _sync_bridge_availability_on(con, row["claimed_by"])
        _advance_meeting_on(con, task_id, "[skipped: canceled]")
        out = con.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    return row_to_dict(out)


def claim(
    model: str,
    task_id: int,
    db_path: Optional[str] = None,
    lease_seconds: float | None = None,
) -> dict[str, Any] | None:
    """Atomic claim: one UPDATE, succeed only if exactly one row changed."""
    settings = get_settings()
    now = time.time()
    lease = resolve_lease_seconds(model, lease_seconds)
    lease_until = now + lease
    with transaction(db_path) as con:
        cur = con.execute(
            """
            UPDATE tasks
               SET status='claimed',
                   claimed_by=?,
                   claimed_at=?,
                   updated_at=?,
                   lease_until=?,
                   lease_seconds=?
             WHERE id=(
                 SELECT id FROM tasks
                  WHERE id=? AND status='open' AND attempts < ?
                  LIMIT 1
             ) AND status='open'
            """,
            (model, now, now, lease_until, lease, task_id, settings.max_attempts),
        )
        if cur.rowcount != 1:
            return None
        con.execute(
            "INSERT INTO events (task_id, model, kind, body, ts) VALUES (?,?,?,?,?)",
            (task_id, model, "claimed", f"claimed by {model}", now),
        )
        if is_bridge_model(model):
            _sync_bridge_availability_on(con, model)
        row = con.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    return row_to_dict(row)


def heartbeat(task_id: int, model: str | None = None, db_path: Optional[str] = None) -> dict[str, Any] | None:
    """Refresh updated_at and extend lease_until by the claim's lease_seconds."""
    now = time.time()
    with transaction(db_path) as con:
        row = con.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        if not row or row["status"] != "claimed":
            return None
        if model and row["claimed_by"] != model:
            return None
        settings = get_settings()
        raw_lease = row["lease_seconds"] if "lease_seconds" in row.keys() else None
        if raw_lease:
            lease = float(raw_lease)
        elif is_bridge_model(row["claimed_by"]):
            lease = resolve_lease_seconds(row["claimed_by"], None)
        else:
            lease = resolve_lease_seconds(row["claimed_by"] or "stub", None)
        lease_until = now + lease
        cur = con.execute(
            """
            UPDATE tasks SET updated_at=?, lease_until=?
             WHERE id=? AND status='claimed'
            """,
            (now, lease_until, task_id),
        )
        if cur.rowcount != 1:
            return None
        row = con.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    return row_to_dict(row)


def complete_task(
    task_id: int,
    result: str,
    model: str | None = None,
    db_path: Optional[str] = None,
) -> dict[str, Any] | None:
    now = time.time()
    with transaction(db_path) as con:
        params: tuple
        sql = "UPDATE tasks SET status='done', result=?, updated_at=?, lease_until=NULL, lease_seconds=NULL WHERE id=? AND status='claimed'"
        params = (result, now, task_id)
        if model:
            sql += " AND claimed_by=?"
            params = (result, now, task_id, model)
        # Need claimed_by before/after; read first if not given
        who = model
        if not who:
            who_row = con.execute(
                "SELECT claimed_by FROM tasks WHERE id=? AND status='claimed'",
                (task_id,),
            ).fetchone()
            who = who_row["claimed_by"] if who_row else None
        cur = con.execute(sql, params)
        if cur.rowcount != 1:
            return None
        _record_outcome(con, task_id, who, success=True)
        if who:
            _bump_success(con, who)
            if is_bridge_model(who):
                _sync_bridge_availability_on(con, who)
        con.execute(
            "INSERT INTO events (task_id, model, kind, body, ts) VALUES (?,?,?,?,?)",
            (task_id, who or "unknown", "result", (result or "")[:4000], now),
        )
        _check_synthesis_on(con, task_id, result, now)
        _advance_meeting_on(con, task_id, result)
        row = con.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    return row_to_dict(row)


def fail_task(
    task_id: int,
    model: str | None = None,
    db_path: Optional[str] = None,
) -> dict[str, Any] | None:
    """Record a failure. Reopen if attempts remain, else mark failed."""
    settings = get_settings()
    now = time.time()
    with transaction(db_path) as con:
        row = con.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        if not row or row["status"] not in ("claimed", "open"):
            return None
        if model and row["claimed_by"] and row["claimed_by"] != model:
            return None
        who = model or row["claimed_by"]
        if who:
            _bump_failure(con, who)
        # Only genuine failures increment attempts (claim itself does not).
        attempts = int(row["attempts"] or 0) + 1
        new_status = "failed" if attempts >= settings.max_attempts else "open"
        con.execute(
            """
            UPDATE tasks
               SET status=?, claimed_by=NULL, claimed_at=NULL, updated_at=?, attempts=?,
                   lease_until=NULL, lease_seconds=NULL
             WHERE id=?
            """,
            (new_status, now, attempts, task_id),
        )
        if new_status == "failed":
            _record_outcome(con, task_id, who, success=False)
            _advance_meeting_on(con, task_id, "[skipped: failed]")
        if is_bridge_model(who):
            _sync_bridge_availability_on(con, who)
        out = con.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    return row_to_dict(out)


def _advance_meeting_on(con: sqlite3.Connection, task_id: int, body: str) -> None:
    """If the task was a meeting turn, store body as what was said and give the floor to the next speaker."""
    from hub.meetings import advance_on  # hub.meetings imports this module

    advance_on(con, task_id, body)


LOW_OVERLAP = 0.15


def _words(text: str) -> set[str]:
    """Same word set as the dashboard's swarm overlap check: lowercase, alphanumeric runs of 3+."""
    return {w for w in re.split(r"[^a-z0-9]+", text.lower()) if len(w) >= 3}


# A child is cited as "#71", "task 71", or a list such as "tasks 70, 71 and #72". Same pattern as
# scripts/overlap_check.py, so the hub's flag and Codex's read-only report agree.
_CITATION = re.compile(
    r"(?:#\s*|\btasks?\s+(?:#\s*)?)"
    r"([0-9]+(?![\w]|\.[0-9])"
    r"(?:\s*(?:,\s*(?:and\s+)?|\band\b\s*|&\s*)"
    r"(?:#\s*)?[0-9]+(?![\w]|\.[0-9]))*)",
    re.IGNORECASE,
)


def _cited_ids(text: str) -> set[int]:
    return {int(n) for m in _CITATION.finditer(text) for n in re.findall(r"[0-9]+", m.group(1))}


def _check_synthesis_on(con: sqlite3.Connection, task_id: int, result: str, now: float) -> None:
    """Flag a synthesis that shares few words with its children (task #51 stored a drone plan instead),
    and, separately, one that doesn't name every child that answered: either can pass while the other fails."""
    deps = con.execute(_DEPENDENCIES, (task_id,)).fetchall()
    if not deps:
        return
    cited = _cited_ids(result or "")
    missing = [d["id"] for d in deps if d["status"] == "done" and (d["result"] or "").strip() and d["id"] not in cited]
    if missing:
        con.execute(
            "INSERT INTO events (task_id, model, kind, body, ts) VALUES (?,?,?,?,?)",
            (task_id, "hub", "synthesis_missing_citation", json.dumps({"missing": missing}), now),
        )
    mine, theirs = _words(result or ""), _words("\n".join(d["result"] or "" for d in deps))
    union = mine | theirs
    score = len(mine & theirs) / len(union) if union else 0.0
    if score < LOW_OVERLAP:
        body = json.dumps({"score": round(score, 3), "depends_on": [d["id"] for d in deps]})
        con.execute(
            "INSERT INTO events (task_id, model, kind, body, ts) VALUES (?,?,?,?,?)",
            (task_id, "hub", "synthesis_low_overlap", body, now),
        )


def release_claim(
    task_id: int,
    model: str | None = None,
    reason: str = "",
    db_path: Optional[str] = None,
) -> dict[str, Any] | None:
    """Return a claimed task to open without counting a model failure or attempt."""
    now = time.time()
    with transaction(db_path) as con:
        row = con.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        if not row or row["status"] != "claimed":
            return None
        if model and row["claimed_by"] and row["claimed_by"] != model:
            return None
        who = model or row["claimed_by"] or "hub"
        con.execute(
            """
            UPDATE tasks
               SET status='open', claimed_by=NULL, claimed_at=NULL, updated_at=?,
                   lease_until=NULL, lease_seconds=NULL
             WHERE id=? AND status='claimed'
            """,
            (now, task_id),
        )
        con.execute(
            "INSERT INTO events (task_id, model, kind, body, ts) VALUES (?,?,?,?,?)",
            (task_id, who, "released", reason or "released without failure", now),
        )
        if is_bridge_model(who):
            _sync_bridge_availability_on(con, who)
        out = con.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    return row_to_dict(out)


def post_event(
    task_id: int,
    model: str,
    kind: str,
    body: str,
    db_path: Optional[str] = None,
    touch_task: bool = True,
) -> dict[str, Any]:
    now = time.time()
    with transaction(db_path) as con:
        cur = con.execute(
            "INSERT INTO events (task_id, model, kind, body, ts) VALUES (?,?,?,?,?)",
            (task_id, model, kind, body, now),
        )
        event_id = cur.lastrowid
        if touch_task and task_id:
            con.execute("UPDATE tasks SET updated_at=? WHERE id=?", (now, task_id))
        row = con.execute("SELECT * FROM events WHERE id=?", (event_id,)).fetchone()
    return row_to_dict(row)  # type: ignore[return-value]


def recent_events(
    task_id: int,
    limit: int = 5,
    db_path: Optional[str] = None,
) -> list[dict[str, Any]]:
    con = connect(db_path)
    try:
        rows = con.execute(
            "SELECT * FROM events WHERE task_id=? ORDER BY ts DESC, id DESC LIMIT ?",
            (task_id, limit),
        ).fetchall()
        return [row_to_dict(r) for r in rows]  # type: ignore[misc]
    finally:
        con.close()


def recent_findings(
    exclude_task_id: int | None = None,
    limit: int = 20,
    db_path: Optional[str] = None,
) -> list[dict[str, Any]]:
    """Recent result/finding events from other tasks, newest first."""
    con = connect(db_path)
    try:
        if exclude_task_id is None:
            rows = con.execute(
                """
                SELECT * FROM events
                 WHERE kind IN ('result', 'finding')
                 ORDER BY ts DESC, id DESC
                 LIMIT ?
                """,
                (limit,),
            ).fetchall()
        else:
            rows = con.execute(
                """
                SELECT * FROM events
                 WHERE kind IN ('result', 'finding')
                   AND task_id != ?
                 ORDER BY ts DESC, id DESC
                 LIMIT ?
                """,
                (exclude_task_id, limit),
            ).fetchall()
        return [row_to_dict(r) for r in rows]  # type: ignore[misc]
    finally:
        con.close()


def get_model_stats(model: str, db_path: Optional[str] = None) -> dict[str, Any] | None:
    con = connect(db_path)
    try:
        return row_to_dict(con.execute("SELECT * FROM model_stats WHERE model=?", (model,)).fetchone())
    finally:
        con.close()


def set_model_available(model: str, available: bool, db_path: Optional[str] = None) -> None:
    with transaction(db_path) as con:
        con.execute(
            "UPDATE model_stats SET available=? WHERE model=?",
            (1 if available else 0, model),
        )


def set_provider_available(provider: str, available: bool, db_path: Optional[str] = None) -> None:
    from hub.config import get_settings

    models = [n for n, s in get_settings().enabled_models().items() if s["provider"] == provider]
    with transaction(db_path) as con:
        for m in models:
            con.execute(
                "UPDATE model_stats SET available=? WHERE model=?",
                (1 if available else 0, m),
            )


def all_model_stats(db_path: Optional[str] = None) -> dict[str, dict[str, Any]]:
    con = connect(db_path)
    try:
        rows = con.execute("SELECT * FROM model_stats").fetchall()
        models = {r["model"]: row_to_dict(r) for r in rows}  # type: ignore[misc]
        return apply_wrapper_liveness(models)
    finally:
        con.close()


def latest_provider_events(db_path: Optional[str] = None) -> dict[str, dict[str, Any]]:
    """Each provider's most recent provider_unavailable or provider_available event, by provider."""
    con = connect(db_path)
    try:
        rows = con.execute(
            "SELECT model, kind, body FROM events"
            " WHERE kind IN ('provider_unavailable', 'provider_available') ORDER BY ts, id"
        ).fetchall()
        return {r["model"]: row_to_dict(r) for r in rows}  # type: ignore[misc]  # later rows win
    finally:
        con.close()


def spend_summary(month: str, db_path: Optional[str] = None) -> list[dict[str, Any]]:
    con = connect(db_path)
    try:
        rows = con.execute(
            "SELECT * FROM spend WHERE month=? ORDER BY provider ASC",
            (month,),
        ).fetchall()
        return [row_to_dict(r) for r in rows]  # type: ignore[misc]
    finally:
        con.close()


def daily_spend_summary(day: str, db_path: Optional[str] = None) -> list[dict[str, Any]]:
    con = connect(db_path)
    try:
        rows = con.execute(
            "SELECT * FROM daily_spend WHERE day=? ORDER BY provider ASC",
            (day,),
        ).fetchall()
        return [row_to_dict(r) for r in rows]  # type: ignore[misc]
    finally:
        con.close()


def claimed_stale_tasks(stale_seconds: float, db_path: Optional[str] = None) -> list[dict[str, Any]]:
    """A claim is stale when its lease_until has passed, or (legacy) updated_at is older than stale_seconds."""
    now = time.time()
    cutoff = now - stale_seconds
    con = connect(db_path)
    try:
        rows = con.execute(
            """
            SELECT * FROM tasks
             WHERE status='claimed'
               AND (
                    (lease_until IS NOT NULL AND lease_until < ?)
                    OR (lease_until IS NULL AND updated_at < ?)
               )
            """,
            (now, cutoff),
        ).fetchall()
        return [row_to_dict(r) for r in rows]  # type: ignore[misc]
    finally:
        con.close()


def reap_task(task_id: int, db_path: Optional[str] = None) -> dict[str, Any] | None:
    """Mark a stale claimed task, increment failures, reopen or fail."""
    settings = get_settings()
    now = time.time()
    with transaction(db_path) as con:
        row = con.execute(
            "SELECT * FROM tasks WHERE id=? AND status='claimed'",
            (task_id,),
        ).fetchone()
        if not row:
            return None
        who = row["claimed_by"]
        if who:
            _bump_failure(con, who)
        attempts = int(row["attempts"] or 0) + 1
        new_status = "failed" if attempts >= settings.max_attempts else "open"
        con.execute(
            """
            UPDATE tasks
               SET status=?, claimed_by=NULL, claimed_at=NULL, updated_at=?, attempts=?,
                   lease_until=NULL, lease_seconds=NULL
             WHERE id=? AND status='claimed'
            """,
            (new_status, now, attempts, task_id),
        )
        if new_status == "failed":
            _record_outcome(con, task_id, who, success=False)
            _advance_meeting_on(con, task_id, "[skipped: failed]")
        # Also leave a stale marker event; the status itself is open or failed.
        con.execute(
            "INSERT INTO events (task_id, model, kind, body, ts) VALUES (?,?,?,?,?)",
            (
                task_id,
                who or "reaper",
                "stale",
                f"Lease expired (no heartbeat); marked stale then {new_status}",
                now,
            ),
        )
        if is_bridge_model(who):
            _sync_bridge_availability_on(con, who)
        out = con.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    return row_to_dict(out)


def list_recent_tasks(limit: int = 5, db_path: Optional[str] = None) -> list[dict[str, Any]]:
    con = connect(db_path)
    try:
        rows = con.execute(
            "SELECT * FROM tasks ORDER BY id DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
        return [row_to_dict(r) for r in rows]  # type: ignore[misc]
    finally:
        con.close()


def first_tag(tags: str | None) -> str:
    """A task's first tag, or 'general'. Tags are stored as a JSON list or a plain string."""
    try:
        items = json.loads(tags or "[]")
    except json.JSONDecodeError:
        items = (tags or "").split(",")
    if not isinstance(items, list):
        items = [items]
    first = str(items[0]).strip() if items else ""
    return first or "general"


def _record_outcome(con: sqlite3.Connection, task_id: int, model: str | None, success: bool) -> None:
    """One model_outcomes row per finished admin-created task (done or failed), under its first tag."""
    row = con.execute("SELECT tags, created_by FROM tasks WHERE id=?", (task_id,)).fetchone()
    # Any client can create tasks and pin them to its own model, so only admin tasks may move accuracy.
    if not row or row["created_by"] != "admin":
        return
    con.execute(
        "INSERT INTO model_outcomes (task_id, model, tag, success, created_at) VALUES (?,?,?,?,?)",
        (task_id, model, first_tag(row["tags"] if row else None), int(success), time.time()),
    )


def outcome_counts(db_path: Optional[str] = None) -> list[dict[str, Any]]:
    """Outcome totals per (model, tag): samples, successes, and ratings so far."""
    con = connect(db_path)
    try:
        rows = con.execute(
            """
            SELECT model, tag, COUNT(*) AS samples, SUM(success) AS successes,
                   COUNT(rating) AS rated, SUM(rating) AS rating_sum
              FROM model_outcomes
             WHERE model IS NOT NULL
             GROUP BY model, tag
            """
        ).fetchall()
        return [row_to_dict(r) for r in rows]  # type: ignore[misc]
    finally:
        con.close()


def rate_outcome(
    task_id: int,
    rating: int,
    note: str | None = None,
    db_path: Optional[str] = None,
) -> dict[str, Any] | None:
    """Set the rating (and the note, if given) on a finished task's outcome row."""
    with transaction(db_path) as con:
        row = con.execute(
            "SELECT id FROM model_outcomes WHERE task_id=? ORDER BY id DESC LIMIT 1",
            (task_id,),
        ).fetchone()
        if not row:
            return None
        con.execute(
            "UPDATE model_outcomes SET rating=?, note=COALESCE(?, note) WHERE id=?",
            (rating, note, row["id"]),
        )
        out = con.execute("SELECT * FROM model_outcomes WHERE id=?", (row["id"],)).fetchone()
    return row_to_dict(out)


def _bump_failure(con: sqlite3.Connection, model: str) -> None:
    con.execute(
        """
        INSERT INTO model_stats (model, failures, successes, avg_latency, accuracy, available)
        VALUES (?, 1, 0, 0, 0, 1)
        ON CONFLICT(model) DO UPDATE SET failures = failures + 1
        """,
        (model,),
    )


def _bump_success(con: sqlite3.Connection, model: str, latency: float | None = None) -> None:
    if latency is None:
        con.execute(
            """
            INSERT INTO model_stats (model, failures, successes, avg_latency, accuracy, available)
            VALUES (?, 0, 1, 0, 0, 1)
            ON CONFLICT(model) DO UPDATE SET successes = successes + 1
            """,
            (model,),
        )
        return
    con.execute(
        """
        INSERT INTO model_stats (model, failures, successes, avg_latency, accuracy, available)
        VALUES (?, 0, 1, ?, 0, 1)
        ON CONFLICT(model) DO UPDATE SET
            avg_latency = (avg_latency * successes + excluded.avg_latency) / (successes + 1),
            successes = successes + 1
        """,
        (model, latency),
    )
