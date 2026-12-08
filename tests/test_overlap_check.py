"""Overlap reports use temporary SQLite files, never the live blackboard."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing

import pytest

from scripts import overlap_check


PRIVATE_MARKER = "test-overlap-private-token"


def make_db(tmp_path, rows, name="blackboard.db", statuses=None):
    path = tmp_path / name
    with closing(sqlite3.connect(path)) as connection:
        connection.execute(
            "CREATE TABLE tasks (id INTEGER PRIMARY KEY, result TEXT, depends_on TEXT, status TEXT DEFAULT 'done')"
        )
        connection.executemany("INSERT INTO tasks (id, result, depends_on) VALUES (?, ?, ?)", rows)
        if statuses:
            connection.executemany("UPDATE tasks SET status=? WHERE id=?", [
                (status, task_id) for task_id, status in statuses.items()
            ])
        connection.commit()
    return path


def test_drone_synthesis_against_swarm_design_children_flags_low_overlap(tmp_path, capsys):
    children = [
        (46, "Split a goal into independent pieces and fan out only useful work.", None),
        (47, "Assign narrow child tasks with distinct scopes and acceptance checks.", None),
        (48, "Show child models and task progress in the dashboard.", None),
        (49, "Detect a wrapper that stopped polling and release its claim.", None),
        (50, "Combine arrived answers and name missing members instead of waiting forever.", None),
    ]
    child_ids = [50, 46, 49, 47, 48]
    path = make_db(tmp_path, [*children, (
        51, "Deploy fifty drones using LiDAR mapping and LoRaWAN telemetry across the survey zone.",
        json.dumps(child_ids),
    )])
    assert overlap_check.main(["51", "--db", str(path)]) == 0
    captured = capsys.readouterr()
    report = json.loads(captured.out)
    assert report["task_id"] == 51
    assert report["child_ids"] == child_ids
    assert 0 <= report["score"] < 0.15
    assert report["flag"] == "low_overlap"
    assert report["citations"] == [
        {"child_id": child_id, "named": False, "required": True} for child_id in child_ids
    ]
    assert report["missing_citations"] == child_ids
    assert report["missing_children"] == []
    assert report["citation_flag"] == "missing_citations"
    assert captured.err == ""
    assert "LiDAR" not in captured.out


def test_synthesis_sharing_child_vocabulary_is_ok(tmp_path, capsys):
    path = make_db(tmp_path, [
        (46, "parallel pieces checks", None),
        (47, "combine missing answers", None),
        (51, "parallel pieces checks combine missing answers", "[46, 47]"),
    ])
    assert overlap_check.main(["51", "--db", str(path)]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {
        "task_id": 51, "child_ids": [46, 47], "score": 1.0, "flag": "ok",
        "citations": [
            {"child_id": 46, "named": False, "required": True},
            {"child_id": 47, "named": False, "required": True},
        ],
        "missing_citations": [46, 47], "missing_children": [], "citation_flag": "missing_citations",
    }
    assert captured.err == ""


@pytest.mark.parametrize("depends_on", [None, "[]"])
def test_no_dependencies_scores_zero_and_low_overlap(tmp_path, capsys, depends_on):
    path = make_db(tmp_path, [(51, "A standalone synthesis without child answers.", depends_on)])
    assert overlap_check.main(["51", "--db", str(path)]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "task_id": 51, "child_ids": [], "score": 0.0, "flag": "low_overlap",
        "citations": [], "missing_citations": [], "missing_children": [], "citation_flag": "citations_ok",
    }


def test_exact_threshold_is_ok_and_not_low_overlap(tmp_path):
    words = [f"word{index:02d}" for index in range(20)]
    path = make_db(tmp_path, [(46, " ".join(words), None), (51, " ".join(words[:3]), "[46]")])
    report = overlap_check.check_overlap(51, path)
    assert report["score"] == pytest.approx(0.15)
    assert report["flag"] == "ok"


def test_tokenization_uses_ascii_case_short_token_filter_and_sets():
    # Repeated words count once; punctuation/underscores split words and digits remain tokens.
    children = iter(["alpha-GAMMA_123", None, ""])
    assert overlap_check.jaccard_score("ALPHA alpha beta+123 an id 42", children) == 0.5
    assert overlap_check.jaccard_score("caf\u00e9", ["caf"]) == 1.0
    assert overlap_check.jaccard_score(None, [None, "", "a an 42 \u732b"]) == 0.0


def test_null_and_empty_child_results_contribute_no_words(tmp_path):
    path = make_db(tmp_path, [
        (46, None, None), (47, "", None), (48, "shared useful words", None),
        (51, "shared useful words", "[46, 47, 48]"),
    ])
    report = overlap_check.check_overlap(51, str(path))
    assert report["child_ids"] == [46, 47, 48]
    assert report["score"] == 1.0
    assert report["flag"] == "ok"
    assert report["missing_children"] == [46, 47]
    assert report["missing_citations"] == [48]


def test_database_is_opened_read_only_in_one_snapshot_and_unchanged(tmp_path, monkeypatch):
    rows = [(46, "shared plan", None), (51, "shared plan", "[46]")]
    path = make_db(tmp_path, rows, name="blackboard # read only.db")
    before = path.read_bytes()
    original_connect = sqlite3.connect
    connections = []
    statements = []

    def observed_connect(*args, **kwargs):
        connections.append((args, kwargs))
        connection = original_connect(*args, **kwargs)
        connection.set_trace_callback(statements.append)
        return connection

    monkeypatch.setattr(overlap_check.sqlite3, "connect", observed_connect)
    assert overlap_check.check_overlap(51, path)["score"] == 1.0
    assert len(connections) == 1
    args, kwargs = connections[0]
    assert args[0] == path.resolve().as_uri() + "?mode=ro"
    assert kwargs["uri"] is True
    assert any(statement.strip().upper() == "BEGIN" for statement in statements)
    assert not any(statement.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE", "CREATE"))
                   for statement in statements)
    assert path.read_bytes() == before
    with closing(original_connect(path)) as connection:
        assert connection.execute("SELECT id, result, depends_on FROM tasks ORDER BY id").fetchall() == rows


def test_reads_committed_wal_results_while_writer_stays_open(tmp_path):
    path = tmp_path / "wal-blackboard.db"
    with closing(sqlite3.connect(path)) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        writer.execute(
            "CREATE TABLE tasks (id INTEGER PRIMARY KEY, result TEXT, depends_on TEXT, status TEXT DEFAULT 'done')"
        )
        writer.executemany("INSERT INTO tasks (id, result, depends_on) VALUES (?, ?, ?)", [
            (46, "committed child answer", None), (51, "committed child answer", "[46]"),
        ])
        writer.commit()
        assert path.with_name(path.name + "-wal").is_file()
        report = overlap_check.check_overlap(51, path)
        assert report["child_ids"] == [46]
        assert report["score"] == 1.0


@pytest.mark.parametrize("corrupt", [False, True])
def test_missing_or_corrupt_database_fails_without_creation_or_leaks(tmp_path, capsys, corrupt):
    path = tmp_path / f"{PRIVATE_MARKER}.db"
    if corrupt:
        path.write_bytes(PRIVATE_MARKER.encode("ascii"))
    assert overlap_check.main(["51", "--db", str(path)]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err
    assert PRIVATE_MARKER not in captured.err
    assert str(tmp_path) not in captured.err
    assert "Traceback" not in captured.err
    if corrupt:
        assert path.read_bytes() == PRIVATE_MARKER.encode("ascii")
    else:
        assert not path.exists()


@pytest.mark.parametrize("task_id, depends_on", [
    (999, "[]"), (51, f"not JSON {PRIVATE_MARKER}"), (51, "{}"),
    (51, "[true]"), (51, "[0]"), (51, "[-1]"), (51, '["46"]'),
    (51, "[9223372036854775808]"), (51, "[999]"),
])
def test_missing_tasks_or_invalid_dependencies_fail_without_result_or_path_leaks(
    tmp_path, capsys, task_id, depends_on,
):
    path = make_db(tmp_path, [(51, PRIVATE_MARKER, depends_on)], name=f"{PRIVATE_MARKER}.db")
    assert overlap_check.main([str(task_id), "--db", str(path)]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err
    assert PRIVATE_MARKER not in captured.err
    assert str(tmp_path) not in captured.err
    assert "Traceback" not in captured.err


def test_default_path_uses_db_path_environment_pointing_to_temp_db(tmp_path, monkeypatch, capsys):
    path = make_db(tmp_path, [(51, None, None)])
    monkeypatch.setenv("DB_PATH", str(path))
    assert overlap_check.main(["51"]) == 0
    assert json.loads(capsys.readouterr().out)["score"] == 0.0


@pytest.mark.parametrize("value", ["0", "-1", "9223372036854775808", "not-an-id"])
def test_invalid_cli_task_id_is_rejected_before_database_access(monkeypatch, value):
    def unexpected_database_access(*_args, **_kwargs):
        pytest.fail("invalid ids must be rejected before reading a database")

    monkeypatch.setattr(overlap_check, "check_overlap", unexpected_database_access)
    with pytest.raises(SystemExit) as exc:
        overlap_check.main([value])
    assert exc.value.code == 2


def test_named_paraphrase_has_low_overlap_and_complete_citations(tmp_path, capsys):
    path = make_db(tmp_path, [
        (71, "parallel workflows independent assignments", None),
        (72, "routing coordinator queue safeguards", None),
        (80, "Task 71 recommends autonomy; #72 suggests supervision.", "[72, 71]"),
    ])
    assert overlap_check.main(["80", "--db", str(path)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["score"] < 0.15
    assert report["flag"] == "low_overlap"
    assert report["citations"] == [
        {"child_id": 72, "named": True, "required": True},
        {"child_id": 71, "named": True, "required": True},
    ]
    assert report["missing_citations"] == []
    assert report["missing_children"] == []
    assert report["citation_flag"] == "citations_ok"


def test_unsuccessful_or_blank_children_are_exempt_even_when_named(tmp_path):
    child_ids = [77, 71, 76, 72, 75, 73, 74, 78]
    path = make_db(tmp_path, [
        (71, "failed partial answer", None), (72, "canceled partial answer", None),
        (73, None, None), (74, "", None), (75, " \n\t ", None),
        (76, "work still open", None), (77, "work still claimed", None),
        (78, "finished useful answer", None),
        (80, "Missing #71, #72, #73, #74, #75, #76 and #77.", json.dumps(child_ids)),
    ], statuses={71: "failed", 72: "canceled", 76: "open", 77: "claimed"})
    report = overlap_check.check_overlap(80, path)
    missing_children = child_ids[:-1]
    assert report["missing_children"] == missing_children
    assert report["missing_citations"] == [78]
    assert report["citations"] == [
        {"child_id": child_id, "named": True, "required": False} for child_id in missing_children
    ] + [{"child_id": 78, "named": False, "required": True}]
    assert report["citation_flag"] == "missing_citations"


def test_failed_child_results_still_contribute_to_unchanged_jaccard_score(tmp_path):
    path = make_db(tmp_path, [
        (71, "legacy failed answer", None), (80, "legacy failed answer", "[71]"),
    ], statuses={71: "failed"})
    report = overlap_check.check_overlap(80, path)
    assert report["score"] == 1.0
    assert report["flag"] == "ok"
    assert report["citations"] == [{"child_id": 71, "named": False, "required": False}]
    assert report["missing_children"] == [71]
    assert report["missing_citations"] == []
    assert report["citation_flag"] == "citations_ok"


@pytest.mark.parametrize("reference, named", [
    ("#71", True), ("task 71", True), ("TASKS 71", True), ("task #71", True),
    ("#710", False), ("tasks 710", False), ("#71abc", False),
    ("#71_suffix", False), ("#71.5", False), ("There were 71 ideas.", False),
])
def test_citation_forms_are_case_insensitive_and_respect_numeric_boundaries(tmp_path, reference, named):
    path = make_db(tmp_path, [(71, "child words", None), (80, reference, "[71]")])
    report = overlap_check.check_overlap(80, path)
    assert report["citations"] == [{"child_id": 71, "named": named, "required": True}]
    assert report["missing_citations"] == ([] if named else [71])
    assert report["citation_flag"] == ("citations_ok" if named else "missing_citations")


def test_citation_lists_name_each_child_and_preserve_dependency_order(tmp_path):
    child_ids = [73, 71, 74, 72]
    path = make_db(tmp_path, [
        *((child_id, "child answer", None) for child_id in child_ids),
        (80, "TASKS 71, 72 and 73 supplied the evidence; #740 is unrelated.", json.dumps(child_ids)),
    ])
    report = overlap_check.check_overlap(80, path)
    assert report["citations"] == [
        {"child_id": 73, "named": True, "required": True},
        {"child_id": 71, "named": True, "required": True},
        {"child_id": 74, "named": False, "required": True},
        {"child_id": 72, "named": True, "required": True},
    ]
    assert report["missing_citations"] == [74]


def test_citations_are_not_inferred_from_child_text_or_unrelated_ids(tmp_path):
    path = make_db(tmp_path, [
        (71, "This child names itself as #71.", None),
        (80, "See #99 for another answer.", "[71]"),
    ])
    report = overlap_check.check_overlap(80, path)
    assert report["citations"] == [{"child_id": 71, "named": False, "required": True}]
    assert report["missing_citations"] == [71]
    assert report["citation_flag"] == "missing_citations"
