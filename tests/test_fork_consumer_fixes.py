from __future__ import annotations

import json
import re
import sqlite3
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from context_monitor.dashboard.api_routes import (
    query_conversations_list,
    query_mcp_data,
    query_session_details,
)
from context_monitor.db import get_db_connection, init_db, invalidate_rollups_sync_cache
from context_monitor.quota import calculate_quota_pacing


def _run_node(script: str) -> dict:
    res = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        check=True,
        cwd=Path.cwd(),
    )
    return json.loads(res.stdout)


def test_quota_pacing_syncs_stale_rollups_when_window_has_only_inherited_steps(tmp_path: Path) -> None:
    db_file = tmp_path / "pacing.db"
    init_db(db_file)
    now = datetime.now(timezone.utc)
    t_recent = (now - timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
    h_recent = (now - timedelta(minutes=10)).strftime("%Y-%m-%dT%H")
    reset_iso = (now + timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ")

    with get_db_connection(db_file) as conn:
        conn.execute(
            "INSERT INTO conversations (id, title, model_name, forked_from_id, fork_step_index) VALUES ('f1', 'Fork', 'Gemini 3.1 Pro', 'p1', 1)"
        )
        conn.execute(
            """
            INSERT INTO steps (
                conversation_id, step_index, created_at, step_type, model_name,
                est_tokens, billed_input_tokens, billed_output_tokens, is_inherited
            ) VALUES ('f1', 1, ?, 'PLANNER_RESPONSE', 'Gemini 3.1 Pro', 5000, 20000, 1000, 1)
            """,
            (t_recent,),
        )
        # Seed stale pre-fix rollup row containing those inherited tokens
        conn.execute(
            """
            INSERT INTO hourly_step_rollups (hour_key, conversation_id, step_count, est_tokens, billed_tokens, billed_cost)
            VALUES (?, 'f1', 1, 5000, 21000, 0.50)
            """,
            (h_recent,),
        )
        conn.commit()
        invalidate_rollups_sync_cache()

        pacing = calculate_quota_pacing(
            remaining_fraction=0.90,
            reset_time_iso=reset_iso,
            window_hours=5.0,
            conn=conn,
            bucket_id="gemini-5h",
            now=now,
        )
        assert pacing["billed_tph"] == 0.0
        assert pacing["est_tph"] == 0.0


def test_api_routes_mcp_project_partial_fork_schema_and_zero_own_step_session_details(tmp_path: Path) -> None:
    db_file = tmp_path / "api_fixes.db"
    init_db(db_file)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    with get_db_connection(db_file) as conn:
        conn.execute(
            """
            INSERT INTO conversations (
                id, title, project, model_name, created_at, updated_at,
                total_steps, total_tokens, billed_cost, billed_input_tokens, billed_output_tokens,
                active_agent_seconds, forked_from_id, fork_step_index
            ) VALUES ('f0', 'Zero Own Fork', 'projA', 'Gemini 3.1 Pro', ?, ?, 0, 0, 0.0, 10000, 0, 60.0, 'p0', 2)
            """,
            (now, now),
        )
        conn.execute(
            "INSERT INTO conversations (id, title, project, model_name, created_at, updated_at) VALUES ('cB', 'Other', 'projB', 'Gemini 3.1 Pro', ?, ?)",
            (now, now),
        )
        conn.executemany(
            """
            INSERT INTO steps (
                conversation_id, step_index, created_at, step_type, model_name,
                est_tokens, billed_input_tokens, cache_read_tokens, is_inherited
            ) VALUES (?, ?, ?, 'PLANNER_RESPONSE', 'Gemini 3.1 Pro', ?, ?, ?, ?)
            """,
            [
                ("f0", 1, now, 500, 10000, 9000, 1),
                ("f0", 2, now, 500, 10000, 9000, 1),
            ],
        )
        conn.executemany(
            "INSERT INTO tool_executions (conversation_id, step_index, tool_name, mcp_server, mcp_tool, is_inherited) VALUES (?, ?, ?, ?, ?, 0)",
            [
                ("f0", 1, "mcp:srv:t1", "srv", "t1"),
                ("cB", 1, "mcp:srv:t1", "srv", "t1"),
                ("cB", 2, "mcp:srv:t1", "srv", "t1"),
            ],
        )
        conn.commit()

        mcp = query_mcp_data(conn, project="projA")
        assert len(mcp) == 1
        assert mcp[0]["calls"] == 1
        assert mcp[0]["tools"][0]["calls"] == 1

        details = query_session_details(conn, "f0")
        assert details["conversation"]["total_steps"] == 0
        assert details["conversation"]["total_tokens"] == 0
        assert details["conversation"]["active_context_tpm"] == 0.0
        assert details["conversation"]["cache_hit_rate"] == 0.0

    # Partially migrated DB with forked_from_id but WITHOUT fork_step_index must not raise OperationalError
    partial_db = tmp_path / "partial.db"
    pconn = sqlite3.connect(partial_db)
    pconn.row_factory = sqlite3.Row
    pconn.executescript(
        f"""
        CREATE TABLE conversations (
            id TEXT PRIMARY KEY, title TEXT, project TEXT, model_name TEXT, created_at TEXT, updated_at TEXT,
            total_steps INTEGER DEFAULT 0, total_tokens INTEGER DEFAULT 0, duration_seconds REAL DEFAULT 0.0,
            active_agent_seconds REAL DEFAULT 0.0, active_pairing_seconds REAL DEFAULT 0.0,
            billed_cost REAL DEFAULT 0.0, billed_input_tokens INTEGER DEFAULT 0, billed_output_tokens INTEGER DEFAULT 0,
            parent_id TEXT, root_id TEXT, depth INTEGER DEFAULT 0, subagent_role TEXT, subagent_type TEXT,
            invoking_step_index INTEGER, compaction_count INTEGER DEFAULT 0, pruned_tokens INTEGER DEFAULT 0,
            forked_from_id TEXT
        );
        INSERT INTO conversations (id, title, created_at, updated_at, forked_from_id)
        VALUES ('p1', 'Partial', '{now}', '{now}', 'orig');
        """
    )
    pconn.commit()
    try:
        with patch("context_monitor.quota.discover_language_server_credentials", return_value=(None, None)):
            rows = query_conversations_list(pconn, view_mode="hierarchy")
        assert len(rows) == 1
        assert rows[0]["forked_from_id"] == "orig"
        assert rows[0]["fork_step_index"] is None
    finally:
        pconn.close()


def test_sidecar_and_script_js_preserve_zero_own_step_fork_totals(tmp_path: Path) -> None:
    db_file = tmp_path / "sidecar_zero.db"
    init_db(db_file)
    now = datetime.now(timezone.utc)
    now_ms = int(now.timestamp() * 1000)
    t_old = (now - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")

    with get_db_connection(db_file) as conn:
        conn.execute(
            """
            INSERT INTO conversations (
                id, title, model_name, created_at, updated_at,
                total_steps, total_tokens, billed_cost, forked_from_id, fork_step_index
            ) VALUES ('f0', 'Fresh Fork', 'Gemini 3.1 Pro', ?, ?, 0, 0, 0.0, 'p0', 2)
            """,
            (t_old, t_old),
        )
        conn.executemany(
            "INSERT INTO steps (conversation_id, step_index, created_at, step_type, category, est_tokens, model_name, is_inherited) VALUES ('f0', ?, ?, 'USER_INPUT', 'User', 5000, 'Gemini 3.1 Pro', 1)",
            [(1, t_old), (2, t_old)],
        )
        conn.commit()

    out = _run_node(
        f"""
        import {{ DatabaseSync }} from 'node:sqlite';
        import {{ getSessionData }} from './sidecars/panel/query.mjs';
        const db = new DatabaseSync({json.dumps(str(db_file))}, {{ readOnly: true }});
        console.log(JSON.stringify(getSessionData(db, 'f0', null, {now_ms})));
        """
    )
    assert out["active_tokens"] == 10_000
    assert out["total_steps"] == 0
    assert out["total_tokens"] == 0

    # Syntax-check script.js and execute the modalSteps stepVal expression directly in Node
    script_path = Path("src/context_monitor/dashboard/static/script.js")
    subprocess.run(["node", "--check", str(script_path)], check=True)
    script_src = script_path.read_text(encoding="utf-8")
    m = re.search(
        r"if\s*\(modalStepsEl\)\s*\{\s*const stepVal\s*=\s*(.+?);",
        script_src,
        re.DOTALL,
    )
    assert m is not None
    step_val_expr = m.group(1)
    js_eval = _run_node(
        f"""
        const calc = (conv, data) => ({step_val_expr});
        const steps = [{{ is_inherited: 1 }}, {{ is_inherited: 1 }}, {{ is_inherited: 0 }}];
        console.log(JSON.stringify({{
          zeroFork: calc({{ total_steps: 0 }}, {{ steps }}),
          nullFallback: calc({{ total_steps: null }}, {{ steps }})
        }}));
        """
    )
    assert js_eval["zeroFork"] == 0
    assert js_eval["nullFallback"] == 1
