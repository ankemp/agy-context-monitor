from __future__ import annotations

import sqlite3
from pathlib import Path
from unittest.mock import patch

from context_monitor.db import (
    ensure_rollups_synced,
    get_db_connection,
    init_db,
    invalidate_rollups_sync_cache,
)
from context_monitor.subagent import (
    apply_native_step_models_fallback,
    upsert_dispatched_subagent_stubs,
)


def test_init_db_rebuilds_stale_covering_indexes_on_upgraded_db(tmp_path: Path) -> None:
    db_file = tmp_path / "upgraded.db"
    raw = sqlite3.connect(db_file)
    raw.executescript(
        """
        CREATE TABLE conversations (id TEXT PRIMARY KEY, model_name TEXT, project TEXT);
        CREATE TABLE steps (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            conversation_id TEXT NOT NULL,
            step_index INTEGER NOT NULL,
            model_name TEXT,
            billed_input_tokens INTEGER DEFAULT 0,
            billed_output_tokens INTEGER DEFAULT 0,
            est_tokens INTEGER DEFAULT 0,
            created_at TEXT
        );
        CREATE TABLE tool_executions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            conversation_id TEXT NOT NULL,
            step_index INTEGER NOT NULL,
            tool_name TEXT NOT NULL,
            mcp_server TEXT,
            mcp_tool TEXT,
            target_path TEXT,
            is_error INTEGER DEFAULT 0
        );
        CREATE INDEX idx_steps_model_billed ON steps(model_name, billed_input_tokens, billed_output_tokens, est_tokens);
        CREATE INDEX idx_tool_exec_name_cov ON tool_executions(tool_name, conversation_id, mcp_server);
        CREATE INDEX idx_tool_exec_path_cov ON tool_executions(target_path, conversation_id, tool_name) WHERE target_path IS NOT NULL AND target_path != '';
        CREATE INDEX idx_tool_exec_mcp_cov ON tool_executions(mcp_server, mcp_tool, conversation_id, is_error) WHERE mcp_server IS NOT NULL;
        PRAGMA user_version = 4;
        """
    )
    raw.commit()
    raw.close()

    init_db(db_file)
    with get_db_connection(db_file) as conn:
        assert conn.execute("PRAGMA user_version;").fetchone()[0] == 4
        step_idx_cols = [r[2] for r in conn.execute("PRAGMA index_info(idx_steps_model_billed)").fetchall()]
        assert "cache_read_tokens" in step_idx_cols
        assert "is_inherited" in step_idx_cols

        for idx_name in ("idx_tool_exec_name_cov", "idx_tool_exec_path_cov", "idx_tool_exec_mcp_cov"):
            cols = [r[2] for r in conn.execute(f"PRAGMA index_info({idx_name})").fetchall()]
            assert "is_inherited" in cols

        plan_steps = " ".join(
            r[3]
            for r in conn.execute(
                "EXPLAIN QUERY PLAN SELECT model_name, COUNT(*), SUM(billed_input_tokens + billed_output_tokens), SUM(est_tokens), SUM(COALESCE(cache_read_tokens, 0)) FROM steps WHERE 1=1 AND COALESCE(is_inherited, 0) = 0 GROUP BY model_name"
            ).fetchall()
        )
        assert "COVERING INDEX idx_steps_model_billed" in plan_steps

        plan_tools = " ".join(
            r[3]
            for r in conn.execute(
                "EXPLAIN QUERY PLAN SELECT tool_name, mcp_server, COUNT(*), COUNT(DISTINCT conversation_id) FROM tool_executions WHERE 1=1 AND COALESCE(is_inherited, 0) = 0 GROUP BY tool_name"
            ).fetchall()
        )
        assert "COVERING INDEX idx_tool_exec_name_cov" in plan_tools


def test_ensure_rollups_synced_skips_rebuild_when_only_inherited_steps_exist(tmp_path: Path) -> None:
    db_file = tmp_path / "inherited_only.db"
    init_db(db_file)
    with get_db_connection(db_file) as conn:
        conn.execute(
            "INSERT INTO conversations (id, title, model_name, forked_from_id, fork_step_index) VALUES ('f1', 'Fork', 'Gemini 3.1 Pro', 'p1', 2)"
        )
        conn.execute(
            "INSERT INTO steps (conversation_id, step_index, created_at, est_tokens, is_inherited) VALUES ('f1', 1, '2026-12-11T15:00:00Z', 500, 1)"
        )
        conn.commit()
        invalidate_rollups_sync_cache()

        with patch("context_monitor.db._rebuild_hourly_rollups") as mock_rebuild:
            ensure_rollups_synced(conn, force=False)
            ensure_rollups_synced(conn, force=False)
            assert mock_rebuild.call_count == 0


def test_upsert_dispatched_subagent_stubs_preserves_zero_own_step_fork_with_steps(tmp_path: Path) -> None:
    db_file = tmp_path / "stub_guard.db"
    init_db(db_file)
    parent_id = "11111111-1111-4111-8111-111111111111"
    fork_id = "22222222-2222-4222-8222-222222222222"
    matched_fork_id = "33333333-3333-4333-8333-333333333333"
    empty_stub_id = "44444444-4444-4444-8444-444444444444"

    with get_db_connection(db_file) as conn:
        conn.execute("INSERT INTO conversations (id, title, model_name) VALUES (?, 'Parent', 'Gemini 3.1 Pro')", (parent_id,))
        # 0-own-step fork NOT in parent's dispatched list (must NOT be purged because it has steps)
        conn.execute(
            "INSERT INTO conversations (id, title, parent_id, root_id, depth, total_steps, model_name, forked_from_id, fork_step_index) VALUES (?, 'Forked Sub', ?, ?, 1, 0, 'Claude Sonnet 4.6', 'orig', 2)",
            (fork_id, parent_id, parent_id),
        )
        conn.execute("INSERT INTO steps (conversation_id, step_index, est_tokens, is_inherited) VALUES (?, 1, 500, 1)", (fork_id,))
        # 0-own-step fork IN parent's dispatched list (must keep its model_name)
        conn.execute(
            "INSERT INTO conversations (id, title, parent_id, root_id, depth, total_steps, model_name, models_used, forked_from_id, fork_step_index) VALUES (?, 'Matched Fork', ?, ?, 1, 0, 'Claude Sonnet 4.6', 'Claude Sonnet 4.6', 'orig', 2)",
            (matched_fork_id, parent_id, parent_id),
        )
        conn.execute("INSERT INTO steps (conversation_id, step_index, est_tokens, is_inherited) VALUES (?, 1, 500, 1)", (matched_fork_id,))
        # Genuine empty 0-step orphan stub (no steps rows -> MUST still be purged)
        conn.execute(
            "INSERT INTO conversations (id, title, parent_id, root_id, depth, total_steps) VALUES (?, 'Empty Stub', ?, ?, 1, 0)",
            (empty_stub_id, parent_id, parent_id),
        )
        conn.commit()

        upsert_dispatched_subagent_stubs(
            conn,
            parent_id=parent_id,
            root_id=parent_id,
            parent_depth=0,
            parent_title="Parent",
            parent_project="demo",
            parent_model="Gemini 3.1 Pro",
            dispatched_subagents=[{"id": matched_fork_id, "role": "Worker", "type": "self", "model": "inherit", "step_index": 5}],
        )
        conn.commit()

        assert conn.execute("SELECT id FROM conversations WHERE id = ?", (fork_id,)).fetchone() is not None
        assert conn.execute("SELECT id FROM conversations WHERE id = ?", (empty_stub_id,)).fetchone() is None
        matched = conn.execute("SELECT model_name, models_used FROM conversations WHERE id = ?", (matched_fork_id,)).fetchone()
        assert matched["model_name"] == "Claude Sonnet 4.6"
        assert matched["models_used"] == "Claude Sonnet 4.6"


def test_apply_native_step_models_fallback_scopes_fork_own_steps() -> None:
    steps = [
        {"step_index": 1, "model_name": None},
        {"step_index": 2, "model_name": None},
        {"step_index": 3, "model_name": None},
        {"step_index": 4, "model_name": None},
    ]
    first_m, cur_m, models_used, transitions = apply_native_step_models_fallback(
        {2: "Gemini 2.5 Flash", 4: "Gemini 3.1 Pro"},
        steps,
        fork_step_index=2,
    )
    assert first_m == "Gemini 3.1 Pro"
    assert cur_m == "Gemini 3.1 Pro"
    assert models_used == ["Gemini 3.1 Pro"]
    assert transitions == ["Gemini 3.1 Pro"]
    assert steps[2]["model_name"] == "Gemini 3.1 Pro"
    assert steps[3]["model_name"] == "Gemini 3.1 Pro"
