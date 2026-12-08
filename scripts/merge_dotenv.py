#!/usr/bin/env python3
"""Merge KEY=value lines into a .env file without printing secrets.

Usage:
  python scripts/merge_dotenv.py --env .env --set KEY=value
  python scripts/merge_dotenv.py --env .env --from-file secrets.env
  python scripts/merge_dotenv.py --env .env --add-client id

--add-client generates a token and appends id:token to HUB_CLIENTS if missing.
Never prints token or key values.
"""

from __future__ import annotations

import argparse
import re
import secrets
import sys
from pathlib import Path

CLIENTS_RE = re.compile(r"^HUB_CLIENTS=(.*)$", re.M)


def parse_pairs(text: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip()
        if k:
            out.append((k, v))
    return out


def upsert(env_text: str, updates: dict[str, str]) -> str:
    lines = env_text.splitlines()
    seen: set[str] = set()
    new_lines: list[str] = []
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            new_lines.append(line)
            continue
        key = stripped.split("=", 1)[0].strip()
        if key in updates:
            new_lines.append(f"{key}={updates[key]}")
            seen.add(key)
        else:
            new_lines.append(line)
    for key, value in updates.items():
        if key not in seen:
            if new_lines and new_lines[-1].strip():
                new_lines.append("")
            new_lines.append(f"{key}={value}")
    return "\n".join(new_lines) + "\n"


def add_client(env_text: str, client_id: str, token: str | None = None) -> tuple[str, bool]:
    token = token or secrets.token_urlsafe(24)
    match = CLIENTS_RE.search(env_text)
    if not match:
        updated = upsert(env_text, {"HUB_CLIENTS": f"{client_id}:{token}"})
        return updated, True
    raw = match.group(1).strip()
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    ids = []
    for part in parts:
        cid = part.split(":", 1)[0].strip()
        ids.append(cid)
        if cid == client_id:
            return env_text, False
    parts.append(f"{client_id}:{token}")
    new_val = ",".join(parts)
    updated = CLIENTS_RE.sub(lambda _m: f"HUB_CLIENTS={new_val}", env_text, count=1)
    # Also set a named token env for known wrappers if missing.
    env_key = {"gemini": "GEMINI_TOKEN", "qwen_local": "HUB_TOKEN", "grokbot": "GROKBOT_TOKEN"}.get(client_id)
    if env_key and env_key not in {k for k, _ in parse_pairs(updated)}:
        if client_id != "qwen_local":
            updated = upsert(updated, {env_key: token})
    return updated, True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--env", type=Path, required=True)
    parser.add_argument("--from-file", type=Path)
    parser.add_argument("--set", action="append", default=[], dest="sets", metavar="KEY=VALUE")
    parser.add_argument("--add-client", action="append", default=[], dest="clients")
    parser.add_argument("--delete-from-file", action="store_true")
    args = parser.parse_args(argv)

    env_path: Path = args.env
    text = env_path.read_text(encoding="utf-8") if env_path.is_file() else ""
    updates: dict[str, str] = {}
    if args.from_file:
        updates.update(parse_pairs(args.from_file.read_text(encoding="utf-8")))
    for item in args.sets:
        if "=" not in item:
            print(f"invalid --set {item!r}: expected KEY=VALUE", file=sys.stderr)
            return 2
        k, v = item.split("=", 1)
        updates[k.strip()] = v
    if updates:
        text = upsert(text, updates)
        print(f"updated {len(updates)} key(s) in {env_path.name}")
    added = 0
    for client_id in args.clients:
        text, changed = add_client(text, client_id)
        if changed:
            added += 1
            print(f"added client {client_id}")
        else:
            print(f"client {client_id} already present")
    env_path.write_text(text, encoding="utf-8")
    if args.from_file and args.delete_from_file:
        try:
            args.from_file.unlink()
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
