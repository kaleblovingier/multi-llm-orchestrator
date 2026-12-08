"""Crew lounge API: read docs/LOUNGE.md sections and append dated notes safely."""

from __future__ import annotations

import re
import threading
import time
from datetime import datetime, timezone

import pytest

from hub import lounge
from hub.config import reset_settings
from tests.conftest import auth

ADMIN = auth("test-admin")
SAMPLE = "# Crew Lounge\n\nIntro line.\n\n## Kaleb\n\nHowdy.\n\n\n## Codex\n\nHey crew.\n"
STAMP = re.compile(r"^_<\d{4}-\d{2}-\d{2} \d{2}:\d{2} PT>_$", re.M)


@pytest.fixture
def lounge_file(tmp_path, monkeypatch):
    path = tmp_path / "LOUNGE.md"
    monkeypatch.setenv("LOUNGE_PATH", str(path))
    reset_settings()
    return path


def test_get_parses_sections_and_never_creates_the_file(client, lounge_file):
    assert client.get("/lounge", headers=ADMIN).json() == {"sections": []}
    assert not lounge_file.exists()
    lounge_file.write_text(SAMPLE, encoding="utf-8")
    assert client.get("/lounge", headers=ADMIN).json() == {
        "sections": [{"name": "Kaleb", "body": "Howdy."}, {"name": "Codex", "body": "Hey crew."}]
    }
    assert client.get("/lounge").status_code == 401
    assert client.get("/lounge", headers=auth("test-qwen")).status_code == 403


def test_post_appends_to_the_authors_section_and_keeps_other_text_byte_for_byte(client, lounge_file):
    lounge_file.write_text(SAMPLE, encoding="utf-8")
    r = client.post("/lounge", json={"author": "Kaleb", "note": "Second note."}, headers=ADMIN)
    assert r.status_code == 200
    after = lounge_file.read_text(encoding="utf-8")
    stamp = STAMP.search(after).group(0)
    assert after == SAMPLE.replace("Howdy.", f"Howdy.\n\n{stamp}\n\nSecond note.", 1)


def test_post_creates_a_new_section_at_the_end(client, lounge_file):
    lounge_file.write_text(SAMPLE, encoding="utf-8")
    r = client.post("/lounge", json={"author": "Claude Code", "note": "Hello."}, headers=ADMIN)
    after = lounge_file.read_text(encoding="utf-8")
    stamp = STAMP.search(after).group(0)
    assert after == SAMPLE.replace("Hey crew.", f"Hey crew.\n\n## Claude Code\n\n{stamp}\n\nHello.", 1)
    assert [s["name"] for s in r.json()["sections"]] == ["Kaleb", "Codex", "Claude Code"]


def test_post_creates_a_missing_file(client, lounge_file):
    assert client.post("/lounge", json={"author": "Kaleb", "note": "First."}, headers=ADMIN).status_code == 200
    text = lounge_file.read_text(encoding="utf-8")
    assert text.startswith("## Kaleb\n\n_<") and text.endswith("PT>_\n\nFirst.\n")


@pytest.mark.parametrize(
    "body",
    [
        {"author": "", "note": "x"},
        {"author": "   ", "note": "x"},
        {"author": "Kaleb", "note": "  "},
        {"author": "Ka#leb", "note": "x"},
        {"author": "Ka\nleb", "note": "x"},
    ],
)
def test_post_rejects_an_empty_or_unsafe_author_or_note(client, lounge_file, body):
    assert client.post("/lounge", json=body, headers=ADMIN).status_code == 422
    assert not lounge_file.exists()


def test_post_is_admin_only(client, lounge_file):
    body = {"author": "Kaleb", "note": "x"}
    assert client.post("/lounge", json=body).status_code == 401
    assert client.post("/lounge", json=body, headers=auth("test-qwen")).status_code == 403


def test_post_redacts_anything_that_looks_like_a_secret(client, lounge_file):
    note = "Use Bearer abc.DEF-123 or sk-proj-XYZ_789 please."
    client.post("/lounge", json={"author": "Kaleb", "note": note}, headers=ADMIN)
    text = lounge_file.read_text(encoding="utf-8")
    assert "Use [redacted] or [redacted] please." in text
    assert "abc.DEF" not in text and "sk-proj" not in text


def test_pacific_time_follows_daylight_saving():
    def at(*utc):
        return lounge.pacific_time(datetime(*utc, tzinfo=timezone.utc)).strftime("%m-%d %H:%M")

    assert at(2026, 7, 1, 12, 0) == "07-01 05:00"  # PDT, UTC-7
    assert at(2026, 12, 2, 9, 30) == "12-02 01:30"  # PST, UTC-8
    assert at(2026, 3, 8, 9, 59) == "03-08 01:59"  # just before clocks spring forward
    assert at(2026, 3, 8, 10, 0) == "03-08 03:00"
    assert at(2026, 11, 1, 8, 59) == "11-01 01:59"  # PDT until 02:00 PDT
    assert at(2026, 11, 1, 9, 0) == "11-01 01:00"  # then back to PST


def test_a_writer_waits_for_the_lock(lounge_file):
    lounge_file.write_text(SAMPLE, encoding="utf-8")
    released = threading.Event()

    def hold():
        with lounge.locked(lounge_file):
            time.sleep(0.5)
            released.set()

    holder = threading.Thread(target=hold)
    holder.start()
    time.sleep(0.1)  # let the holder take the lock first
    lounge.add_note(lounge_file, "Kaleb", "waited my turn")
    assert released.is_set()  # it only got in after the holder let go
    holder.join()
    assert "waited my turn" in lounge_file.read_text(encoding="utf-8")
