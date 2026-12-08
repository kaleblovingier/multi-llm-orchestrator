"""Crew lounge: docs/LOUNGE.md sections for GET /lounge, dated notes for POST /lounge.

A note goes at the end of its author's `## ` section, or into a new section at
the end of the file (before any trailing blank lines). Both are pure inserts
made under an exclusive file lock, so everyone else's text stays byte-for-byte.
Anything that looks like a bearer token or an `sk-` key is redacted first.
"""

from __future__ import annotations

import contextlib
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import IO, Iterator

_HEADING = re.compile(r"^## (.*)$", re.M)
_SECRET = re.compile(r"(?i)\bbearer\s+\S+|\bsk-[A-Za-z0-9_\-]+")


def pacific_time(utc: datetime) -> datetime:
    """US Pacific wall-clock time for an aware UTC datetime."""
    # shortcut: US DST rules are hard-coded because this venv has no tzdata; use zoneinfo once it does.
    march8 = datetime(utc.year, 3, 8, 10, tzinfo=timezone.utc)  # 02:00 PST
    nov1 = datetime(utc.year, 11, 1, 9, tzinfo=timezone.utc)  # 02:00 PDT
    dst_start = march8 + timedelta(days=(6 - march8.weekday()) % 7)  # second Sunday in March
    dst_end = nov1 + timedelta(days=(6 - nov1.weekday()) % 7)  # first Sunday in November
    return utc + timedelta(hours=-7 if dst_start <= utc < dst_end else -8)


def parse_sections(text: str) -> list[dict[str, str]]:
    """Split on `## ` headings into [{"name", "body"}]; text before the first heading is skipped."""
    heads = list(_HEADING.finditer(text))
    ends = [h.start() for h in heads[1:]] + [len(text)]
    return [{"name": h.group(1).strip(), "body": text[h.end():end].strip()} for h, end in zip(heads, ends)]


def read_sections(path: Path) -> list[dict[str, str]]:
    """The lounge's sections, or [] when the file doesn't exist (never created here)."""
    if not path.is_file():
        return []
    return parse_sections(path.read_bytes().decode("utf-8-sig"))


def insert_note(text: str, author: str, note: str, stamp: str) -> str:
    """Insert a dated note after the last text of author's section (or a new last section)."""
    nl = "\r\n" if "\r\n" in text else "\n"
    block = f"_<{stamp} PT>_{nl}{nl}" + note.replace("\r\n", "\n").replace("\n", nl)
    heads = list(_HEADING.finditer(text))
    for i, head in enumerate(heads):
        if head.group(1).strip() == author:
            end = heads[i + 1].start() if i + 1 < len(heads) else len(text)
            at = len(text[:end].rstrip())
            return text[:at] + nl + nl + block + text[at:]
    at = len(text.rstrip())
    lead = nl + nl if at else ""
    return text[:at] + lead + f"## {author}{nl}{nl}" + block + (text[at:] or nl)


@contextlib.contextmanager
def locked(path: Path) -> Iterator[IO[bytes]]:
    """Open path for update under an exclusive lock; the OS drops it if the process dies."""
    with open(path, "r+b") as fh:
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)  # byte 0; retries for ~10 s, then OSError
            try:
                yield fh
            finally:
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fh, fcntl.LOCK_EX)
            yield fh


def add_note(path: Path, author: str, note: str, now: datetime | None = None) -> None:
    """Add a dated, redacted note to author's section, creating the file or section if needed."""
    stamp = pacific_time(now or datetime.now(timezone.utc)).strftime("%Y-%m-%d %H:%M")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch(exist_ok=True)
    with locked(path) as fh:
        text = fh.read().decode("utf-8")  # not utf-8-sig: a BOM must survive the rewrite
        new = insert_note(text, _SECRET.sub("[redacted]", author), _SECRET.sub("[redacted]", note), stamp)
        fh.seek(0)
        fh.write(new.encode("utf-8"))
        fh.truncate()
