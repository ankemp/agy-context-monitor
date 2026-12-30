from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from context_monitor.dashboard.api_routes import (
    _compute_node_active_tokens,
    query_conversations_list,
    query_hot_files_data,
    query_mcp_data,
    query_session_details,
    query_summary_data,
    query_tools_data,
)
from context_monitor.db import get_db_connection, init_db, refresh_conversation_rollups
from context_monitor.quota import _sum_window_billed_cost, get_hourly_activity_profile
from context_monitor.velocity import query_rolling_velocity
from scripts.analytics_query import _get_model_distribution, calculate_billed_cost


def _seed_fork_db(db_file: Path) -> tuple[str, str]:
    init_db(db_file)
    now = datetime.now(timezone.utc)
    t_old = (now - timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M:%SZ")
    t_new = (now - timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M:%SZ")

    with get_db_connection(db_file) as conn:
        conn.execute(
            """
            INSERT INTO conversations (
                id, title, project, model_name, models_used, created_at, updated_at,
                total_steps, total_tokens, billed_cost, billed_input_tokens, billed_output_tokens,
                tool_calls_count
            ) VALUES ('parent-1', 'Parent', 'demo', 'Gemini 3.1 Pro', 'Gemini 3.1 Pro', ?, ?, 2, 1500, 1.00, 10000, 1000, 1)
            """,
            (t_old, t_old),
        )
        conn.execute(
            """
            INSERT INTO conversations (
                id, title, project, model_name, models_used, created_at, updated_at,
                total_steps, total_tokens, billed_cost, billed_input_tokens, billed_output_tokens,
                tool_calls_count, forked_from_id, fork_step_index
            ) VALUES ('fork-1', 'Fork', 'demo', 'Gemini 3.1 Pro', 'Gemini 3.1 Pro', ?, ?, 2, 500, 0.25, 11000, 300, 1, 'parent-1', 2)
            """,
            (t_new, t_new),
        )
        conn.executemany(
            """
            INSERT INTO steps (
                conversation_id, step_index, created_at, source, step_type, category, activity,
                tool_or_source, characters, est_tokens, phase, model_name, detail,
                billed_cost, billed_input_tokens, billed_output_tokens, is_inherited
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                ("parent-1", 1, t_old, "user", "USER_INPUT", "User", "Prompt", "user", 2000, 500, "planning", "Gemini 3.1 Pro", "p", 0.0, 0, 0, 0),
                ("parent-1", 2, t_old, "assistant", "PLANNER_RESPONSE", "Assistant", "Reply", "assistant", 4000, 1000, "execution", "Gemini 3.1 Pro", "r", 1.00, 10000, 1000, 0),
                # Inherited copies in fork-1 (est_tokens preserved, billed zeroed, is_inherited=1)
                ("fork-1", 1, t_old, "user", "USER_INPUT", "User", "Prompt", "user", 2000, 500, "planning", "Gemini 3.1 Pro", "p", 0.0, 0, 0, 1),
                ("fork-1", 2, t_old, "assistant", "PLANNER_RESPONSE", "Assistant", "Reply", "assistant", 4000, 1000, "execution", "Gemini 3.1 Pro", "r", 0.0, 0, 0, 1),
                # Own new steps in fork-1
                ("fork-1", 3, t_new, "user", "USER_INPUT", "User", "Prompt", "user", 800, 200, "planning", "Gemini 3.1 Pro", "p2", 0.0, 0, 0, 0),
                ("fork-1", 4, t_new, "assistant", "PLANNER_RESPONSE", "Assistant", "Reply", "assistant", 1200, 300, "execution", "Gemini 3.1 Pro", "r2", 0.25, 11000, 300, 0),
            ],
        )
        conn.executemany(
            """
            INSERT INTO tool_executions (
                conversation_id, step_index, tool_name, mcp_server, mcp_tool, target_path, is_inherited
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            [
                ("parent-1", 2, "mcp:srv:toolA", "srv", "toolA", "/repo/hot.py", 0),
                # Inherited copy in fork-1 must be excluded from global tool/MCP/hot-file counts
                ("fork-1", 2, "mcp:srv:toolA", "srv", "toolA", "/repo/hot.py", 1),
                ("fork-1", 2, "read_file", None, None, "/repo/hot.py", 1),
                # Own new tool in fork-1
                ("fork-1", 4, "edit_file", None, None, "/repo/branch.py", 0),
            ],
        )
        conn.commit()
        refresh_conversation_rollups(conn, "parent-1")
        refresh_conversation_rollups(conn, "fork-1")
    return t_old, t_new


def test_python_consumers_exclude_inherited_but_preserve_live_context(tmp_path: Path) -> None:
    db_file = tmp_path / "queries.db"
    _seed_fork_db(db_file)

    with get_db_connection(db_file) as conn:
        # 1. Dashboard summary, tools, MCP, hot files exclude inherited rows
        with patch("context_monitor.quota.discover_language_server_credentials", return_value=(None, None)):
            summary = query_summary_data(conn)
        phase_steps = sum(p["steps"] for p in summary["phases"])
        assert phase_steps == 4  # 2 parent + 2 own fork steps (not 6)
        cat_tokens = sum(c["tokens"] for c in summary["categories"])
        assert cat_tokens == 2000  # 1500 + 500 (not 3500)
        assert summary["saved_edits"] == 1
        assert summary["saved_reads"] == 0
        assert summary["saved_seconds"] == 120

        tools = query_tools_data(conn)
        tool_counts = {t["tool_name"]: t["total_calls"] for t in tools}
        assert tool_counts["mcp:srv:toolA"] == 1
        assert tool_counts["edit_file"] == 1

        mcp = query_mcp_data(conn)
        assert mcp[0]["calls"] == 1

        hot = query_hot_files_data(conn)
        hot_by_path = {h["path"]: h for h in hot}
        assert hot_by_path["/repo/hot.py"]["touches"] == 1
        assert hot_by_path["/repo/hot.py"]["views"] == 0
        assert hot_by_path["/repo/branch.py"]["touches"] == 1
        assert hot_by_path["/repo/branch.py"]["edits"] == 1
        assert hot_by_path["/repo/branch.py"]["is_dir"] is False

        # 2. Conversation list & session details expose fork metadata + keep live context
        conv_list = query_conversations_list(conn, view_mode="hierarchy")
        by_id = {c["id"]: c for c in conv_list}
        assert by_id["fork-1"]["forked_from_id"] == "parent-1"
        assert by_id["fork-1"]["fork_step_index"] == 2
        assert by_id["parent-1"]["forked_from_id"] is None

        details = query_session_details(conn, "fork-1")
        assert details["conversation"]["forked_from_id"] == "parent-1"
        assert [(s["step_index"], s["is_inherited"]) for s in details["steps"]] == [
            (1, 1), (2, 1), (3, 0), (4, 0)
        ]
        # Live active context for fork-1 uses latest PR (11000 + 300)
        assert _compute_node_active_tokens(conn.cursor(), "fork-1", 500) == 11_300

        # 3. Quota & velocity exclude inherited steps
        now = datetime.now(timezone.utc)
        win_cost = _sum_window_billed_cost(conn, now - timedelta(hours=1), now + timedelta(minutes=5), is_3p=False)
        assert abs(win_cost - 1.25) < 1e-9

        vel = query_rolling_velocity(conn, now=now)
        # 60m context tokens must be 1500 + 500 = 2000 (not 3500)
        assert vel["rolling_60m_context_tokens"] == 2000

        profile = get_hourly_activity_profile(conn)
        assert profile is not None

        # 4. analytics_query helpers exclude inherited steps
        billed_cost, _billed_in, _billed_out = calculate_billed_cost(conn)
        assert abs(billed_cost - 1.25) < 1e-9
        model_dist = _get_model_distribution(conn.cursor())
        assert model_dist[0][1]["step_count"] == 4


def test_python_consumers_tolerate_pre_migration_db_without_fork_columns(tmp_path: Path) -> None:
    db_file = tmp_path / "legacy_queries.db"
    now = datetime.now(timezone.utc)
    t_now = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    conn = sqlite3.connect(db_file)
    conn.row_factory = sqlite3.Row
    conn.executescript(
        f"""
        CREATE TABLE conversations (
            id TEXT PRIMARY KEY, title TEXT, project TEXT, model_name TEXT, created_at TEXT, updated_at TEXT,
            total_steps INTEGER DEFAULT 0, total_characters INTEGER DEFAULT 0, total_tokens INTEGER DEFAULT 0,
            duration_seconds REAL DEFAULT 0.0, active_agent_seconds REAL DEFAULT 0.0, active_pairing_seconds REAL DEFAULT 0.0,
            thinking_tokens INTEGER DEFAULT 0, user_prompts INTEGER DEFAULT 0, tool_calls_count INTEGER DEFAULT 0,
            redundant_file_reads INTEGER DEFAULT 0, lines_written INTEGER DEFAULT 0, lines_edited INTEGER DEFAULT 0,
            failed_tool_calls INTEGER DEFAULT 0, billed_cost REAL DEFAULT 0.0, billed_input_tokens INTEGER DEFAULT 0,
            billed_output_tokens INTEGER DEFAULT 0, parent_id TEXT, root_id TEXT, depth INTEGER DEFAULT 0,
            subagent_role TEXT, subagent_type TEXT, invoking_step_index INTEGER, compaction_count INTEGER DEFAULT 0,
            pruned_tokens INTEGER DEFAULT 0
        );
        CREATE TABLE steps (
            id INTEGER PRIMARY KEY AUTOINCREMENT, conversation_id TEXT, step_index INTEGER, created_at TEXT,
            source TEXT, step_type TEXT, category TEXT, activity TEXT, tool_or_source TEXT, characters INTEGER DEFAULT 0,
            est_tokens INTEGER DEFAULT 0, thinking_tokens INTEGER DEFAULT 0, phase TEXT, model_name TEXT, detail TEXT,
            billed_cost REAL DEFAULT 0.0, billed_input_tokens INTEGER DEFAULT 0, billed_output_tokens INTEGER DEFAULT 0
        );
        CREATE TABLE tool_executions (
            id INTEGER PRIMARY KEY AUTOINCREMENT, conversation_id TEXT, step_index INTEGER, tool_name TEXT,
            mcp_server TEXT, mcp_tool TEXT, target_path TEXT, command_line TEXT, exit_code INTEGER, is_error INTEGER DEFAULT 0
        );
        CREATE TABLE transcript_blocks (
            id INTEGER PRIMARY KEY AUTOINCREMENT, conversation_id TEXT, step_index INTEGER, block_type TEXT,
            content TEXT, block_hash TEXT, call_id TEXT
        );
        INSERT INTO conversations (id, title, project, model_name, created_at, updated_at, total_steps, total_tokens, billed_cost, billed_input_tokens, billed_output_tokens)
        VALUES ('c1', 'Legacy', 'demo', 'Gemini 3.1 Pro', '{t_now}', '{t_now}', 1, 500, 1.0, 5000, 500);
        INSERT INTO steps (conversation_id, step_index, created_at, source, step_type, category, activity, tool_or_source, characters, est_tokens, phase, model_name, detail, billed_cost, billed_input_tokens, billed_output_tokens)
        VALUES ('c1', 1, '{t_now}', 'assistant', 'PLANNER_RESPONSE', 'Assistant', 'Reply', 'assistant', 2000, 500, 'execution', 'Gemini 3.1 Pro', 'd', 1.0, 5000, 500);
        INSERT INTO tool_executions (conversation_id, step_index, tool_name, mcp_server, mcp_tool, target_path)
        VALUES ('c1', 1, 'edit_file', NULL, NULL, '/repo/a.py');
        """
    )
    conn.commit()
    try:
        with patch("context_monitor.quota.discover_language_server_credentials", return_value=(None, None)):
            summary = query_summary_data(conn)
        assert summary["phases"][0]["steps"] == 1
        assert query_tools_data(conn)[0]["total_calls"] == 1
        assert query_hot_files_data(conn)[0]["touches"] == 1
        conv_list = query_conversations_list(conn, view_mode="hierarchy")
        assert conv_list[0]["forked_from_id"] is None
        details = query_session_details(conn, "c1")
        assert details["steps"][0]["is_inherited"] == 0
        assert abs(_sum_window_billed_cost(conn, now - timedelta(hours=1), now + timedelta(minutes=5), is_3p=False) - 1.0) < 1e-9
        assert query_rolling_velocity(conn, now=now)["rolling_60m_context_tokens"] == 500
        assert abs(calculate_billed_cost(conn)[0] - 1.0) < 1e-9
        assert _get_model_distribution(conn.cursor())[0][1]["step_count"] == 1
    finally:
        conn.close()
