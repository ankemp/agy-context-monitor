from __future__ import annotations

import sqlite3
from pathlib import Path

from context_monitor.db import (
    _query_rollup_sync_stats,
    ensure_rollups_synced,
    get_db_connection,
    has_column,
    init_db,
    invalidate_rollups_sync_cache,
    non_inherited_sql,
    refresh_conversation_rollups,
)


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def test_init_db_fresh_and_legacy_migration_adds_fork_columns(tmp_path: Path) -> None:
    fresh_db = tmp_path / "fresh.db"
    init_db(fresh_db)
    with get_db_connection(fresh_db) as conn:
        assert {"forked_from_id", "fork_step_index"} <= _table_columns(conn, "conversations")
        assert "is_inherited" in _table_columns(conn, "steps")
        assert "is_inherited" in _table_columns(conn, "tool_executions")
        assert has_column(conn, "steps", "is_inherited") is True
        assert non_inherited_sql(conn, "steps", "s") == " AND COALESCE(s.is_inherited, 0) = 0"
        idx_names = {
            r[1]
            for r in conn.execute("PRAGMA index_list(conversations)").fetchall()
        }
        assert "idx_conversations_forked_from_id" in idx_names

    # Legacy DB without fork columns returns False / empty filter before migration and upgrades cleanly
    legacy_db = tmp_path / "legacy.db"
    raw = sqlite3.connect(legacy_db)
    raw.executescript(
        """
        CREATE TABLE conversations (id TEXT PRIMARY KEY, title TEXT, model_name TEXT);
        CREATE TABLE steps (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            conversation_id TEXT NOT NULL,
            step_index INTEGER NOT NULL,
            created_at TEXT,
            est_tokens INTEGER DEFAULT 0
        );
        CREATE TABLE tool_executions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            conversation_id TEXT NOT NULL,
            step_index INTEGER NOT NULL,
            tool_name TEXT NOT NULL
        );
        """
    )
    raw.commit()
    assert has_column(raw, "steps", "is_inherited") is False
    assert non_inherited_sql(raw, "steps") == ""
    raw.close()

    init_db(legacy_db)
    with get_db_connection(legacy_db) as conn:
        assert {"forked_from_id", "fork_step_index"} <= _table_columns(conn, "conversations")
        assert "is_inherited" in _table_columns(conn, "steps")
        assert "is_inherited" in _table_columns(conn, "tool_executions")


def test_rollups_exclude_inherited_steps(tmp_path: Path) -> None:
    db_file = tmp_path / "rollups.db"
    init_db(db_file)
    with get_db_connection(db_file) as conn:
        conn.execute(
            """
            INSERT INTO conversations (id, title, model_name, forked_from_id, fork_step_index)
            VALUES ('fork-1', 'Forked', 'Gemini 3.1 Pro', 'parent-1', 10)
            """
        )
        conn.executemany(
            """
            INSERT INTO steps (
                conversation_id, step_index, created_at, step_type, model_name,
                est_tokens, billed_cost, billed_input_tokens, billed_output_tokens,
                cache_read_tokens, cache_savings_cost, is_inherited
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                ("fork-1", 1, "2026-12-11T15:00:00Z", "USER_INPUT", "Gemini 3.1 Pro", 500, 0.0, 0, 0, 0, 0.0, 1),
                ("fork-1", 10, "2026-12-11T15:01:00Z", "PLANNER_RESPONSE", "Gemini 3.1 Pro", 1000, 0.0, 0, 0, 0, 0.0, 1),
                ("fork-1", 11, "2026-12-21T17:00:00Z", "USER_INPUT", "Gemini 3.1 Pro", 200, 0.0, 0, 0, 0, 0.0, 0),
                ("fork-1", 12, "2026-12-21T17:01:00Z", "PLANNER_RESPONSE", "Gemini 3.1 Pro", 300, 0.25, 2000, 300, 1000, 0.05, 0),
            ],
        )
        conn.commit()

        refresh_conversation_rollups(conn, "fork-1")
        step_rollups = conn.execute(
            "SELECT hour_key, step_count, est_tokens, billed_tokens, billed_cost FROM hourly_step_rollups WHERE conversation_id = 'fork-1'"
        ).fetchall()
        assert len(step_rollups) == 1
        assert step_rollups[0]["hour_key"] == "2026-12-21T17"
        assert step_rollups[0]["step_count"] == 2
        assert step_rollups[0]["est_tokens"] == 500
        assert step_rollups[0]["billed_tokens"] == 2300
        assert abs(step_rollups[0]["billed_cost"] - 0.25) < 1e-9

        model_rollups = conn.execute(
            "SELECT hour_key, model_name, step_count, billed_tokens, billed_cost FROM hourly_model_rollups WHERE conversation_id = 'fork-1'"
        ).fetchall()
        assert len(model_rollups) == 1
        assert model_rollups[0]["hour_key"] == "2026-12-21T17"
        assert model_rollups[0]["step_count"] == 2

        # Non-forced ensure_rollups_synced + _query_rollup_sync_stats must see zero drift from inherited steps
        invalidate_rollups_sync_cache()
        step_stats, rollup_stats = _query_rollup_sync_stats(conn.cursor())
        assert step_stats == rollup_stats
        ensure_rollups_synced(conn, force=False)
        after_rows = conn.execute(
            "SELECT hour_key, step_count FROM hourly_step_rollups WHERE conversation_id = 'fork-1'"
        ).fetchall()
        assert [(r["hour_key"], r["step_count"]) for r in after_rows] == [("2026-12-21T17", 2)]
