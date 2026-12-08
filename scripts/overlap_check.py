#!/usr/bin/env python3
"""Report synthesis/child word overlap and citations from the blackboard, read-only."""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from collections.abc import Iterable
from contextlib import closing
from pathlib import Path

if __package__:
    from .backup_db import resolve_db_path
else:  # python scripts/overlap_check.py
    from backup_db import resolve_db_path


LOW_OVERLAP_THRESHOLD = 0.15
_CITATION = re.compile(
    r"(?:#\s*|\btasks?\s+(?:#\s*)?)"
    r"([0-9]+(?![\w]|\.[0-9])"
    r"(?:\s*(?:,\s*(?:and\s+)?|\band\b\s*|&\s*)"
    r"(?:#\s*)?[0-9]+(?![\w]|\.[0-9]))*)",
    re.IGNORECASE,
)


class OverlapError(Exception):
    """A fixed explanation that does not disclose database contents or paths."""


def _words(text: str | None) -> set[str]:
    # Match the dashboard's ASCII rule, including its treatment of numbers.
    return {word for word in re.split(r"[^a-z0-9]+", (text or "").lower()) if len(word) >= 3}


def jaccard_score(synthesis: str | None, child_results: Iterable[str | None]) -> float:
    synthesis_words = _words(synthesis)
    child_words: set[str] = set()
    for result in child_results:
        child_words.update(_words(result))
    union = synthesis_words | child_words
    return len(synthesis_words & child_words) / len(union) if union else 0.0


def _named_task_ids(synthesis: str | None) -> set[int]:
    named = set()
    for citation in _CITATION.finditer(synthesis or ""):
        for literal in re.findall(r"[0-9]+", citation.group(1)):
            # SQLite ids fit in 19 decimal digits; ignore arbitrary longer numbers.
            if len(literal) <= 19:
                named.add(int(literal))
    return named


def _valid_id(value: object) -> bool:
    return type(value) is int and 1 <= value <= 2**63 - 1


def _dependency_ids(raw: str | None) -> list[int]:
    try:
        ids = json.loads(raw) if raw else []
    except (ValueError, TypeError):
        raise OverlapError("Task dependencies are invalid.") from None
    if not isinstance(ids, list) or len(ids) > 50 or not all(_valid_id(task_id) for task_id in ids):
        raise OverlapError("Task dependencies are invalid.")
    return ids


def check_overlap(task_id: int, db_path: str | Path | None = None) -> dict:
    if not _valid_id(task_id):
        raise OverlapError("Task id must be a positive SQLite integer.")
    try:
        path = Path(db_path) if db_path is not None else resolve_db_path()
        # mode=ro cannot create a missing database and still observes committed WAL data.
        # immutable=1 would skip WAL handling, so it is deliberately not used.
        uri = path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=5)) as connection:
            connection.execute("BEGIN")  # One snapshot for the synthesis and all children.
            task = connection.execute(
                "SELECT result, depends_on FROM tasks WHERE id=?", (task_id,),
            ).fetchone()
            if task is None:
                raise OverlapError("Synthesis task was not found.")
            child_ids = _dependency_ids(task[1])
            children = {}
            if child_ids:
                placeholders = ",".join("?" for _child_id in child_ids)
                children = {
                    row[0]: {"status": row[1], "result": row[2]}
                    for row in connection.execute(
                        f"SELECT id, status, result FROM tasks WHERE id IN ({placeholders})", child_ids,
                    ).fetchall()
                }
                if any(child_id not in children for child_id in child_ids):
                    raise OverlapError("A dependency task was not found.")
            score = jaccard_score(task[0], (children[child_id]["result"] for child_id in child_ids))
    except (sqlite3.Error, OSError, ValueError):
        raise OverlapError("Could not read the local blackboard database.") from None
    named_ids = _named_task_ids(task[0])
    citations = []
    missing_citations = []
    missing_children = []
    for child_id in child_ids:
        child = children[child_id]
        result = child["result"]
        required = child["status"] == "done" and isinstance(result, str) and bool(result.strip())
        named = child_id in named_ids
        citations.append({"child_id": child_id, "named": named, "required": required})
        if not required:
            missing_children.append(child_id)
        elif not named:
            missing_citations.append(child_id)
    return {
        "task_id": task_id,
        "child_ids": child_ids,
        "score": score,
        "flag": "low_overlap" if score < LOW_OVERLAP_THRESHOLD else "ok",
        "citations": citations,
        "missing_citations": missing_citations,
        "missing_children": missing_children,
        "citation_flag": "missing_citations" if missing_citations else "citations_ok",
    }


def _task_id(value: str) -> int:
    try:
        task_id = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("must be a positive SQLite integer") from None
    if not _valid_id(task_id):
        raise argparse.ArgumentTypeError("must be a positive SQLite integer")
    return task_id


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("task_id", type=_task_id, help="Synthesis task id to check")
    parser.add_argument("--db", type=Path, default=None,
                        help="SQLite path (default: DB_PATH from environment/.env, or repo blackboard.db)")
    args = parser.parse_args(argv)
    try:
        report = check_overlap(args.task_id, args.db)
    except OverlapError as exc:
        print(f"Overlap check failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
