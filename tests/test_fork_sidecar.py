from __future__ import annotations

import json
import sqlite3
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

from context_monitor.db import get_db_connection, init_db, refresh_conversation_rollups


def _run_node(script: str) -> dict:
    res = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        check=True,
        cwd=Path.cwd(),
    )
    return json.loads(res.stdout)


def test_sidecar_query_and_ls_quota_exclude_inherited_and_expose_fork_fields(tmp_path: Path) -> None:
    db_file = tmp_path / "sidecar_fork.db"
    init_db(db_file)
    now = datetime.now(timezone.utc)
    now_ms = int(now.timestamp() * 1000)
    t_old = (now - timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ")
    t_new = (now - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    reset_iso = (now + timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ")

    with get_db_connection(db_file) as conn:
        conn.execute(
            """
            INSERT INTO conversations (
                id, title, model_name, created_at, updated_at,
                total_steps, total_tokens, billed_cost, billed_input_tokens, billed_output_tokens,
                forked_from_id, fork_step_index
            ) VALUES ('fork-s1', 'Forked Session', 'Gemini 3.1 Pro', ?, ?, 2, 500, 250.0, 15000, 300, 'parent-s1', 2)
            """,
            (t_new, t_new),
        )
        conn.executemany(
            """
            INSERT INTO steps (
                conversation_id, step_index, created_at, step_type, category, activity,
                tool_or_source, est_tokens, model_name, detail,
                billed_cost, billed_input_tokens, billed_output_tokens, is_inherited
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                # Inherited prefix steps (even if billed_cost were non-zero, is_inherited=1 must be excluded)
                ("fork-s1", 1, t_old, "USER_INPUT", "User", "Prompt", "user", 4000, "Gemini 3.1 Pro", "old", 0.0, 0, 0, 1),
                ("fork-s1", 2, t_old, "PLANNER_RESPONSE", "Assistant", "Reply", "assistant", 6000, "Gemini 3.1 Pro", "old2", 400.0, 10000, 1000, 1),
                # Own new post-fork steps (billed_cost=250.0 -> 250 / 0.50 = 500.0 > 350.0 floor; leaking 400.0 would give 1300.0)
                ("fork-s1", 3, t_new, "USER_INPUT", "User", "Prompt", "user", 200, "Gemini 3.1 Pro", "new", 0.0, 0, 0, 0),
                ("fork-s1", 4, t_new, "PLANNER_RESPONSE", "Assistant", "Reply", "assistant", 300, "Gemini 3.1 Pro", "new2", 250.0, 15000, 300, 0),
            ],
        )
        conn.commit()
        refresh_conversation_rollups(conn, "fork-s1")

    node_code = f"""
    import {{ DatabaseSync }} from 'node:sqlite';
    import {{ getSessionData, getGlobalData, queryVelocityMetrics }} from './sidecars/panel/query.mjs';
    import {{ calibrateCapacity }} from './sidecars/panel/ls_quota.mjs';

    const db = new DatabaseSync({json.dumps(str(db_file))}, {{ readOnly: true }});
    const session = getSessionData(db, 'fork-s1', null, {now_ms});
    const global = getGlobalData(db, {now_ms});
    const velocity = queryVelocityMetrics(db, {{ now: {now_ms} }});
    const cal = calibrateCapacity(db, 'gemini-weekly', 0.50, {json.dumps(reset_iso)}, 400.0, 0, {now_ms});
    console.log(JSON.stringify({{ session, global, velocity, cal }}));
    """
    out = _run_node(node_code)

    # Session exposes fork metadata and keeps full active context (15000 + 300) + inherited categories
    assert out["session"]["forked_from_id"] == "parent-s1"
    assert out["session"]["fork_step_index"] == 2
    assert out["session"]["active_tokens"] == 15_300
    assert sum(c["tokens"] for c in out["session"]["categories"]) >= 10_500

    # Velocity 60m context tokens/hr must count ONLY own steps (500, not 10_500)
    assert out["velocity"]["rolling60mContextTph"] == 500

    # Global weekly cost must exclude inherited 400.0 -> equals 250.0
    assert abs(out["global"]["weekly_cost"] - 250.0) < 1e-6

    # calibrateCapacity excludes inherited 400.0 -> 250.0 / 0.50 = 500.0 (not 650 / 0.50 = 1300.0)
    assert abs(out["cal"] - 500.0) < 1e-6


def test_sidecar_tolerates_legacy_db_without_fork_columns(tmp_path: Path) -> None:
    db_file = tmp_path / "legacy_sidecar.db"
    now = datetime.now(timezone.utc)
    now_ms = int(now.timestamp() * 1000)
    t_now = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    reset_iso = (now + timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ")

    conn = sqlite3.connect(db_file)
    conn.executescript(
        f"""
        CREATE TABLE conversations (
            id TEXT PRIMARY KEY, title TEXT, model_name TEXT, created_at TEXT, updated_at TEXT,
            total_steps INTEGER DEFAULT 0, total_tokens INTEGER DEFAULT 0, billed_cost REAL DEFAULT 0.0
        );
        CREATE TABLE steps (
            id INTEGER PRIMARY KEY AUTOINCREMENT, conversation_id TEXT, step_index INTEGER,
            created_at TEXT, step_type TEXT, category TEXT, activity TEXT, tool_or_source TEXT,
            est_tokens INTEGER DEFAULT 0, model_name TEXT, detail TEXT,
            billed_cost REAL DEFAULT 0.0, billed_input_tokens INTEGER DEFAULT 0, billed_output_tokens INTEGER DEFAULT 0
        );
        INSERT INTO conversations VALUES ('c1', 'Legacy', 'Gemini 3.1 Pro', '{t_now}', '{t_now}', 1, 500, 250.0);
        INSERT INTO steps (conversation_id, step_index, created_at, step_type, category, activity, tool_or_source, est_tokens, model_name, detail, billed_cost, billed_input_tokens, billed_output_tokens)
        VALUES ('c1', 1, '{t_now}', 'PLANNER_RESPONSE', 'Assistant', 'Reply', 'assistant', 500, 'Gemini 3.1 Pro', 'd', 250.0, 5000, 500);
        """
    )
    conn.commit()
    conn.close()

    node_code = f"""
    import {{ DatabaseSync }} from 'node:sqlite';
    import {{ getSessionData, getGlobalData, queryVelocityMetrics }} from './sidecars/panel/query.mjs';
    import {{ calibrateCapacity }} from './sidecars/panel/ls_quota.mjs';

    const db = new DatabaseSync({json.dumps(str(db_file))}, {{ readOnly: true }});
    const session = getSessionData(db, 'c1', null, {now_ms});
    const global = getGlobalData(db, {now_ms});
    const velocity = queryVelocityMetrics(db, {{ now: {now_ms} }});
    const cal = calibrateCapacity(db, 'gemini-weekly', 0.50, {json.dumps(reset_iso)}, 400.0, 0, {now_ms});
    console.log(JSON.stringify({{ session, global, velocity, cal }}));
    """
    out = _run_node(node_code)
    assert out["session"]["forked_from_id"] is None
    assert out["session"]["fork_step_index"] is None
    assert out["velocity"]["rolling60mContextTph"] == 500
    assert abs(out["global"]["weekly_cost"] - 250.0) < 1e-6
    assert abs(out["cal"] - 500.0) < 1e-6
