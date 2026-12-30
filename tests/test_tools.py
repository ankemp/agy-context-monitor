"""Unit tests for tool taxonomy, arg extractors, and shared saved-action query helper."""

from __future__ import annotations

import pathlib
import sqlite3

import pytest

import context_monitor
from context_monitor import db, timings
from context_monitor.db import init_db, query_saved_action_counts
from context_monitor.tools import (
    COMMAND_ACTION_TOOLS,
    DIR_LIST_TOOLS,
    EDIT_ACTION_TOOLS,
    FILE_PATTERN_SEARCH_TOOLS,
    FILE_SEARCH_TOOLS,
    FILE_VIEW_TOOLS,
    READ_ACTION_TOOLS,
    SAVED_TIME_TOOLS,
    count_edited_lines,
    extract_tool_target_path,
)


def _seed_db(conn: sqlite3.Connection) -> None:
    init_db(conn)
    conn.executemany(
        "INSERT INTO conversations (id, project) VALUES (?, ?)",
        [
            ("c_p1", "p1"),
            ("c_p2", "p2"),
            ("c_none", None),
            ("c_empty", ""),
        ],
    )
    conn.executemany(
        "INSERT INTO tool_executions (conversation_id, step_index, tool_name, is_inherited) VALUES (?, ?, ?, ?)",
        [
            ("c_p1", 1, "read_file", 0),
            ("c_p1", 2, "grep_search", 0),
            ("c_p1", 3, "run_command", 0),
            ("c_p1", 4, "edit_file", 0),
            ("c_p1", 5, "view_file", 1),  # inherited -> excluded
            ("c_p1", 6, "unknown_tool", 0),  # not in SAVED_TIME_TOOLS
            ("c_p2", 1, "view_file", 0),
            ("c_p2", 2, "list_dir", 0),
            ("c_p2", 3, "write_to_file", 0),
            ("c_none", 1, "find_by_name", 0),
            ("c_empty", 1, "read_file", 0),
            ("c_empty", 2, "run_command", 0),
        ],
    )
    conn.commit()


def test_tool_taxonomy_exports_and_values():
    from context_monitor import tools

    assert FILE_VIEW_TOOLS == ("view_file", "read_file")
    assert FILE_PATTERN_SEARCH_TOOLS == ("grep_search", "find_by_name")
    assert DIR_LIST_TOOLS == ("list_dir",)
    assert FILE_SEARCH_TOOLS == ("grep_search", "find_by_name", "list_dir")
    assert FILE_SEARCH_TOOLS == FILE_PATTERN_SEARCH_TOOLS + DIR_LIST_TOOLS
    assert READ_ACTION_TOOLS == FILE_VIEW_TOOLS + FILE_SEARCH_TOOLS
    assert COMMAND_ACTION_TOOLS == ("run_command",)
    assert EDIT_ACTION_TOOLS == (
        "write_to_file",
        "write_file",
        "replace_file_content",
        "edit_file",
        "multi_replace_file_content",
    )
    assert SAVED_TIME_TOOLS == (
        READ_ACTION_TOOLS + COMMAND_ACTION_TOOLS + EDIT_ACTION_TOOLS
    )
    assert len(SAVED_TIME_TOOLS) == len(set(SAVED_TIME_TOOLS))

    taxonomy_symbols = (
        "FILE_VIEW_TOOLS",
        "FILE_PATTERN_SEARCH_TOOLS",
        "DIR_LIST_TOOLS",
        "FILE_SEARCH_TOOLS",
        "READ_ACTION_TOOLS",
        "COMMAND_ACTION_TOOLS",
        "EDIT_ACTION_TOOLS",
        "SAVED_TIME_TOOLS",
    )
    for sym in taxonomy_symbols:
        assert sym in tools.__all__
        assert sym in timings.__all__
        assert getattr(timings, sym) == getattr(tools, sym)

    for sym in ("extract_tool_target_path", "count_edited_lines"):
        assert sym in tools.__all__
        assert sym in context_monitor.__all__

    for sym in ("FILE_PATTERN_SEARCH_TOOLS", "DIR_LIST_TOOLS"):
        assert sym in context_monitor.__all__

    assert "query_saved_action_counts" in db.__all__
    assert "query_saved_action_counts" in context_monitor.__all__


@pytest.mark.parametrize(
    ("key", "value", "expected"),
    [
        ("Path", "/repo/a.py", "/repo/a.py"),
        ("path", "/repo/b.py", "/repo/b.py"),
        ("TargetFile", "/repo/c.py", "/repo/c.py"),
        ("target_file", "/repo/d.py", "/repo/d.py"),
        ("AbsolutePath", "/repo/e.py", "/repo/e.py"),
        ("SearchPath", "/repo/f", "/repo/f"),
        ("DirectoryPath", "/repo/g", "/repo/g"),
        ("SearchDirectory", "/repo/h", "/repo/h"),
        ("search_directory", "/repo/i", "/repo/i"),
        ("Path", pathlib.Path("/repo/pathlib.py"), "/repo/pathlib.py"),
        ("TargetFile", "  \"'/repo/quoted.py'\"  ", "/repo/quoted.py"),
    ],
)
def test_extract_tool_target_path_valid_keys(key, value, expected):
    assert extract_tool_target_path({key: value}) == expected


def test_extract_tool_target_path_edge_cases():
    assert extract_tool_target_path(None) is None
    assert extract_tool_target_path([]) is None
    assert extract_tool_target_path("x") is None
    assert extract_tool_target_path({}) is None
    assert extract_tool_target_path({"DirectoryPath": None}) is None
    assert extract_tool_target_path({"Path": 123}) is None
    assert extract_tool_target_path({"Path": True}) is None
    assert extract_tool_target_path({"Path": '""'}) is None
    assert extract_tool_target_path({"Path": "  ''  "}) is None
    assert (
        extract_tool_target_path({"Path": ["a"], "TargetFile": "/repo/x.py"})
        == "/repo/x.py"
    )
    assert (
        extract_tool_target_path({"Path": "", "search_directory": "/repo/dir"})
        == "/repo/dir"
    )


def test_count_edited_lines():
    assert (
        count_edited_lines(
            {
                "Edits": [
                    {"Target": "a", "Replacement": "1\n2"},
                    {"Target": "b", "Replacement": "3"},
                ]
            }
        )
        == 3
    )
    assert (
        count_edited_lines(
            {
                "ReplacementChunks": [
                    {"ReplacementContent": "a\nb"},
                    {"ReplacementContent": ""},
                ]
            }
        )
        == 2
    )
    assert count_edited_lines({"Replacement": "x\ny\nz"}) == 3
    assert count_edited_lines({"ReplacementContent": "one"}) == 1
    assert count_edited_lines({"Edits": [], "Replacement": "a\nb"}) == 2
    assert (
        count_edited_lines(
            {"Edits": [{"Replacement": ""}], "Replacement": "should_not_fall_through"}
        )
        == 0
    )
    assert count_edited_lines({"Edits": ["bad", None, {"Replacement": "ok"}]}) == 1
    assert count_edited_lines(None) == 0
    assert count_edited_lines("not a dict") == 0
    assert count_edited_lines({}) == 0


def test_query_saved_action_counts_filters_and_row_factory():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    try:
        _seed_db(conn)
        cur = conn.cursor()

        # p1: read_file(1) + grep_search(1) => views=1, reads=2, cmds=1, edits=1
        assert query_saved_action_counts(cur, "p1") == (1, 2, 1, 1)

        # (unassigned): c_none(find_by_name) + c_empty(read_file, run_command)
        assert query_saved_action_counts(cur, "(unassigned)") == (1, 2, 1, 0)

        # Global (None and "")
        assert query_saved_action_counts(cur, None) == (3, 6, 2, 2)
        assert query_saved_action_counts(cur, "") == (3, 6, 2, 2)

        # Non-existent project
        assert query_saved_action_counts(cur, "missing") == (0, 0, 0, 0)

        # Raw tuple cursor compatibility
        raw_conn = sqlite3.connect(":memory:")
        try:
            raw_conn.row_factory = None
            _seed_db(raw_conn)
            assert query_saved_action_counts(raw_conn.cursor(), "p1") == (1, 2, 1, 1)
        finally:
            raw_conn.close()
    finally:
        conn.close()


def test_query_saved_action_counts_empty_db():
    conn = sqlite3.connect(":memory:")
    try:
        init_db(conn)
        assert query_saved_action_counts(conn.cursor()) == (0, 0, 0, 0)
    finally:
        conn.close()


def test_query_saved_action_counts_pre_migration_schema():
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE TABLE conversations (id TEXT PRIMARY KEY, project TEXT)")
        conn.execute(
            "CREATE TABLE tool_executions (id INTEGER PRIMARY KEY, conversation_id TEXT, tool_name TEXT)"
        )
        conn.execute("INSERT INTO conversations VALUES ('c1', 'p1')")
        conn.execute("INSERT INTO tool_executions VALUES (1, 'c1', 'read_file')")
        conn.execute("INSERT INTO tool_executions VALUES (2, 'c1', 'grep_search')")
        conn.execute("INSERT INTO tool_executions VALUES (3, 'c1', 'run_command')")
        conn.execute("INSERT INTO tool_executions VALUES (4, 'c1', 'edit_file')")
        conn.commit()
        assert query_saved_action_counts(conn.cursor()) == (1, 2, 1, 1)
        assert query_saved_action_counts(conn.cursor(), "p1") == (1, 2, 1, 1)
    finally:
        conn.close()


def test_query_saved_action_counts_uses_covering_index():
    conn = sqlite3.connect(":memory:")
    try:
        _seed_db(conn)
        placeholders = ",".join("?" for _ in SAVED_TIME_TOOLS)
        plan_rows = conn.execute(
            f"EXPLAIN QUERY PLAN SELECT tool_name, COUNT(*) FROM tool_executions "
            f"WHERE tool_name IN ({placeholders}) AND COALESCE(is_inherited, 0) = 0 "
            f"GROUP BY tool_name",
            SAVED_TIME_TOOLS,
        ).fetchall()
        details = " ".join(str(r[3]) for r in plan_rows)
        assert "COVERING INDEX idx_tool_exec_name_cov" in details
    finally:
        conn.close()
