#!/usr/bin/env python3
"""Parse a Cloudflare quick-tunnel URL from logs and write hub_url.txt.

Quick tunnels mint a new *.trycloudflare.com URL on every start. The URL is
typically written to logs/tunnel.err.log inside a box-drawn table. After a
restart the log is appended, so this script takes the last URL that appears
after the most recent "Requesting new quick Tunnel" marker.
"""

from __future__ import annotations

import argparse
import re
import sys
import time
from pathlib import Path

ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
URL_RE = re.compile(r"https://[a-zA-Z0-9-]+\.trycloudflare\.com")
TUNNEL_START_RE = re.compile(r"Requesting new quick Tunnel", re.IGNORECASE)


def project_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _strip_ansi(text: str) -> str:
    return ANSI_RE.sub("", text or "")


def extract_url(text: str) -> str | None:
    """Return the newest trycloudflare URL, preferring the current tunnel session."""
    text = _strip_ansi(text or "")
    starts = [m.end() for m in TUNNEL_START_RE.finditer(text)]
    region = text[starts[-1]:] if starts else text
    matches = URL_RE.findall(region)
    if matches:
        return matches[-1]
    # If the marker appeared but the URL has not been printed yet, do not fall
    # back to an older session's URL.
    if starts:
        return None
    matches = URL_RE.findall(text)
    return matches[-1] if matches else None


def atomic_write(path: Path, content: str) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    tmp.replace(path)


def read_log(path: Path) -> str:
    if not path.is_file():
        return ""
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        try:
            return path.read_text(encoding="utf-16", errors="replace")
        except OSError:
            return ""


def read_logs(paths: list[Path]) -> str:
    # Preserve file order; err.log is listed last because that is where
    # cloudflared writes the boxed "Your quick Tunnel has been created" line.
    return "\n".join(read_log(path) for path in paths)


def write_if_found(log_paths: list[Path], out_path: Path) -> str | None:
    url = extract_url(read_logs(log_paths))
    if not url:
        return None
    current = out_path.read_text(encoding="utf-8").strip() if out_path.is_file() else ""
    if current != url:
        atomic_write(out_path, url + "\n")
    return url


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Write the Cloudflare quick-tunnel URL to hub_url.txt")
    parser.add_argument("--once", action="store_true", help="scan once and exit (0 if found)")
    parser.add_argument("--interval", type=float, default=1.0)
    parser.add_argument("--root", type=Path, default=project_root())
    args = parser.parse_args(argv)

    root = args.root
    logs = root / "logs"
    out = root / "hub_url.txt"
    log_paths = [logs / "tunnel.out.log", logs / "tunnel.err.log"]

    if args.once:
        url = write_if_found(log_paths, out)
        if not url:
            print("no trycloudflare URL in logs yet", file=sys.stderr)
            return 1
        print(f"wrote {out}")
        return 0

    while True:
        try:
            write_if_found(log_paths, out)
        except OSError:
            pass
        time.sleep(max(0.2, args.interval))


if __name__ == "__main__":
    raise SystemExit(main())
