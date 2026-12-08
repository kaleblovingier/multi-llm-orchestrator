"""Periodically re-read .env so newly added keys (e.g. GEMINI_API_KEY) take effect."""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from typing import Optional

from hub.config import _ROOT, get_settings, refresh_settings

log = logging.getLogger("hub.refresh")

_lock = threading.Lock()
_last_mtime: float | None = None
_last_reload = 0.0


def dotenv_path() -> Path:
    return _ROOT / ".env"


def maybe_reload(*, force: bool = False, path: Optional[Path] = None) -> bool:
    """Reload settings if .env changed or SETTINGS_RELOAD_SECONDS have elapsed.

    Cheap enough to call from the router and the background tick.
    """
    global _last_mtime, _last_reload
    settings = get_settings()
    interval = float(getattr(settings, "settings_reload_seconds", 60.0) or 0.0)
    if interval <= 0 and not force:
        return False
    env_path = path or dotenv_path()
    try:
        mtime = env_path.stat().st_mtime if env_path.is_file() else 0.0
    except OSError:
        mtime = 0.0
    now = time.time()
    with _lock:
        due = force or _last_mtime is None or mtime != _last_mtime or (
            interval > 0 and now - _last_reload >= interval
        )
        if not due:
            return False
        _last_mtime = mtime
        _last_reload = now
    try:
        changed = refresh_settings(env_path)
        if changed:
            log.info("reloaded settings from .env; model availability synced")
        return changed
    except Exception:
        log.exception("settings reload failed")
        return False


class SettingsReloader:
    def __init__(self) -> None:
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="hub-settings-reload", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)
            self._thread = None

    def _run(self) -> None:
        while not self._stop.is_set():
            interval = float(get_settings().settings_reload_seconds or 0.0)
            if interval <= 0:
                if self._stop.wait(30):
                    break
                continue
            maybe_reload()
            if self._stop.wait(max(1.0, interval)):
                break
