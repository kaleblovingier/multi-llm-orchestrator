#!/usr/bin/env python3
"""WAL-safe SQLite backup for blackboard.db, keeping the newest 14 backups.

Never prints .env values or secrets.
"""

from __future__ import annotations

import argparse
import os
import re
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
_BACKUP_NAME_RE = re.compile(r"^blackboard-\d{8}-\d{4}\.db$")
DEFAULT_KEEP = 14


def _env_value(key: str, default: str = "", env_file: Path | None = None) -> str:
    """Read one .env key without printing it. Process env wins."""
    val = os.environ.get(key)
    if val:
        return val
    path = env_file or (_ROOT / ".env")
    if not path.is_file():
        return default
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        if k.strip() == key:
            return v.strip().strip('"').strip("'")
    return default


def resolve_db_path(env_file: Path | None = None) -> Path:
    raw = _env_value("DB_PATH", "blackboard.db", env_file=env_file) or "blackboard.db"
    path = Path(raw)
    if not path.is_absolute():
        path = _ROOT / path
    return path


def backup_db(
    db_path: Path | None = None,
    backup_dir: Path | None = None,
    keep: int = DEFAULT_KEEP,
    now: datetime | None = None,
) -> tuple[Path, list[Path]]:
    """Copy db_path via sqlite3.Connection.backup() and keep the newest `keep` backups."""
    src_path = Path(db_path) if db_path is not None else resolve_db_path()
    if not src_path.is_file():
        raise FileNotFoundError(f"database not found: {src_path}")

    dest_dir = Path(backup_dir) if backup_dir is not None else (_ROOT / "backups")
    dest_dir.mkdir(parents=True, exist_ok=True)

    stamp = (now or datetime.now()).strftime("%Y%m%d-%H%M")
    dest = dest_dir / f"blackboard-{stamp}.db"
    tmp_dest = dest.with_suffix(".db.tmp")

    src_con: sqlite3.Connection | None = None
    dst_con: sqlite3.Connection | None = None
    try:
        src_con = sqlite3.connect(str(src_path), timeout=30)
        dst_con = sqlite3.connect(str(tmp_dest), timeout=30)
        src_con.backup(dst_con)
    except Exception:
        if tmp_dest.exists():
            try:
                tmp_dest.unlink()
            except OSError:
                pass
        raise
    finally:
        if dst_con is not None:
            dst_con.close()
        if src_con is not None:
            src_con.close()

    os.replace(tmp_dest, dest)

    existing = sorted(
        (p for p in dest_dir.iterdir() if p.is_file() and _BACKUP_NAME_RE.match(p.name)),
        key=lambda p: p.name,
        reverse=True,
    )
    deleted: list[Path] = []
    if keep >= 0:
        for old in existing[keep:]:
            old.unlink()
            deleted.append(old)
    return dest, deleted


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Back up SQLite blackboard DB safely in WAL mode.")
    parser.add_argument("--db", type=Path, default=None, help="Path to source SQLite DB.")
    parser.add_argument("--backup-dir", type=Path, default=None, help="Directory for backups.")
    parser.add_argument("--keep", type=int, default=DEFAULT_KEEP, help="Number of backups to keep.")
    args = parser.parse_args(argv)

    try:
        dest, deleted = backup_db(db_path=args.db, backup_dir=args.backup_dir, keep=args.keep)
        print(f"backup_db ok: {dest} (pruned {len(deleted)} old)")
        return 0
    except Exception as exc:
        msg = str(exc).replace("\r", " ").replace("\n", " ").strip()
        print(f"backup_db FAILED: {exc.__class__.__name__}: {msg}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
