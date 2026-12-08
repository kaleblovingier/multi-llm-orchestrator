#!/usr/bin/env python3
"""In-place log rotation for logs/*.log (safe while Windows processes keep files open).

For each logs/*.log larger than max_bytes (default 5 MB), appends the oldest excess
bytes to logs/archive/<stem>-YYYYMMDD.log, truncates the live file in place to the
trailing keep_bytes (default 1 MB), and prunes archived logs older than keep_days
(default 7 days).
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_MAX_BYTES = 5 * 1024 * 1024
DEFAULT_KEEP_BYTES = 1 * 1024 * 1024
DEFAULT_KEEP_DAYS = 7
_CHUNK_SIZE = 64 * 1024
_ARCHIVE_NAME_RE = re.compile(r"^.+-(?P<ymd>\d{8})\.log$")


def _rotate_one(
    log_path: Path,
    archive_dir: Path,
    max_bytes: int,
    keep_bytes: int,
    date_stamp: str,
) -> Path | None:
    if log_path.stat().st_size <= max_bytes:
        return None
    with open(log_path, "r+b") as fh:
        size = fh.seek(0, os.SEEK_END)
        if size <= max_bytes:
            return None

        split_offset = max(0, size - keep_bytes)
        archive_dir.mkdir(parents=True, exist_ok=True)
        archive_path = archive_dir / f"{log_path.stem}-{date_stamp}.log"

        if split_offset > 0:
            fh.seek(0, os.SEEK_SET)
            remaining = split_offset
            with open(archive_path, "ab") as arch:
                while remaining > 0:
                    chunk = fh.read(min(_CHUNK_SIZE, remaining))
                    if not chunk:
                        break
                    arch.write(chunk)
                    remaining -= len(chunk)

        fh.seek(split_offset, os.SEEK_SET)
        tail = fh.read()
        fh.seek(0, os.SEEK_SET)
        fh.write(tail)
        fh.truncate(len(tail))
        fh.flush()
    return archive_path


def _prune_archives(archive_dir: Path, keep_days: int, now: datetime) -> list[Path]:
    if not archive_dir.is_dir():
        return []
    cutoff_date = now.date() - timedelta(days=keep_days)
    cutoff_ts = (now - timedelta(days=keep_days)).timestamp()
    deleted: list[Path] = []
    for item in sorted(archive_dir.glob("*.log")):
        if not item.is_file():
            continue
        match = _ARCHIVE_NAME_RE.match(item.name)
        should_delete = False
        if match:
            try:
                file_date = datetime.strptime(match.group("ymd"), "%Y%m%d").date()
                should_delete = file_date < cutoff_date
            except ValueError:
                should_delete = item.stat().st_mtime < cutoff_ts
        else:
            should_delete = item.stat().st_mtime < cutoff_ts
        if should_delete:
            item.unlink()
            deleted.append(item)
    return deleted


def rotate_logs(
    logs_dir: Path | None = None,
    max_bytes: int = DEFAULT_MAX_BYTES,
    keep_bytes: int = DEFAULT_KEEP_BYTES,
    keep_days: int = DEFAULT_KEEP_DAYS,
    now: datetime | None = None,
) -> tuple[list[Path], list[Path]]:
    """Rotate oversized logs/*.log in place and prune archives older than keep_days."""
    target_dir = Path(logs_dir) if logs_dir is not None else (_ROOT / "logs")
    if not target_dir.is_dir():
        return [], []

    current = now or datetime.now()
    date_stamp = current.strftime("%Y%m%d")
    archive_dir = target_dir / "archive"

    rotated: list[Path] = []
    for log_path in sorted(target_dir.glob("*.log")):
        if not log_path.is_file():
            continue
        try:
            if _rotate_one(log_path, archive_dir, max_bytes, keep_bytes, date_stamp) is not None:
                rotated.append(log_path)
        except PermissionError:
            print(f"rotate_logs WARN: skipped locked file {log_path.name}", file=sys.stderr)

    pruned = _prune_archives(archive_dir, keep_days, current)
    return rotated, pruned


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Rotate oversized logs/*.log files in place.")
    parser.add_argument("--logs-dir", type=Path, default=None, help="Directory containing *.log files.")
    parser.add_argument(
        "--max-mb",
        type=float,
        default=DEFAULT_MAX_BYTES / (1024 * 1024),
        help="Rotate logs larger than this size in MB.",
    )
    parser.add_argument(
        "--keep-mb",
        type=float,
        default=DEFAULT_KEEP_BYTES / (1024 * 1024),
        help="Trailing size in MB to keep in the live log.",
    )
    parser.add_argument(
        "--keep-days",
        type=int,
        default=DEFAULT_KEEP_DAYS,
        help="Days of archived logs to keep.",
    )
    args = parser.parse_args(argv)

    try:
        max_bytes = int(args.max_mb * 1024 * 1024)
        keep_bytes = int(args.keep_mb * 1024 * 1024)
        rotated, pruned = rotate_logs(
            logs_dir=args.logs_dir,
            max_bytes=max_bytes,
            keep_bytes=keep_bytes,
            keep_days=args.keep_days,
        )
        print(f"rotate_logs ok: rotated={len(rotated)} pruned={len(pruned)}")
        return 0
    except Exception as exc:
        msg = str(exc).replace("\r", " ").replace("\n", " ").strip()
        print(f"rotate_logs FAILED: {exc.__class__.__name__}: {msg}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
