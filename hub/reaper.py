"""Background loop: claimed tasks with no heartbeat for stale_seconds go stale."""

from __future__ import annotations

import logging
import threading
import time
from typing import Optional

from hub import db
from hub.config import get_settings

log = logging.getLogger("hub.reaper")


def reap_once(db_path: Optional[str] = None, stale_seconds: Optional[float] = None) -> list[dict]:
    settings = get_settings()
    timeout = settings.stale_seconds if stale_seconds is None else stale_seconds
    reaped = []
    for task in db.claimed_stale_tasks(timeout, db_path):
        out = db.reap_task(task["id"], db_path)
        if out:
            reaped.append(out)
            log.info(
                "reaped task %s (was claimed by %s) -> %s",
                task["id"],
                task.get("claimed_by"),
                out["status"],
            )
    return reaped


class Reaper:
    def __init__(self, db_path: Optional[str] = None) -> None:
        self.db_path = db_path
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="hub-reaper", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)
            self._thread = None

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                reap_once(self.db_path)
            except Exception:
                log.exception("reaper tick failed")
            interval = max(0.05, get_settings().reaper_interval)
            self._stop.wait(interval)
