#!/usr/bin/env python3
"""Exit 0 if KEY is set and non-empty in a .env file. Prints nothing about the value."""

from __future__ import annotations

import sys
from pathlib import Path


def key_set(env_path: Path, key: str) -> bool:
    if not env_path.is_file():
        return False
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        if k.strip() == key and v.strip().strip('"').strip("'"):
            return True
    return False


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        return 2
    key = args[0]
    path = Path(args[1]) if len(args) > 1 else Path(".env")
    return 0 if key_set(path, key) else 1


if __name__ == "__main__":
    raise SystemExit(main())
