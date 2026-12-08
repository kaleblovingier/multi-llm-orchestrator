#!/usr/bin/env python3
"""Post parallel, pinned tasks and a dependent synthesis task to the hub."""

from __future__ import annotations

import argparse
import os
import re
import sys
from urllib.parse import urlsplit

if __package__:
    from . import bridge_cli
else:  # python scripts/swarm.py
    import bridge_cli


DEFAULT_MODELS = ("qwen_local", "gemini", "copilot", "muse_code", "hermes")
DEFAULT_HUB = "http://127.0.0.1:8000"
_FOCUSES = (
    "propose the goal, priorities, and smallest useful first step",
    "outline the implementation steps and technical approach",
    "identify checks and acceptance criteria that prove the plan works",
    "identify risks, failure cases, and practical mitigations",
    "review alternatives and recommend useful improvements",
)


class SwarmError(Exception):
    """A credential-free explanation safe to print."""


def load_admin_token() -> str:
    """Use bridge-style dotenv discovery, selecting only the admin client."""
    if "HUB_CLIENTS" in os.environ:
        raw = os.environ["HUB_CLIENTS"]
    else:
        try:
            path = bridge_cli._find_dotenv()
            values = bridge_cli._parse_dotenv(path) if path else {}
            raw = values.get("HUB_CLIENTS", "")
        except (OSError, ValueError):
            raise SwarmError("Could not read admin credentials.") from None
    for part in raw.split(","):
        client, separator, token = part.strip().partition(":")
        if separator and client.strip() == "admin" and token.strip():
            return token.strip()
    # HUB_TOKEN in the Dell .env belongs to a wrapper, and BRIDGE_TOKEN belongs
    # to external_agent; neither is an admin credential.
    raise SwarmError("No admin token found. Set an admin entry in HUB_CLIENTS in the environment or .env.")


def _model(value: str) -> str:
    name = value.strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]+", name):
        raise argparse.ArgumentTypeError("model names must contain only letters, digits, underscores, or hyphens")
    return name


def _models(value: str) -> list[str]:
    models = [_model(part) for part in value.split(",")]
    if len(models) > 50:
        raise argparse.ArgumentTypeError("at most 50 models are allowed")
    if len(set(models)) != len(models):
        raise argparse.ArgumentTypeError("models must not repeat")
    return models


def _topic(value: str) -> str:
    topic = value.strip()
    if not topic:
        raise argparse.ArgumentTypeError("topic must not be blank")
    return topic


def _hub_url(value: str) -> str:
    value = value.strip().rstrip("/")
    try:
        parsed = urlsplit(value)
        valid = (
            parsed.scheme in {"http", "https"} and parsed.hostname
            and not parsed.username and not parsed.password
            and not parsed.query and not parsed.fragment
            and not any(char.isspace() for char in value)
        )
        parsed.port  # Validate the port before creating any tasks.
    except ValueError:
        valid = False
    if not valid:
        raise argparse.ArgumentTypeError("hub must be an HTTP(S) base URL without credentials, query, or fragment")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("topic", type=_topic, help="Goal to split across the models")
    parser.add_argument("--models", type=_models, default=",".join(DEFAULT_MODELS),
                        help="Comma-separated model names (default: %(default)s)")
    parser.add_argument("--synth", type=_model, default="qwen_local",
                        help="Model that combines the answers (default: %(default)s)")
    parser.add_argument("--hub", type=_hub_url, default=DEFAULT_HUB,
                        help="Hub base URL (default: %(default)s)")
    parser.add_argument("--slice", dest="slices", action="append", default=[],
                        help="Distinct piece for the next model, in model order. Repeatable.")
    parser.add_argument("--dry-run", action="store_true",
                        help="Print the child and synthesis prompts and exit without calling the hub")
    return parser


COUNTER_EVIDENCE = "give the strongest counter-evidence against the emerging answer"


def child_pieces(model_count: int, slices: list[str]) -> list[str]:
    """One piece per model. Custom slices win; extra models get the counter-evidence piece."""
    cleaned = []
    for raw in slices:
        piece = " ".join(raw.split())
        if not piece:
            raise SwarmError("A slice must not be blank.")
        cleaned.append(piece)
    lowered = [piece.lower() for piece in cleaned]
    if len(set(lowered)) != len(lowered):
        raise SwarmError("Slices must not repeat.")
    if len(cleaned) > model_count:
        raise SwarmError("There are more slices than models.")
    if not cleaned:
        if model_count == 1:
            return ["address the whole goal"]
        return [_FOCUSES[index % len(_FOCUSES)] for index in range(model_count)]
    pieces = list(cleaned)
    while len(pieces) < model_count:
        pieces.append(COUNTER_EVIDENCE)
    return pieces


def child_title(piece: str, topic: str) -> str:
    return f"Swarm ({piece}): {topic}"


def child_description(topic: str, index: int, total: int, piece: str) -> str:
    return (
        f"Topic: {topic}\n"
        f"Your piece ({index + 1}/{total}): {piece}.\n"
        "Answer only your piece, under 150 words. Do not greet."
    )


def synthesis_description(topic: str, child_ids: list[int] | None, models: list[str]) -> str:
    if child_ids is None:
        child_line = "Child task ids: assigned when posted, in model order: " + ", ".join(models) + "."
    else:
        child_line = f"Child task ids: {', '.join(map(str, child_ids))}."
    return (
        f"Topic: {topic}\n"
        f"{child_line}\n"
        "Combine the child results into one plan. Do not restate each answer in full. "
        "Use only the child answers. Do not invent a new topic. "
        "If a child failed, was canceled, or has no result, name that child as missing."
    )


def _post_task(hub: str, token: str, body: dict) -> int:
    try:
        status, payload = bridge_cli.request("POST", f"{hub}/tasks", token, body)
    except (bridge_cli.BridgeError, OSError, ValueError):
        # Hub URLs, raw error bodies, and network exceptions may contain tokens.
        raise SwarmError("Task submission failed; check hub connectivity and credentials.") from None
    if not 200 <= status < 300:
        raise SwarmError(f"Task submission failed (HTTP {status}).")
    task_id = payload.get("id") if isinstance(payload, dict) else None
    if type(task_id) is not int or not 1 <= task_id <= 2**63 - 1:
        raise SwarmError("Hub returned an invalid task id.")
    return task_id


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        pieces = child_pieces(len(args.models), args.slices)
        if args.dry_run:
            for index, (model, piece) in enumerate(zip(args.models, pieces)):
                print(f"Child {model}", flush=True)
                print(f"Title: {child_title(piece, args.topic)}", flush=True)
                print(child_description(args.topic, index, len(args.models), piece), flush=True)
            print("Synthesis", flush=True)
            print(f"Title: Synthesize swarm: {args.topic}", flush=True)
            print(synthesis_description(args.topic, None, args.models), flush=True)
            print("depends_on: children in model order", flush=True)
            return 0
        token = load_admin_token()
        child_ids = []
        for index, (model, piece) in enumerate(zip(args.models, pieces)):
            task_id = _post_task(args.hub, token, {
                "title": child_title(piece, args.topic),
                "description": child_description(args.topic, index, len(args.models), piece),
                "needs": {"only": [model]},
                "tags": ["swarm"],
            })
            child_ids.append(task_id)
            # Print each confirmed id immediately so partial fan-outs are visible.
            print(f"Child {model}: #{task_id}", flush=True)
        synthesis_id = _post_task(args.hub, token, {
            "title": f"Synthesize swarm: {args.topic}",
            "description": synthesis_description(args.topic, child_ids, args.models),
            "needs": {"only": [args.synth]},
            "tags": ["swarm", "synthesis"],
            "depends_on": child_ids,
        })
        print(f"Synthesis: #{synthesis_id}", flush=True)
        return 0
    except SwarmError as exc:
        sys.stderr.write(f"{exc}\n")
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
