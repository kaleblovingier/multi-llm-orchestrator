"""Stub/mock model for tests and local end-to-end runs."""

from __future__ import annotations

from typing import Any

from wrappers.base import BaseWrapper


class StubWrapper(BaseWrapper):
    def __init__(self, hub_url: str, token: str, **kwargs: Any) -> None:
        self.fixed_result = kwargs.pop("fixed_result", None)
        super().__init__(model="stub", hub_url=hub_url, token=token, **kwargs)

    def execute(self, task: dict, context: dict | None = None) -> str:
        if self.fixed_result is not None:
            return self.fixed_result
        title = task.get("title") or ""
        return f"stub completed: {title}"


def main() -> None:
    import logging
    import os

    logging.basicConfig(level=logging.INFO)
    hub = os.environ.get("HUB_URL", "http://127.0.0.1:8000")
    token = os.environ.get("HUB_TOKEN") or os.environ.get("STUB_TOKEN", "")
    if not token:
        raise SystemExit("Set HUB_TOKEN for the stub wrapper")
    StubWrapper(hub, token).run()


if __name__ == "__main__":
    main()
