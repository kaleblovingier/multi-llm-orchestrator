"""A blocked provider or a 429 from the hub makes a wrapper wait instead of reclaiming at once.

Task #19 (2026-12-02): Copilot hit its daily cap, released the task and claimed it again every
2 seconds until the hub answered 429, logging a traceback each time.
"""

from __future__ import annotations

import logging
import time

from wrappers.base import BaseWrapper, ProviderBlocked


class Blocked(BaseWrapper):
    def execute(self, task, context=None):
        raise ProviderBlocked("Provider copilot daily cap 0.0 exceeded")


def _fake_hub(wrapper, answer):
    """Route the wrapper's hub calls to answer(method, path) and record them."""
    calls = []

    def request(method, path, body=None, timeout=None):
        calls.append((method, path))
        return answer(method, path)

    wrapper.hub.request = request
    return calls


def test_a_blocked_provider_backs_off_instead_of_reclaiming():
    wrapper = Blocked("copilot", "http://hub", "t")
    calls = _fake_hub(wrapper, lambda m, p: (200, {"id": 19, "title": "x"}) if p == "/tasks/claim" else (200, {}))
    assert wrapper.run_once() is True
    assert ("POST", "/tasks/19/release") in calls
    assert wrapper._backoff_until > time.time()
    assert wrapper.run_once() is False
    assert calls.count(("POST", "/tasks/claim")) == 1  # waited instead of claiming #19 again


def test_a_429_on_claim_backs_off_with_one_line_and_no_traceback(caplog):
    wrapper = Blocked("copilot", "http://hub", "t")

    def answer(method, path):
        wrapper.stop()  # one pass of the loop is enough
        return 429, {"detail": "Token rate limit of 60 requests per minute exceeded"}

    calls = _fake_hub(wrapper, answer)
    with caplog.at_level(logging.WARNING, logger="wrappers.base"):
        wrapper.run()
    assert calls == [("POST", "/tasks/claim")]
    assert wrapper._backoff_until > time.time()
    [line] = caplog.records  # one line, no traceback
    assert "rate limit" in line.getMessage() and line.exc_info is None
