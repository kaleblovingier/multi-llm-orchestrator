"""A wrapper must survive the hub being unreachable without spamming tracebacks."""

from __future__ import annotations

import logging
import threading
import urllib.error

from wrappers.base import BaseWrapper


class _W(BaseWrapper):
    def execute(self, task, context=None):
        return "x"


def test_hub_down_logs_once_and_recovers(monkeypatch, caplog):
    w = _W("stub", "http://127.0.0.1:1", "t", poll_interval=0.01)
    calls = {"n": 0}

    def fake_claim(model, capabilities=None):
        calls["n"] += 1
        if calls["n"] <= 4:
            raise urllib.error.URLError(ConnectionRefusedError("refused"))
        if calls["n"] >= 6:
            w.stop()
        return None

    monkeypatch.setattr(w.hub, "claim", fake_claim)
    monkeypatch.setattr(w._stop, "wait", lambda t=None: w._stop.is_set())  # no real sleeping
    with caplog.at_level(logging.INFO, logger="wrappers.base"):
        t = threading.Thread(target=w.run)
        t.start()
        t.join(5)
    assert not t.is_alive()
    msgs = [r for r in caplog.records if "cannot reach hub" in r.getMessage()]
    assert len(msgs) == 1
    assert all(r.exc_info is None for r in caplog.records)
    assert any("reconnected" in r.getMessage() for r in caplog.records)
