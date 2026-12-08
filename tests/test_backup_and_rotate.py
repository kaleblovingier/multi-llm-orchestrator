"""Tests for scripts/backup_db.py and scripts/rotate_logs.py using temp directories."""

from __future__ import annotations

import builtins
import os
import sqlite3
from datetime import datetime, timedelta

from scripts.backup_db import backup_db, main as backup_main, resolve_db_path
from scripts.rotate_logs import main as rotate_main, rotate_logs


def test_backup_db_wal_mode_integrity_and_rows(tmp_path):
    db_file = tmp_path / "blackboard.db"
    backup_dir = tmp_path / "backups"

    con = sqlite3.connect(str(db_file), isolation_level=None)
    try:
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, val TEXT)")
        con.execute("INSERT INTO items (val) VALUES ('one'), ('two')")
        # Keep an uncommitted/active WAL reader/writer connection open during backup.
        dest, deleted = backup_db(
            db_path=db_file,
            backup_dir=backup_dir,
            keep=14,
            now=datetime(2026, 12, 1, 22, 30),
        )
    finally:
        con.close()

    assert deleted == []
    assert dest == backup_dir / "blackboard-20261201-2230.db"
    assert dest.is_file()

    bcon = sqlite3.connect(str(dest))
    try:
        assert bcon.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        rows = bcon.execute("SELECT val FROM items ORDER BY id").fetchall()
        assert [r[0] for r in rows] == ["one", "two"]
    finally:
        bcon.close()


def test_backup_db_retains_newest_14_and_deletes_older(tmp_path):
    db_file = tmp_path / "blackboard.db"
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()

    con = sqlite3.connect(str(db_file))
    con.execute("CREATE TABLE t (x INT)")
    con.commit()
    con.close()

    # Seed 16 older backups plus 1 non-matching note file that must be left alone.
    base = datetime(2026, 12, 1, 0, 0)
    for idx in range(16):
        ts = (base + timedelta(hours=idx)).strftime("%Y%m%d-%H%M")
        (backup_dir / f"blackboard-{ts}.db").write_bytes(b"old")
    note = backup_dir / "README.txt"
    note.write_text("keep me", encoding="utf-8")

    dest, deleted = backup_db(
        db_path=db_file,
        backup_dir=backup_dir,
        keep=14,
        now=datetime(2026, 12, 1, 20, 0),
    )

    assert dest.is_file()
    assert len(deleted) == 3
    remaining = sorted(p.name for p in backup_dir.glob("blackboard-*.db"))
    assert len(remaining) == 14
    assert "blackboard-20261201-0000.db" not in remaining
    assert "blackboard-20261201-0100.db" not in remaining
    assert "blackboard-20261201-0200.db" not in remaining
    assert "blackboard-20261201-2000.db" in remaining
    assert note.is_file()


def test_backup_db_dotenv_path_and_cli_exit_codes(tmp_path, monkeypatch, capsys):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "HUB_CLIENTS=admin:super-secret-token\nDB_PATH=nested/custom.db\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("DB_PATH", raising=False)
    resolved = resolve_db_path(env_file=env_file)
    assert resolved.name == "custom.db"
    assert resolved.parent.name == "nested"

    monkeypatch.setenv("DB_PATH", str(tmp_path / "override.db"))
    assert resolve_db_path(env_file=env_file) == tmp_path / "override.db"

    # Missing DB fails non-zero with one clean stderr line and never leaks .env secrets.
    missing_db = tmp_path / "does-not-exist.db"
    rc_fail = backup_main(["--db", str(missing_db), "--backup-dir", str(tmp_path / "b")])
    captured = capsys.readouterr()
    assert rc_fail != 0
    assert captured.out == ""
    err_lines = captured.err.strip().splitlines()
    assert len(err_lines) == 1
    assert "backup_db FAILED" in err_lines[0]
    assert "super-secret-token" not in captured.err

    # Existing DB exits 0.
    live_db = tmp_path / "live.db"
    con = sqlite3.connect(str(live_db))
    con.execute("CREATE TABLE k (v TEXT)")
    con.commit()
    con.close()

    rc_ok = backup_main(["--db", str(live_db), "--backup-dir", str(tmp_path / "b")])
    captured_ok = capsys.readouterr()
    assert rc_ok == 0
    assert "backup_db ok:" in captured_ok.out
    assert captured_ok.err == ""


def test_rotate_logs_truncates_in_place_and_archives_excess(tmp_path):
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    small = logs_dir / "small.log"
    small.write_bytes(b"hello\n")

    big = logs_dir / "hub.out.log"
    payload = b"A" * 600 + b"B" * 400
    big.write_bytes(payload)

    rotated, pruned = rotate_logs(
        logs_dir=logs_dir,
        max_bytes=800,
        keep_bytes=400,
        keep_days=7,
        now=datetime(2026, 12, 1, 22, 0),
    )

    assert rotated == [big]
    assert pruned == []
    assert small.read_bytes() == b"hello\n"
    assert big.read_bytes() == b"B" * 400
    archive = logs_dir / "archive" / "hub.out-20261201.log"
    assert archive.is_file()
    assert archive.read_bytes() == b"A" * 600


def test_rotate_logs_works_with_open_writer_handle(tmp_path):
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    live_log = logs_dir / "qwen.out.log"

    # Simulate a wrapper holding an append handle open (critical on Windows).
    with open(live_log, "ab") as writer:
        writer.write(b"1" * 700 + b"2" * 300)
        writer.flush()

        rotated, _ = rotate_logs(
            logs_dir=logs_dir,
            max_bytes=800,
            keep_bytes=300,
            keep_days=7,
            now=datetime(2026, 12, 1, 22, 15),
        )
        assert rotated == [live_log]

        writer.write(b"after-rotation\n")
        writer.flush()

    assert (logs_dir / "archive" / "qwen.out-20261201.log").read_bytes() == b"1" * 700
    assert live_log.read_bytes() == (b"2" * 300) + b"after-rotation\n"


def test_rotate_logs_same_day_append_and_7_day_retention(tmp_path, capsys):
    logs_dir = tmp_path / "logs"
    archive_dir = logs_dir / "archive"
    archive_dir.mkdir(parents=True)

    # Seed old archives (8 days ago -> prune, 7 days ago -> keep, 2 days ago -> keep).
    old_arch = archive_dir / "gemini.out-20261123.log"
    edge_arch = archive_dir / "gemini.out-20261124.log"
    recent_arch = archive_dir / "gemini.out-20261129.log"
    unnamed_old = archive_dir / "misc.log"
    old_arch.write_bytes(b"too old\n")
    edge_arch.write_bytes(b"boundary keep\n")
    recent_arch.write_bytes(b"recent keep\n")
    unnamed_old.write_bytes(b"old mtime\n")
    nine_days_ago = (datetime(2026, 12, 1, 12, 0) - timedelta(days=9)).timestamp()
    os.utime(unnamed_old, (nine_days_ago, nine_days_ago))

    live_log = logs_dir / "gemini.out.log"
    live_log.write_bytes(b"X" * 500 + b"Y" * 200)

    now = datetime(2026, 12, 1, 12, 0)
    rotated1, pruned1 = rotate_logs(
        logs_dir=logs_dir,
        max_bytes=600,
        keep_bytes=200,
        keep_days=7,
        now=now,
    )
    assert rotated1 == [live_log]
    assert set(pruned1) == {old_arch, unnamed_old}
    assert not old_arch.exists()
    assert not unnamed_old.exists()
    assert edge_arch.exists()
    assert recent_arch.exists()

    # Rotate a second time on the same day: archive must append, not overwrite.
    with open(live_log, "ab") as fh:
        fh.write(b"Z" * 500)
    rotated2, pruned2 = rotate_logs(
        logs_dir=logs_dir,
        max_bytes=600,
        keep_bytes=200,
        keep_days=7,
        now=now + timedelta(minutes=10),
    )
    assert rotated2 == [live_log]
    assert pruned2 == []
    today_arch = archive_dir / "gemini.out-20261201.log"
    assert today_arch.read_bytes() == (b"X" * 500) + (b"Y" * 200) + (b"Z" * 300)
    assert live_log.read_bytes() == b"Z" * 200

    # CLI smoke test.
    rc = rotate_main(["--logs-dir", str(logs_dir), "--max-mb", "1", "--keep-mb", "0.5"])
    out = capsys.readouterr()
    assert rc == 0
    assert "rotate_logs ok:" in out.out


def test_rotate_logs_skips_locked_file_and_rotates_others(tmp_path, monkeypatch, capsys):
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    locked_log = logs_dir / "gemini.err.log"
    unlocked_log = logs_dir / "hub.out.log"

    locked_bytes = b"L" * 1000
    unlocked_bytes = b"U" * 800 + b"T" * 200
    locked_log.write_bytes(locked_bytes)
    unlocked_log.write_bytes(unlocked_bytes)

    real_open = builtins.open

    def locked_open(file, mode="r", *args, **kwargs):
        if os.fspath(file) == str(locked_log) and "r+" in mode:
            raise PermissionError(13, "Permission denied", str(locked_log))
        return real_open(file, mode, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", locked_open)

    # max_bytes ~524, keep_bytes ~209
    rc = rotate_main(["--logs-dir", str(logs_dir), "--max-mb", "0.0005", "--keep-mb", "0.0002"])
    captured = capsys.readouterr()

    assert rc == 0
    assert "rotate_logs ok: rotated=1" in captured.out
    err_lines = captured.err.strip().splitlines()
    assert len(err_lines) == 1
    assert "gemini.err.log" in err_lines[0]

    assert locked_log.read_bytes() == locked_bytes
    assert len(unlocked_log.read_bytes()) == int(0.0002 * 1024 * 1024)
    archived = list((logs_dir / "archive").glob("hub.out-*.log"))
    assert len(archived) == 1
