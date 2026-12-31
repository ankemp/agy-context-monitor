#!/usr/bin/env -S uv run --no-project
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""
Antigravity Analytics Database Schema & Connection Helper
---------------------------------------------------------
Manages SQLite connection pooling, table schemas, WAL mode configuration,
and schema migrations for cross-conversation analytics.
"""

import math
import os
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, NamedTuple

from context_monitor.tools import (
    COMMAND_ACTION_TOOLS,
    EDIT_ACTION_TOOLS,
    FILE_VIEW_TOOLS,
    READ_ACTION_TOOLS,
    SAVED_TIME_TOOLS,
)

__all__ = [
    "DEFAULT_DB_PATH",
    "TABLES_SQL",
    "INDEXES_SQL",
    "VALID_QUOTA_RESET_EVENT_TYPES",
    "WORKFLOW_METRICS_UPSERT_SQL",
    "RollupStats",
    "build_workflow_metrics_row",
    "get_db_connection",
    "checkpoint_wal_if_needed",
    "init_db",
    "upsert_quota_state",
    "upsert_workflow_metrics",
    "get_quota_state",
    "insert_quota_reset_events",
    "get_quota_reset_events",
    "get_latest_quota_reset",
    "has_column",
    "has_table",
    "non_inherited_sql",
    "query_saved_action_counts",
    "refresh_conversation_rollups",
    "ensure_rollups_synced",
    "invalidate_rollups_sync_cache",
]

DEFAULT_DB_PATH = Path(os.path.expanduser("~/.gemini/antigravity/analytics.db"))
MAX_ID_FULL_SYNC_THRESHOLD = 5000
VALID_QUOTA_RESET_EVENT_TYPES = ("scheduled", "early_reset", "top_up")

TABLES_SQL = """
CREATE TABLE IF NOT EXISTS conversations (
    id TEXT PRIMARY KEY,
    title TEXT,
    project TEXT,
    model_name TEXT,
    models_used TEXT,
    created_at TEXT,
    updated_at TEXT,
    total_steps INTEGER DEFAULT 0,
    total_characters INTEGER DEFAULT 0,
    total_tokens INTEGER DEFAULT 0,
    duration_seconds REAL DEFAULT 0.0,
    active_agent_seconds REAL DEFAULT 0.0,
    active_pairing_seconds REAL DEFAULT 0.0,
    thinking_tokens INTEGER DEFAULT 0,
    user_prompts INTEGER DEFAULT 0,
    tool_calls_count INTEGER DEFAULT 0,
    redundant_file_reads INTEGER DEFAULT 0,
    lines_written INTEGER DEFAULT 0,
    lines_edited INTEGER DEFAULT 0,
    failed_tool_calls INTEGER DEFAULT 0,
    billed_cost REAL DEFAULT 0.0,
    billed_input_tokens INTEGER DEFAULT 0,
    billed_output_tokens INTEGER DEFAULT 0,
    cache_read_tokens INTEGER DEFAULT 0,
    cache_savings_cost REAL DEFAULT 0.0,
    parent_id TEXT,
    root_id TEXT,
    depth INTEGER DEFAULT 0,
    subagent_role TEXT,
    subagent_type TEXT,
    invoking_step_index INTEGER,
    compaction_count INTEGER DEFAULT 0,
    pruned_tokens INTEGER DEFAULT 0,
    forked_from_id TEXT,
    fork_step_index INTEGER,
    FOREIGN KEY (parent_id) REFERENCES conversations(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS steps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT NOT NULL,
    step_index INTEGER NOT NULL,
    created_at TEXT,
    source TEXT,
    step_type TEXT,
    category TEXT,
    activity TEXT,
    tool_or_source TEXT,
    characters INTEGER DEFAULT 0,
    est_tokens INTEGER DEFAULT 0,
    thinking_tokens INTEGER DEFAULT 0,
    phase TEXT,
    model_name TEXT,
    detail TEXT,
    billed_cost REAL DEFAULT 0.0,
    billed_input_tokens INTEGER DEFAULT 0,
    billed_output_tokens INTEGER DEFAULT 0,
    cache_read_tokens INTEGER DEFAULT 0,
    cache_savings_cost REAL DEFAULT 0.0,
    is_inherited INTEGER DEFAULT 0,
    FOREIGN KEY (conversation_id) REFERENCES conversations(id) ON DELETE CASCADE,
    UNIQUE(conversation_id, step_index)
);

CREATE TABLE IF NOT EXISTS tool_executions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT NOT NULL,
    step_index INTEGER NOT NULL,
    tool_name TEXT NOT NULL,
    mcp_server TEXT,
    mcp_tool TEXT,
    target_path TEXT,
    command_line TEXT,
    exit_code INTEGER,
    is_error INTEGER DEFAULT 0,
    is_inherited INTEGER DEFAULT 0,
    call_id TEXT,
    is_verify_cmd INTEGER DEFAULT 0,
    FOREIGN KEY (conversation_id) REFERENCES conversations(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS workflow_metrics (
    conversation_id TEXT PRIMARY KEY,
    first_repo_edit_step INTEGER,
    pre_edit_pairing_seconds REAL DEFAULT 0.0,
    post_edit_pairing_seconds REAL DEFAULT 0.0,
    pre_edit_agent_seconds REAL DEFAULT 0.0,
    post_edit_agent_seconds REAL DEFAULT 0.0,
    has_plan_artifact INTEGER DEFAULT 0,
    swarm_tool_calls INTEGER DEFAULT 0,
    post_edit_user_turns INTEGER DEFAULT 0,
    post_edit_approvals INTEGER DEFAULT 0,
    post_edit_defects INTEGER DEFAULT 0,
    post_edit_reworks INTEGER DEFAULT 0,
    post_edit_gates INTEGER DEFAULT 0,
    goldfish_verdict TEXT,
    goldfish_blockers INTEGER DEFAULT 0,
    goldfish_majors INTEGER DEFAULT 0,
    goldfish_minors INTEGER DEFAULT 0,
    verify_cmds INTEGER DEFAULT 0,
    verify_passes INTEGER DEFAULT 0,
    verify_fails INTEGER DEFAULT 0,
    first_verify_passed INTEGER,
    FOREIGN KEY (conversation_id) REFERENCES conversations(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS git_session_correlations (
    root_id TEXT PRIMARY KEY,
    project TEXT,
    repo_root TEXT,
    matched_commits INTEGER DEFAULT 0,
    net_lines_added INTEGER DEFAULT 0,
    net_lines_deleted INTEGER DEFAULT 0,
    revert_commits_48h INTEGER DEFAULT 0,
    followup_fix_commits_48h INTEGER DEFAULT 0,
    lines_authored_7d INTEGER DEFAULT 0,
    lines_survived_7d INTEGER DEFAULT 0,
    computed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS transcript_blocks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT NOT NULL,
    step_index INTEGER NOT NULL,
    block_type TEXT NOT NULL,
    content TEXT NOT NULL,
    block_hash TEXT NOT NULL,
    call_id TEXT,
    FOREIGN KEY (conversation_id) REFERENCES conversations(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS quota_state (
    bucket_id TEXT PRIMARY KEY,
    group_name TEXT NOT NULL,
    window TEXT NOT NULL,
    remaining_fraction REAL NOT NULL,
    reset_time TEXT NOT NULL,
    calibrated_capacity REAL NOT NULL,
    fetched_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS quota_reset_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bucket_id TEXT NOT NULL,
    group_name TEXT NOT NULL,
    window TEXT NOT NULL,
    event_type TEXT NOT NULL CHECK(event_type IN ('scheduled', 'early_reset', 'top_up')),
    reset_at TEXT NOT NULL,
    detected_at TEXT NOT NULL,
    old_remaining_fraction REAL NOT NULL,
    new_remaining_fraction REAL NOT NULL,
    delta_fraction REAL NOT NULL,
    old_reset_time TEXT DEFAULT '',
    new_reset_time TEXT DEFAULT '',
    source TEXT NOT NULL DEFAULT 'python'
);

CREATE TABLE IF NOT EXISTS hourly_step_rollups (
    hour_key TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    step_count INTEGER DEFAULT 0,
    est_tokens INTEGER DEFAULT 0,
    billed_tokens INTEGER DEFAULT 0,
    billed_cost REAL DEFAULT 0.0,
    billed_input_tokens INTEGER DEFAULT 0,
    cache_read_tokens INTEGER DEFAULT 0,
    cache_savings_cost REAL DEFAULT 0.0,
    PRIMARY KEY (hour_key, conversation_id)
);

CREATE TABLE IF NOT EXISTS hourly_model_rollups (
    hour_key TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    model_name TEXT NOT NULL,
    step_count INTEGER DEFAULT 0,
    billed_tokens INTEGER DEFAULT 0,
    billed_cost REAL DEFAULT 0.0,
    PRIMARY KEY (hour_key, conversation_id, model_name)
);
"""

INDEXES_SQL = """
CREATE INDEX IF NOT EXISTS idx_conversations_created ON conversations(created_at);
CREATE INDEX IF NOT EXISTS idx_conversations_project ON conversations(project);
CREATE INDEX IF NOT EXISTS idx_conversations_models_used ON conversations(models_used);
CREATE INDEX IF NOT EXISTS idx_conversations_parent ON conversations(parent_id);
CREATE INDEX IF NOT EXISTS idx_conversations_root ON conversations(root_id);
CREATE INDEX IF NOT EXISTS idx_conversations_depth ON conversations(depth);
CREATE INDEX IF NOT EXISTS idx_conversations_forked_from_id ON conversations(forked_from_id);
CREATE INDEX IF NOT EXISTS idx_steps_created ON steps(created_at);
CREATE INDEX IF NOT EXISTS idx_steps_conv_step ON steps(conversation_id, step_index);
CREATE INDEX IF NOT EXISTS idx_steps_category ON steps(category);
CREATE INDEX IF NOT EXISTS idx_steps_activity ON steps(activity);
CREATE INDEX IF NOT EXISTS idx_steps_phase ON steps(phase);
CREATE INDEX IF NOT EXISTS idx_steps_model ON steps(model_name);
CREATE INDEX IF NOT EXISTS idx_steps_cat_tokens ON steps(category, est_tokens, is_inherited);
CREATE INDEX IF NOT EXISTS idx_steps_model_tokens ON steps(model_name, est_tokens);
CREATE INDEX IF NOT EXISTS idx_steps_phase_tokens ON steps(phase, est_tokens, is_inherited);
CREATE INDEX IF NOT EXISTS idx_steps_est_tokens ON steps(est_tokens DESC, is_inherited);
CREATE INDEX IF NOT EXISTS idx_steps_model_billed ON steps(model_name, billed_input_tokens, billed_output_tokens, est_tokens, cache_read_tokens, is_inherited);
CREATE INDEX IF NOT EXISTS idx_steps_created_cost ON steps(created_at, model_name, billed_cost, is_inherited);
CREATE INDEX IF NOT EXISTS idx_tool_exec_conv ON tool_executions(conversation_id);
CREATE INDEX IF NOT EXISTS idx_tool_exec_name ON tool_executions(tool_name);
CREATE INDEX IF NOT EXISTS idx_tool_exec_server ON tool_executions(mcp_server);
CREATE INDEX IF NOT EXISTS idx_tool_exec_mcp_tool ON tool_executions(mcp_tool);
CREATE INDEX IF NOT EXISTS idx_tool_exec_path ON tool_executions(target_path);
CREATE INDEX IF NOT EXISTS idx_tool_exec_name_cov ON tool_executions(tool_name, conversation_id, mcp_server, is_inherited);
CREATE INDEX IF NOT EXISTS idx_tool_exec_path_cov ON tool_executions(target_path, conversation_id, tool_name, is_inherited) WHERE target_path IS NOT NULL AND target_path != '';
CREATE INDEX IF NOT EXISTS idx_tool_exec_mcp_cov ON tool_executions(mcp_server, mcp_tool, conversation_id, is_error, is_inherited) WHERE mcp_server IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_tool_exec_conv_call ON tool_executions(conversation_id, call_id) WHERE call_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_tool_exec_verify_cov ON tool_executions(is_verify_cmd, exit_code, is_error, is_inherited, conversation_id);
CREATE INDEX IF NOT EXISTS idx_workflow_metrics_verdict ON workflow_metrics(goldfish_verdict) WHERE goldfish_verdict IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_git_corr_project ON git_session_correlations(project);
CREATE INDEX IF NOT EXISTS idx_blocks_conv_hash ON transcript_blocks(conversation_id, block_hash);
CREATE INDEX IF NOT EXISTS idx_blocks_conv_step ON transcript_blocks(conversation_id, step_index);
CREATE INDEX IF NOT EXISTS idx_blocks_tools ON transcript_blocks(block_type) WHERE block_type = 'tools';
CREATE INDEX IF NOT EXISTS idx_rollups_conv ON hourly_step_rollups(conversation_id);
CREATE INDEX IF NOT EXISTS idx_model_rollups_conv ON hourly_model_rollups(conversation_id);
CREATE INDEX IF NOT EXISTS idx_quota_resets_reset_at ON quota_reset_events(reset_at);
CREATE INDEX IF NOT EXISTS idx_quota_resets_bucket_time ON quota_reset_events(bucket_id, reset_at DESC);
"""


def get_db_connection(
    db_path: Path | str | None = None, timeout: float = 30.0
) -> sqlite3.Connection:
    """Returns an initialized SQLite connection configured for concurrent WAL-mode access."""
    resolved = DEFAULT_DB_PATH if db_path is None else db_path
    path = Path(resolved) if isinstance(resolved, str) else resolved
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=timeout)
    conn.row_factory = sqlite3.Row

    # Configure WAL mode & concurrency safeguards
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute(f"PRAGMA busy_timeout = {int(timeout * 1000)};")
    conn.execute("PRAGMA synchronous = NORMAL;")
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA cache_size = -64000;")
    conn.execute("PRAGMA mmap_size = 268435456;")
    conn.execute("PRAGMA temp_store = MEMORY;")
    conn.execute("PRAGMA journal_size_limit = 67108864;")

    # Automatically checkpoint and truncate bloated WAL file on open if needed
    checkpoint_wal_if_needed(conn, path)

    return conn


def checkpoint_wal_if_needed(
    conn: sqlite3.Connection,
    db_path: Path | str | None = None,
    max_wal_bytes: int = 67108864,
) -> bool:
    """Runs PRAGMA wal_checkpoint(TRUNCATE) if WAL file size meets or exceeds max_wal_bytes.

    Returns True if a checkpoint was performed and truncated, False otherwise (including when
    active readers block the checkpoint).
    """
    if db_path is None:
        extracted = _extract_db_path(conn)
        if not extracted:
            return False
        target_path = Path(extracted)
    else:
        target_path = Path(db_path)

    wal_path = Path(f"{target_path}-wal")
    try:
        if wal_path.exists() and wal_path.stat().st_size >= max_wal_bytes:
            row = conn.execute("PRAGMA wal_checkpoint(TRUNCATE);").fetchone()
            if row is not None and row[0] == 0:
                return True
    except Exception:
        pass
    return False


def init_db(db_or_conn: Path | str | sqlite3.Connection | None = None):
    """Initializes the database schema and performs automatic column migrations if needed.

    Accepts either a database file path (Path or str) or an existing sqlite3.Connection.
    """
    if db_or_conn is None:
        db_or_conn = DEFAULT_DB_PATH
    if isinstance(db_or_conn, sqlite3.Connection) or (
        hasattr(db_or_conn, "cursor") and not isinstance(db_or_conn, (str, Path))
    ):
        _init_db_conn(db_or_conn)
    else:
        path = Path(db_or_conn) if isinstance(db_or_conn, str) else db_or_conn
        with get_db_connection(path) as conn:
            _init_db_conn(conn)


_INSPECTABLE_TABLES = frozenset(
    {
        "conversations",
        "steps",
        "tool_executions",
        "workflow_metrics",
        "git_session_correlations",
    }
)
_VALID_SQL_ALIASES = frozenset({"", "s", "t", "te", "steps", "tool_executions"})


def has_table(conn_or_cur: sqlite3.Connection | sqlite3.Cursor, table: str) -> bool:
    """Returns True if the given whitelisted table exists in sqlite_master; False otherwise."""
    if table not in _INSPECTABLE_TABLES:
        raise ValueError(f"Unsupported table for existence inspection: {table!r}")
    try:
        row = conn_or_cur.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone()
    except sqlite3.OperationalError:
        return False
    return row is not None


def has_column(
    conn_or_cur: sqlite3.Connection | sqlite3.Cursor, table: str, column: str
) -> bool:
    """Returns True if the given whitelisted table contains column; False on missing column or error."""
    if table not in _INSPECTABLE_TABLES:
        raise ValueError(f"Unsupported table for column inspection: {table!r}")
    try:
        rows = conn_or_cur.execute(f"PRAGMA table_info({table})").fetchall()
    except sqlite3.OperationalError:
        return False
    return any(row[1] == column for row in rows)


def non_inherited_sql(
    conn_or_cur: sqlite3.Connection | sqlite3.Cursor,
    table: str = "steps",
    alias: str = "",
) -> str:
    """Returns an AND filter excluding inherited fork rows when the schema supports is_inherited."""
    if alias not in _VALID_SQL_ALIASES:
        raise ValueError(f"Unsupported SQL table alias: {alias!r}")
    if not has_column(conn_or_cur, table, "is_inherited"):
        return ""
    col = f"{alias}.is_inherited" if alias else "is_inherited"
    return f" AND COALESCE({col}, 0) = 0"


WORKFLOW_METRICS_UPSERT_SQL = """
INSERT OR REPLACE INTO workflow_metrics (
    conversation_id, first_repo_edit_step,
    pre_edit_pairing_seconds, post_edit_pairing_seconds,
    pre_edit_agent_seconds, post_edit_agent_seconds,
    has_plan_artifact, swarm_tool_calls,
    post_edit_user_turns, post_edit_approvals,
    post_edit_defects, post_edit_reworks, post_edit_gates,
    goldfish_verdict, goldfish_blockers, goldfish_majors, goldfish_minors,
    verify_cmds, verify_passes, verify_fails, first_verify_passed
)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""


def build_workflow_metrics_row(
    cid: str, wm_row: Mapping[str, Any]
) -> tuple[Any, ...]:
    """Build the exact 21-column parameter tuple for WORKFLOW_METRICS_UPSERT_SQL."""
    return (
        cid,
        wm_row.get("first_repo_edit_step"),
        float(wm_row.get("pre_edit_pairing_seconds", 0.0) or 0.0),
        float(wm_row.get("post_edit_pairing_seconds", 0.0) or 0.0),
        float(wm_row.get("pre_edit_agent_seconds", 0.0) or 0.0),
        float(wm_row.get("post_edit_agent_seconds", 0.0) or 0.0),
        int(wm_row.get("has_plan_artifact", 0) or 0),
        int(wm_row.get("swarm_tool_calls", 0) or 0),
        int(wm_row.get("post_edit_user_turns", 0) or 0),
        int(wm_row.get("post_edit_approvals", 0) or 0),
        int(wm_row.get("post_edit_defects", 0) or 0),
        int(wm_row.get("post_edit_reworks", 0) or 0),
        int(wm_row.get("post_edit_gates", 0) or 0),
        wm_row.get("goldfish_verdict"),
        int(wm_row.get("goldfish_blockers", 0) or 0),
        int(wm_row.get("goldfish_majors", 0) or 0),
        int(wm_row.get("goldfish_minors", 0) or 0),
        int(wm_row.get("verify_cmds", 0) or 0),
        int(wm_row.get("verify_passes", 0) or 0),
        int(wm_row.get("verify_fails", 0) or 0),
        wm_row.get("first_verify_passed"),
    )


def upsert_workflow_metrics(
    conn: sqlite3.Connection, cid: str, wm_row: Mapping[str, Any]
) -> None:
    """Upsert a single conversation's workflow_metrics row."""
    conn.execute(WORKFLOW_METRICS_UPSERT_SQL, build_workflow_metrics_row(cid, wm_row))


def query_saved_action_counts(
    cur: sqlite3.Cursor,
    project: str | None = None,
    since_iso: str | None = None,
) -> tuple[int, int, int, int]:
    """Return (total_views, reads_cnt, cmds_cnt, edits_cnt) excluding inherited rows."""
    if project == "all":
        project = None
    te_non_inh = non_inherited_sql(cur, "tool_executions")
    placeholders = ",".join("?" for _ in SAVED_TIME_TOOLS)
    sub_clauses: list[str] = []
    params_list: list[str] = []

    if project == "(unassigned)":
        sub_clauses.append("(project IS NULL OR project = '')")
    elif project:
        sub_clauses.append("project = ?")
        params_list.append(project)

    if since_iso:
        sub_clauses.append("COALESCE(NULLIF(created_at, ''), updated_at) >= ?")
        params_list.append(since_iso)

    if sub_clauses:
        where_tool = (
            " AND conversation_id IN "
            f"(SELECT id FROM conversations WHERE {' AND '.join(sub_clauses)})"
            f"{te_non_inh}"
        )
    else:
        where_tool = te_non_inh

    rows = cur.execute(
        f"SELECT tool_name, COUNT(*) FROM tool_executions "
        f"WHERE tool_name IN ({placeholders}){where_tool} "
        f"GROUP BY tool_name",
        SAVED_TIME_TOOLS + tuple(params_list),
    ).fetchall()
    counts = {row[0]: int(row[1]) for row in rows}
    total_views = sum(counts.get(t, 0) for t in FILE_VIEW_TOOLS)
    reads_cnt = sum(counts.get(t, 0) for t in READ_ACTION_TOOLS)
    cmds_cnt = sum(counts.get(t, 0) for t in COMMAND_ACTION_TOOLS)
    edits_cnt = sum(counts.get(t, 0) for t in EDIT_ACTION_TOOLS)
    return (total_views, reads_cnt, cmds_cnt, edits_cnt)


def _add_missing_columns(
    conn: sqlite3.Connection,
    cur: sqlite3.Cursor,
    table: str,
    columns: list[tuple[str, str]],
) -> bool:
    """Adds missing columns to an existing table; returns True if any column was added."""
    existing = {c[1] for c in cur.execute(f"PRAGMA table_info({table})").fetchall()}
    migrated = False
    for col, ctype in columns:
        if col not in existing:
            try:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ctype};")
                migrated = True
            except Exception:
                pass
    return migrated


def _init_db_conn(conn: sqlite3.Connection) -> None:
    """Executes schema initialization and migrations on the provided connection."""
    conn.executescript(TABLES_SQL)
    cur = conn.cursor()

    # Conversations column migrations
    conv_new_cols = [
        ("project", "TEXT"),
        ("created_at", "TEXT"),
        ("updated_at", "TEXT"),
        ("total_steps", "INTEGER DEFAULT 0"),
        ("total_characters", "INTEGER DEFAULT 0"),
        ("total_tokens", "INTEGER DEFAULT 0"),
        ("duration_seconds", "REAL DEFAULT 0.0"),
        ("active_agent_seconds", "REAL DEFAULT 0.0"),
        ("active_pairing_seconds", "REAL DEFAULT 0.0"),
        ("thinking_tokens", "INTEGER DEFAULT 0"),
        ("user_prompts", "INTEGER DEFAULT 0"),
        ("tool_calls_count", "INTEGER DEFAULT 0"),
        ("redundant_file_reads", "INTEGER DEFAULT 0"),
        ("lines_written", "INTEGER DEFAULT 0"),
        ("lines_edited", "INTEGER DEFAULT 0"),
        ("failed_tool_calls", "INTEGER DEFAULT 0"),
        ("billed_cost", "REAL DEFAULT 0.0"),
        ("billed_input_tokens", "INTEGER DEFAULT 0"),
        ("billed_output_tokens", "INTEGER DEFAULT 0"),
        ("cache_read_tokens", "INTEGER DEFAULT 0"),
        ("cache_savings_cost", "REAL DEFAULT 0.0"),
        ("parent_id", "TEXT"),
        ("root_id", "TEXT"),
        ("depth", "INTEGER DEFAULT 0"),
        ("subagent_role", "TEXT"),
        ("subagent_type", "TEXT"),
        ("invoking_step_index", "INTEGER"),
        ("compaction_count", "INTEGER DEFAULT 0"),
        ("pruned_tokens", "INTEGER DEFAULT 0"),
        ("models_used", "TEXT"),
        ("forked_from_id", "TEXT"),
        ("fork_step_index", "INTEGER"),
    ]
    _add_missing_columns(conn, cur, "conversations", conv_new_cols)

    # Steps column migrations
    step_new_cols = [
        ("thinking_tokens", "INTEGER DEFAULT 0"),
        ("phase", "TEXT"),
        ("model_name", "TEXT"),
        ("billed_cost", "REAL DEFAULT 0.0"),
        ("billed_input_tokens", "INTEGER DEFAULT 0"),
        ("billed_output_tokens", "INTEGER DEFAULT 0"),
        ("cache_read_tokens", "INTEGER DEFAULT 0"),
        ("cache_savings_cost", "REAL DEFAULT 0.0"),
        ("is_inherited", "INTEGER DEFAULT 0"),
    ]
    _add_missing_columns(conn, cur, "steps", step_new_cols)

    # Tool executions column migrations
    tool_new_cols = [
        ("mcp_server", "TEXT"),
        ("mcp_tool", "TEXT"),
        ("is_inherited", "INTEGER DEFAULT 0"),
        ("call_id", "TEXT"),
        ("is_verify_cmd", "INTEGER DEFAULT 0"),
    ]
    _add_missing_columns(conn, cur, "tool_executions", tool_new_cols)

    # Quota state column migrations
    quota_new_cols = [
        ("group_name", "TEXT NOT NULL DEFAULT ''"),
        ("window", "TEXT NOT NULL DEFAULT ''"),
        ("remaining_fraction", "REAL NOT NULL DEFAULT 1.0"),
        ("reset_time", "TEXT NOT NULL DEFAULT ''"),
        ("calibrated_capacity", "REAL NOT NULL DEFAULT 0.0"),
        ("fetched_at", "TEXT NOT NULL DEFAULT ''"),
    ]
    _add_missing_columns(conn, cur, "quota_state", quota_new_cols)

    # Hourly step rollups column migrations
    rollup_new_cols = [
        ("billed_input_tokens", "INTEGER DEFAULT 0"),
        ("cache_read_tokens", "INTEGER DEFAULT 0"),
        ("cache_savings_cost", "REAL DEFAULT 0.0"),
    ]
    rollup_migrated = _add_missing_columns(
        conn, cur, "hourly_step_rollups", rollup_new_cols
    )

    # Backfill any steps with NULL model_name from parent conversation
    try:
        conn.execute("""
            UPDATE steps SET model_name = (
                SELECT COALESCE(conversations.model_name, 'Gemini Flash')
                FROM conversations WHERE conversations.id = steps.conversation_id
            ) WHERE model_name IS NULL;
        """)
    except Exception:
        pass

    # Backfill models_used for existing conversations if NULL
    try:
        conn.execute("""
            UPDATE conversations
            SET models_used = COALESCE(
                (SELECT group_concat(m, ', ') FROM (SELECT DISTINCT model_name AS m FROM steps WHERE conversation_id = conversations.id AND model_name IS NOT NULL ORDER BY step_index ASC)),
                model_name,
                'Gemini Flash'
            )
            WHERE models_used IS NULL;
        """)
    except Exception:
        pass

    # Self-heal covering indexes on upgraded DBs missing newer trailing columns
    _COVERING_INDEX_REQUIRED_COLS = {
        "idx_steps_cat_tokens": {"is_inherited"},
        "idx_steps_phase_tokens": {"is_inherited"},
        "idx_steps_est_tokens": {"is_inherited"},
        "idx_steps_created_cost": {"is_inherited"},
        "idx_steps_model_billed": {"cache_read_tokens", "is_inherited"},
        "idx_tool_exec_name_cov": {"is_inherited"},
        "idx_tool_exec_path_cov": {"is_inherited"},
        "idx_tool_exec_mcp_cov": {"is_inherited"},
    }
    for idx_name, required_cols in _COVERING_INDEX_REQUIRED_COLS.items():
        try:
            idx_rows = cur.execute(f"PRAGMA index_info({idx_name})").fetchall()
            if idx_rows and not required_cols.issubset({r[2] for r in idx_rows}):
                conn.execute(f"DROP INDEX IF EXISTS {idx_name}")
        except Exception:
            pass

    # Now create indexes after migrations ensure columns exist
    try:
        conn.executescript(INDEXES_SQL)
    except Exception:
        for stmt in INDEXES_SQL.strip().split(";"):
            if stmt.strip():
                try:
                    conn.execute(stmt)
                except Exception:
                    pass
    conn.commit()

    # Clean up legacy block_type = 'tools' rows in transcript_blocks if present
    try:
        user_ver = cur.execute("PRAGMA user_version;").fetchone()[0]
        if user_ver < 2:
            has_blocks = (
                cur.execute("SELECT 1 FROM transcript_blocks LIMIT 1").fetchone()
                is not None
            )
            if has_blocks:
                cur.execute(
                    "SELECT 1 FROM transcript_blocks WHERE block_type = 'tools' LIMIT 1"
                )
                if cur.fetchone() is not None:
                    conn.execute("DELETE FROM transcript_blocks WHERE block_type = 'tools'")
                    conn.commit()
                    try:
                        conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
                    except Exception:
                        pass
                conn.execute("PRAGMA user_version = 2;")
                conn.commit()
        if user_ver < 4:
            has_convs = (
                cur.execute("SELECT 1 FROM conversations LIMIT 1").fetchone()
                is not None
            )
            if has_convs:
                from context_monitor.project import backfill_db_projects

                try:
                    backfill_db_projects(conn, commit=False)
                    conn.execute("PRAGMA user_version = 4;")
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise
    except Exception:
        pass

    # Ensure hourly_step_rollups is in sync with steps
    try:
        ensure_rollups_synced(conn, force=rollup_migrated)
    except Exception:
        pass


def upsert_quota_state(conn: sqlite3.Connection, quota_rows: list[dict] | dict) -> None:
    """Upserts quota state records into the quota_state table.

    Supports both snake_case and Language Server ConnectRPC camelCase keys.
    Gracefully handles None, omitted fields, and type conversions.

    Args:
        conn: An open SQLite connection.
        quota_rows: A list of dicts (or a single dict) containing quota state fields:
            bucket_id, group_name, window, remaining_fraction, reset_time,
            calibrated_capacity, fetched_at.
    """
    if not quota_rows:
        return

    if isinstance(quota_rows, dict):
        quota_rows = [quota_rows]

    sql = """
    INSERT INTO quota_state (
        bucket_id,
        group_name,
        window,
        remaining_fraction,
        reset_time,
        calibrated_capacity,
        fetched_at
    ) VALUES (
        :bucket_id,
        :group_name,
        :window,
        :remaining_fraction,
        :reset_time,
        :calibrated_capacity,
        :fetched_at
    )
    ON CONFLICT(bucket_id) DO UPDATE SET
        group_name = excluded.group_name,
        window = excluded.window,
        remaining_fraction = excluded.remaining_fraction,
        reset_time = excluded.reset_time,
        calibrated_capacity = excluded.calibrated_capacity,
        fetched_at = excluded.fetched_at;
    """
    now_iso = datetime.now(timezone.utc).isoformat()
    with conn:
        for row in quota_rows:
            raw_bid = row.get("bucket_id")
            if raw_bid is None:
                raw_bid = row.get("bucketId")
            if not raw_bid or not str(raw_bid).strip():
                raise ValueError(
                    "bucket_id is required and cannot be empty for quota_state upsert"
                )
            bucket_id = str(raw_bid).strip()

            raw_grp = row.get("group_name")
            if raw_grp is None:
                raw_grp = row.get("groupName") or row.get("displayName")
            group_name = str(raw_grp) if raw_grp is not None else ""

            raw_win = row.get("window")
            window = str(raw_win) if raw_win is not None else ""

            raw_rem = row.get("remaining_fraction")
            if raw_rem is None:
                raw_rem = row.get("remainingFraction")
            try:
                remaining_fraction = float(raw_rem) if raw_rem is not None else 1.0
                if math.isnan(remaining_fraction) or math.isinf(remaining_fraction):
                    remaining_fraction = 1.0
            except (ValueError, TypeError):
                remaining_fraction = 1.0

            raw_reset = row.get("reset_time")
            if raw_reset is None:
                raw_reset = row.get("resetTime")
            reset_time = str(raw_reset) if raw_reset is not None else ""

            raw_cap = row.get("calibrated_capacity")
            if raw_cap is None:
                raw_cap = row.get("calibratedCapacity")
            try:
                calibrated_capacity = float(raw_cap) if raw_cap is not None else 0.0
                if math.isnan(calibrated_capacity) or math.isinf(calibrated_capacity):
                    calibrated_capacity = 0.0
            except (ValueError, TypeError):
                calibrated_capacity = 0.0

            raw_fetched = row.get("fetched_at")
            if raw_fetched is None:
                raw_fetched = (
                    row.get("fetchedAt")
                    or row.get("updated_at")
                    or row.get("updatedAt")
                )
            fetched_at = str(raw_fetched) if raw_fetched else now_iso

            conn.execute(
                sql,
                {
                    "bucket_id": bucket_id,
                    "group_name": group_name,
                    "window": window,
                    "remaining_fraction": remaining_fraction,
                    "reset_time": reset_time,
                    "calibrated_capacity": calibrated_capacity,
                    "fetched_at": fetched_at,
                },
            )


def get_quota_state(
    conn: sqlite3.Connection, bucket_id: str | None = None
) -> list[dict]:
    """Retrieves cached quota state records as a list of dictionaries.

    Args:
        conn: An open SQLite connection.
        bucket_id: Optional bucket_id to filter by.

    Returns:
        List of dictionaries with keys:
        bucket_id, group_name, window, remaining_fraction, reset_time,
        calibrated_capacity, fetched_at, updated_at.
    """
    if bucket_id:
        cursor = conn.execute(
            "SELECT bucket_id, group_name, window, remaining_fraction, reset_time, calibrated_capacity, fetched_at "
            "FROM quota_state WHERE bucket_id = ? ORDER BY bucket_id ASC",
            (bucket_id,),
        )
    else:
        cursor = conn.execute(
            "SELECT bucket_id, group_name, window, remaining_fraction, reset_time, calibrated_capacity, fetched_at "
            "FROM quota_state ORDER BY bucket_id ASC"
        )
    rows = cursor.fetchall()
    result = []
    for r in rows:
        row_dict = (
            dict(r)
            if isinstance(r, sqlite3.Row)
            else {
                "bucket_id": r[0],
                "group_name": r[1],
                "window": r[2],
                "remaining_fraction": float(r[3]),
                "reset_time": r[4],
                "calibrated_capacity": float(r[5]),
                "fetched_at": r[6],
            }
        )
        # Provide updated_at alias for bidirectional compatibility
        if "updated_at" not in row_dict:
            row_dict["updated_at"] = row_dict.get("fetched_at", "")
        result.append(row_dict)
    return result


_QUOTA_RESET_SELECT_COLS = """
    id,
    bucket_id,
    group_name,
    window,
    event_type,
    reset_at,
    detected_at,
    old_remaining_fraction,
    new_remaining_fraction,
    delta_fraction,
    old_reset_time,
    new_reset_time,
    source
"""


def _coerce_iso_str(value: Any, default: str = "") -> str:
    if value is None:
        return default
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _coerce_finite_float(value: Any, field_name: str) -> float:
    if value is None:
        raise ValueError(f"{field_name} is required for quota_reset_events insert")
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} must be a finite number, got {value!r}") from exc
    if not math.isfinite(parsed):
        raise ValueError(f"{field_name} must be finite, got {value!r}")
    return parsed


def _normalize_quota_reset_event(row: dict[str, Any], default_detected_at: str) -> dict[str, Any]:
    if not isinstance(row, dict):
        raise ValueError("Each quota reset event must be a dictionary")

    raw_bid = row.get("bucket_id")
    if raw_bid is None:
        raw_bid = row.get("bucketId")
    if not raw_bid or not str(raw_bid).strip():
        raise ValueError(
            "bucket_id is required and cannot be empty for quota_reset_events insert"
        )
    bucket_id = str(raw_bid).strip()

    raw_type = row.get("event_type")
    if raw_type is None:
        raw_type = row.get("eventType")
    event_type = str(raw_type).strip() if raw_type is not None else ""
    if event_type not in VALID_QUOTA_RESET_EVENT_TYPES:
        raise ValueError(
            f"Invalid event_type {raw_type!r}; must be one of {VALID_QUOTA_RESET_EVENT_TYPES}"
        )

    raw_grp = row.get("group_name")
    if raw_grp is None:
        raw_grp = row.get("groupName") or row.get("displayName")
    group_name = str(raw_grp) if raw_grp is not None else ""

    raw_win = row.get("window")
    window = str(raw_win) if raw_win is not None else ""

    raw_detected = row.get("detected_at")
    if raw_detected is None:
        raw_detected = row.get("detectedAt")
    detected_str = _coerce_iso_str(raw_detected).strip()
    detected_at = detected_str or default_detected_at

    raw_reset_at = row.get("reset_at")
    if raw_reset_at is None:
        raw_reset_at = row.get("resetAt")
    reset_at = _coerce_iso_str(raw_reset_at).strip()
    if not reset_at:
        raise ValueError(
            "reset_at is required and cannot be empty for quota_reset_events insert"
        )

    raw_old_rem = row.get("old_remaining_fraction")
    if raw_old_rem is None:
        raw_old_rem = row.get("oldRemainingFraction")
    old_remaining_fraction = _coerce_finite_float(raw_old_rem, "old_remaining_fraction")

    raw_new_rem = row.get("new_remaining_fraction")
    if raw_new_rem is None:
        raw_new_rem = row.get("newRemainingFraction")
    new_remaining_fraction = _coerce_finite_float(raw_new_rem, "new_remaining_fraction")

    raw_delta = row.get("delta_fraction")
    if raw_delta is None:
        raw_delta = row.get("deltaFraction")
    if raw_delta is None:
        delta_fraction = new_remaining_fraction - old_remaining_fraction
    else:
        delta_fraction = _coerce_finite_float(raw_delta, "delta_fraction")

    raw_old_reset = row.get("old_reset_time")
    if raw_old_reset is None:
        raw_old_reset = row.get("oldResetTime")
    old_reset_time = _coerce_iso_str(raw_old_reset, default="")

    raw_new_reset = row.get("new_reset_time")
    if raw_new_reset is None:
        raw_new_reset = row.get("newResetTime")
    new_reset_time = _coerce_iso_str(raw_new_reset, default="")

    raw_source = row.get("source")
    source_str = str(raw_source).strip() if raw_source is not None else ""
    source = source_str or "python"

    return {
        "bucket_id": bucket_id,
        "group_name": group_name,
        "window": window,
        "event_type": event_type,
        "reset_at": reset_at,
        "detected_at": detected_at,
        "old_remaining_fraction": old_remaining_fraction,
        "new_remaining_fraction": new_remaining_fraction,
        "delta_fraction": delta_fraction,
        "old_reset_time": old_reset_time,
        "new_reset_time": new_reset_time,
        "source": source,
    }


def _row_to_quota_reset_dict(row: Any) -> dict[str, Any]:
    if isinstance(row, sqlite3.Row):
        data = dict(row)
        data["old_reset_time"] = data.get("old_reset_time") or ""
        data["new_reset_time"] = data.get("new_reset_time") or ""
        data["source"] = data.get("source") or "python"
        return data
    return {
        "id": int(row[0]),
        "bucket_id": row[1],
        "group_name": row[2],
        "window": row[3],
        "event_type": row[4],
        "reset_at": row[5],
        "detected_at": row[6],
        "old_remaining_fraction": float(row[7]),
        "new_remaining_fraction": float(row[8]),
        "delta_fraction": float(row[9]),
        "old_reset_time": row[10] or "",
        "new_reset_time": row[11] or "",
        "source": row[12] or "python",
    }


def _build_iso_bound_clause(op: str, param_name: str) -> str:
    # Compare parsed UTC julian timestamps when valid so mixed 'Z' / '+00:00' formats match accurately.
    return (
        f"((julianday(reset_at) IS NOT NULL AND julianday(:{param_name}) IS NOT NULL "
        f"AND julianday(reset_at) {op} julianday(:{param_name})) "
        f"OR ((julianday(reset_at) IS NULL OR julianday(:{param_name}) IS NULL) "
        f"AND reset_at {op} :{param_name}))"
    )


def insert_quota_reset_events(
    conn: sqlite3.Connection, events: list[dict] | dict | None
) -> int:
    """Inserts quota reset events with a 5-minute deduplication guard.

    Validates all records before touching the database, skips events matching an
    existing `(bucket_id, event_type, new_reset_time)` within 300 seconds of
    `detected_at`, and respects an active outer transaction (`conn.in_transaction`).

    Args:
        conn: An open SQLite connection.
        events: A single event dict, a list of event dicts, or empty/None.

    Returns:
        The number of rows inserted.
    """
    if not events:
        return 0

    event_list = [events] if isinstance(events, dict) else list(events)
    if not event_list:
        return 0

    now_iso = datetime.now(timezone.utc).isoformat()
    normalized = [_normalize_quota_reset_event(item, now_iso) for item in event_list]

    dedup_sql = """
        SELECT 1 FROM quota_reset_events
        WHERE bucket_id = ?
          AND event_type = ?
          AND new_reset_time = ?
          AND ABS(strftime('%s', detected_at) - strftime('%s', ?)) <= 300
        LIMIT 1
    """
    insert_sql = """
        INSERT INTO quota_reset_events (
            bucket_id,
            group_name,
            window,
            event_type,
            reset_at,
            detected_at,
            old_remaining_fraction,
            new_remaining_fraction,
            delta_fraction,
            old_reset_time,
            new_reset_time,
            source
        ) VALUES (
            :bucket_id,
            :group_name,
            :window,
            :event_type,
            :reset_at,
            :detected_at,
            :old_remaining_fraction,
            :new_remaining_fraction,
            :delta_fraction,
            :old_reset_time,
            :new_reset_time,
            :source
        )
    """

    def _execute_inserts() -> int:
        inserted = 0
        for item in normalized:
            dup = conn.execute(
                dedup_sql,
                (
                    item["bucket_id"],
                    item["event_type"],
                    item["new_reset_time"],
                    item["detected_at"],
                ),
            ).fetchone()
            if dup is not None:
                continue
            conn.execute(insert_sql, item)
            inserted += 1
        return inserted

    if getattr(conn, "in_transaction", False):
        return _execute_inserts()
    with conn:
        return _execute_inserts()


def get_quota_reset_events(
    conn: sqlite3.Connection,
    *,
    bucket_id: str | None = None,
    window: str | None = None,
    since: str | None = None,
    until: str | None = None,
    limit: int = 500,
) -> list[dict]:
    """Retrieves recorded quota reset events ordered chronologically by reset_at ASC, id ASC.

    Args:
        conn: An open SQLite connection.
        bucket_id: Optional bucket_id filter.
        window: Optional quota window filter ('weekly' or '5h').
        since: Optional inclusive lower bound on reset_at (ISO timestamp).
        until: Optional inclusive upper bound on reset_at (ISO timestamp).
        limit: Maximum number of rows to return (non-negative, default 500).

    Returns:
        List of quota reset event dicts.
    """
    if limit < 0:
        raise ValueError("limit must be non-negative")
    if limit == 0:
        return []

    conditions: list[str] = []
    params: dict[str, Any] = {"limit": int(limit)}

    if bucket_id:
        conditions.append("bucket_id = :bucket_id")
        params["bucket_id"] = str(bucket_id).strip()
    if window:
        conditions.append("window = :window")
        params["window"] = str(window).strip()
    if since:
        conditions.append(_build_iso_bound_clause(">=", "since"))
        params["since"] = _coerce_iso_str(since).strip()
    if until:
        conditions.append(_build_iso_bound_clause("<=", "until"))
        params["until"] = _coerce_iso_str(until).strip()

    where_sql = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    sql = (
        f"SELECT {_QUOTA_RESET_SELECT_COLS} "
        f"FROM quota_reset_events {where_sql} "
        "ORDER BY COALESCE(julianday(reset_at), 0.0) ASC, id ASC "
        "LIMIT :limit"
    )
    rows = conn.execute(sql, params).fetchall()
    return [_row_to_quota_reset_dict(r) for r in rows]


def get_latest_quota_reset(
    conn: sqlite3.Connection,
    bucket_id: str,
    *,
    since: str | None = None,
) -> dict | None:
    """Retrieves the most recent quota reset event for a bucket, optionally bounded by since.

    Args:
        conn: An open SQLite connection.
        bucket_id: Target quota bucket identifier.
        since: Optional inclusive lower bound on reset_at (ISO timestamp).

    Returns:
        Most recent event dict ordered by reset_at DESC, id DESC, or None.
    """
    if not bucket_id or not str(bucket_id).strip():
        return None

    conditions = ["bucket_id = :bucket_id"]
    params: dict[str, Any] = {"bucket_id": str(bucket_id).strip()}

    if since:
        conditions.append(_build_iso_bound_clause(">=", "since"))
        params["since"] = _coerce_iso_str(since).strip()

    sql = (
        f"SELECT {_QUOTA_RESET_SELECT_COLS} "
        f"FROM quota_reset_events WHERE {' AND '.join(conditions)} "
        "ORDER BY COALESCE(julianday(reset_at), 0.0) DESC, id DESC "
        "LIMIT 1"
    )
    row = conn.execute(sql, params).fetchone()
    return _row_to_quota_reset_dict(row) if row is not None else None


def _populate_hourly_model_rollups(
    conn: sqlite3.Connection, conversation_id: str | None = None
) -> None:
    """Deletes and recomputes hourly_model_rollups for all rows or one conversation."""
    where_filter = (
        "s.created_at IS NOT NULL AND s.created_at != ''"
        + non_inherited_sql(conn, "steps", "s")
    )
    params: tuple[Any, ...] = ()
    try:
        if conversation_id is not None:
            conn.execute(
                "DELETE FROM hourly_model_rollups WHERE conversation_id = ?",
                (conversation_id,),
            )
            where_filter = f"s.conversation_id = ? AND {where_filter}"
            params = (conversation_id,)
        else:
            conn.execute("DELETE FROM hourly_model_rollups")

        conn.execute(
            f"""
            INSERT INTO hourly_model_rollups (
                hour_key, conversation_id, model_name, step_count, billed_tokens, billed_cost
            )
            SELECT
                substr(replace(s.created_at, ' ', 'T'), 1, 13) AS hour_key,
                s.conversation_id,
                COALESCE(NULLIF(TRIM(s.model_name), ''), NULLIF(TRIM(c.model_name), ''), 'Gemini Flash') AS resolved_model,
                COUNT(*) AS step_count,
                COALESCE(SUM(COALESCE(s.billed_input_tokens, 0) + COALESCE(s.billed_output_tokens, 0)), 0) AS billed_tokens,
                COALESCE(SUM(COALESCE(s.billed_cost, 0.0)), 0.0) AS billed_cost
            FROM steps s
            LEFT JOIN conversations c ON s.conversation_id = c.id
            WHERE {where_filter}
            GROUP BY hour_key, s.conversation_id, resolved_model
            """,
            params,
        )
    except sqlite3.OperationalError as exc:
        if "no such table" not in str(exc).lower():
            raise


def _rebuild_hourly_model_rollups(conn: sqlite3.Connection) -> None:
    """Rebuilds hourly_model_rollups from steps joined with conversations."""
    _populate_hourly_model_rollups(conn)


def _populate_hourly_step_rollups(
    conn: sqlite3.Connection, conversation_id: str | None = None
) -> None:
    """Deletes and recomputes hourly_step_rollups for all rows or one conversation."""
    where_filter = (
        "created_at IS NOT NULL AND created_at != ''"
        + non_inherited_sql(conn, "steps")
    )
    params: tuple[Any, ...] = ()
    if conversation_id is not None:
        conn.execute(
            "DELETE FROM hourly_step_rollups WHERE conversation_id = ?",
            (conversation_id,),
        )
        where_filter = f"conversation_id = ? AND {where_filter}"
        params = (conversation_id,)
    else:
        conn.execute("DELETE FROM hourly_step_rollups")

    conn.execute(
        f"""
        INSERT INTO hourly_step_rollups (
            hour_key, conversation_id, step_count, est_tokens, billed_tokens, billed_cost,
            billed_input_tokens, cache_read_tokens, cache_savings_cost
        )
        SELECT 
            substr(replace(created_at, ' ', 'T'), 1, 13) AS hour_key,
            conversation_id,
            COUNT(*) AS step_count,
            COALESCE(SUM(est_tokens), 0) AS est_tokens,
            COALESCE(SUM(COALESCE(billed_input_tokens, 0) + COALESCE(billed_output_tokens, 0)), 0) AS billed_tokens,
            COALESCE(SUM(COALESCE(billed_cost, 0.0)), 0.0) AS billed_cost,
            COALESCE(SUM(COALESCE(billed_input_tokens, 0)), 0) AS billed_input_tokens,
            COALESCE(SUM(COALESCE(cache_read_tokens, 0)), 0) AS cache_read_tokens,
            COALESCE(SUM(COALESCE(cache_savings_cost, 0.0)), 0.0) AS cache_savings_cost
        FROM steps
        WHERE {where_filter}
        GROUP BY hour_key, conversation_id
        """,
        params,
    )


def refresh_conversation_rollups(
    conn: sqlite3.Connection, conversation_id: str
) -> None:
    """Recomputes and updates hourly rollup tables for a specific conversation."""
    was_in_transaction = getattr(conn, "in_transaction", False)
    _populate_hourly_step_rollups(conn, conversation_id)
    _populate_hourly_model_rollups(conn, conversation_id)
    if not was_in_transaction:
        conn.commit()
        _record_rollup_synced(conn)


_ROLLUP_SYNC_LOCK = threading.RLock()
_LAST_SYNCED_STATE: dict[Any, tuple[int | None, int]] = {}


def _extract_db_path(conn: sqlite3.Connection) -> str | None:
    try:
        rows = conn.execute("PRAGMA database_list;").fetchall()
        for row in rows:
            name = row[1] if len(row) > 1 else ""
            file = row[2] if len(row) > 2 else ""
            if name == "main" and file:
                return str(Path(file).resolve())
    except Exception:
        pass
    return None


def invalidate_rollups_sync_cache() -> None:
    """Invalidates the cached rollups sync states across connections."""
    with _ROLLUP_SYNC_LOCK:
        _LAST_SYNCED_STATE.clear()


def _rebuild_hourly_rollups(conn: sqlite3.Connection) -> None:
    was_in_transaction = getattr(conn, "in_transaction", False)
    _populate_hourly_step_rollups(conn)
    _rebuild_hourly_model_rollups(conn)
    if not was_in_transaction:
        conn.commit()


def _get_db_sync_state(conn: sqlite3.Connection) -> tuple[Any, Any]:
    db_path = _extract_db_path(conn)
    if db_path:
        try:
            st = Path(db_path).stat()
            mtime = st.st_mtime_ns
            size = st.st_size
        except OSError:
            mtime = size = 0
        try:
            st_wal = Path(f"{db_path}-wal").stat()
            wal_mtime = st_wal.st_mtime_ns
            wal_size = st_wal.st_size
        except OSError:
            wal_mtime = wal_size = 0
        return (db_path, (mtime, size, wal_mtime, wal_size))
    else:
        tc = getattr(conn, "total_changes", 0)
        return (id(conn), tc)


def _record_rollup_synced(conn: sqlite3.Connection) -> None:
    cache_key, state = _get_db_sync_state(conn)
    with _ROLLUP_SYNC_LOCK:
        _LAST_SYNCED_STATE[cache_key] = state


class RollupStats(NamedTuple):
    """Aggregate step or hourly rollup metrics used for sync verification."""

    step_count: int
    est_tokens: int
    billed_cost: float
    billed_input_tokens: int = 0
    cache_read_tokens: int = 0
    cache_savings_cost: float = 0.0


def _rollup_stats_differ(step_stats: RollupStats, rollup_stats: RollupStats) -> bool:
    """Returns True if aggregate step stats differ from hourly rollup stats."""
    return (
        step_stats.step_count != rollup_stats.step_count
        or step_stats.est_tokens != rollup_stats.est_tokens
        or abs(step_stats.billed_cost - rollup_stats.billed_cost) > 1e-4
        or step_stats.billed_input_tokens != rollup_stats.billed_input_tokens
        or step_stats.cache_read_tokens != rollup_stats.cache_read_tokens
        or abs(step_stats.cache_savings_cost - rollup_stats.cache_savings_cost) > 1e-4
    )


def _stats_differ(
    step_cnt: int,
    step_tokens: int,
    step_cost: float,
    rollup_cnt: int,
    rollup_tokens: int,
    rollup_cost: float,
    step_billed_in: int = 0,
    step_cache_read: int = 0,
    step_cache_savings: float = 0.0,
    rollup_billed_in: int = 0,
    rollup_cache_read: int = 0,
    rollup_cache_savings: float = 0.0,
) -> bool:
    """Backwards-compatible wrapper around _rollup_stats_differ."""
    return _rollup_stats_differ(
        RollupStats(
            step_cnt,
            step_tokens,
            step_cost,
            step_billed_in,
            step_cache_read,
            step_cache_savings,
        ),
        RollupStats(
            rollup_cnt,
            rollup_tokens,
            rollup_cost,
            rollup_billed_in,
            rollup_cache_read,
            rollup_cache_savings,
        ),
    )


def _query_rollup_sync_stats(
    cur: sqlite3.Cursor, conversation_id: str | None = None
) -> tuple[RollupStats, RollupStats]:
    """Queries aggregate step and rollup stats globally or for one conversation."""
    step_where = (
        "created_at IS NOT NULL AND created_at != ''"
        + non_inherited_sql(cur, "steps")
    )
    rollup_where = ""
    params: tuple[Any, ...] = ()
    if conversation_id is not None:
        step_where = f"conversation_id = ? AND {step_where}"
        rollup_where = "WHERE conversation_id = ?"
        params = (conversation_id,)

    step_stats = cur.execute(
        f"""
        SELECT 
            COUNT(*), 
            COALESCE(SUM(est_tokens), 0), 
            COALESCE(SUM(COALESCE(billed_cost, 0.0)), 0.0),
            COALESCE(SUM(COALESCE(billed_input_tokens, 0)), 0),
            COALESCE(SUM(COALESCE(cache_read_tokens, 0)), 0),
            COALESCE(SUM(COALESCE(cache_savings_cost, 0.0)), 0.0)
        FROM steps 
        WHERE {step_where}
        """,
        params,
    ).fetchone()
    rollup_stats = cur.execute(
        f"""
        SELECT 
            COALESCE(SUM(step_count), 0), 
            COALESCE(SUM(est_tokens), 0), 
            COALESCE(SUM(billed_cost), 0.0),
            COALESCE(SUM(COALESCE(billed_input_tokens, 0)), 0),
            COALESCE(SUM(COALESCE(cache_read_tokens, 0)), 0),
            COALESCE(SUM(COALESCE(cache_savings_cost, 0.0)), 0.0)
        FROM hourly_step_rollups
        {rollup_where}
        """,
        params,
    ).fetchone()

    s_vals = tuple(step_stats) if step_stats else (0, 0, 0.0, 0, 0, 0.0)
    r_vals = tuple(rollup_stats) if rollup_stats else (0, 0, 0.0, 0, 0, 0.0)
    return RollupStats(*s_vals), RollupStats(*r_vals)


def _needs_step_rollup_backfill(cur: sqlite3.Cursor) -> bool:
    """Returns True if any historical rollup row lacks backfilled billed_input_tokens."""
    non_inh = non_inherited_sql(cur, "steps", "s")
    return (
        cur.execute(
            f"""
            SELECT 1 FROM hourly_step_rollups r
            WHERE r.billed_tokens > 0
              AND COALESCE(r.billed_input_tokens, 0) = 0
              AND EXISTS (
                  SELECT 1 FROM steps s
                  WHERE s.conversation_id = r.conversation_id
                    AND COALESCE(s.billed_input_tokens, 0) > 0{non_inh}
              )
            LIMIT 1
            """
        ).fetchone()
        is not None
    )


def _ensure_model_rollups_populated(
    conn: sqlite3.Connection, cur: sqlite3.Cursor, in_tx: bool
) -> None:
    """Backfills or repairs hourly_model_rollups when empty or drifted vs hourly_step_rollups."""
    try:
        model_row = cur.execute(
            """
            SELECT COALESCE(SUM(step_count), 0),
                   COALESCE(SUM(billed_tokens), 0),
                   COALESCE(SUM(billed_cost), 0.0)
            FROM hourly_model_rollups
            """
        ).fetchone()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower():
            return
        raise
    step_row = cur.execute(
        """
        SELECT COALESCE(SUM(step_count), 0),
               COALESCE(SUM(billed_tokens), 0),
               COALESCE(SUM(billed_cost), 0.0)
        FROM hourly_step_rollups
        """
    ).fetchone()
    step_count, step_tokens, step_cost = (
        int(step_row[0] or 0),
        int(step_row[1] or 0),
        float(step_row[2] or 0.0),
    )
    model_count, model_tokens, model_cost = (
        int(model_row[0] or 0),
        int(model_row[1] or 0),
        float(model_row[2] or 0.0),
    )
    if (
        model_count != step_count
        or model_tokens != step_tokens
        or abs(model_cost - step_cost) > 1e-4
    ):
        _rebuild_hourly_model_rollups(conn)
        if not in_tx:
            conn.commit()


def ensure_rollups_synced(conn: sqlite3.Connection, force: bool = False) -> None:
    """Verifies that hourly_step_rollups and hourly_model_rollups match steps and rebuilds if out of sync."""
    with _ROLLUP_SYNC_LOCK:
        cur = conn.cursor()
        in_tx = getattr(conn, "in_transaction", False)

        # 1. Fast check: is hourly_step_rollups empty?
        has_rollups = (
            cur.execute("SELECT 1 FROM hourly_step_rollups LIMIT 1").fetchone() is not None
        )
        if not has_rollups:
            # Check if steps table has data; if empty, nothing to build
            has_steps = (
                cur.execute(
                    f"SELECT 1 FROM steps WHERE created_at IS NOT NULL AND created_at != ''{non_inherited_sql(cur, 'steps')} LIMIT 1"
                ).fetchone()
                is not None
            )
            if not has_steps:
                if not in_tx:
                    _record_rollup_synced(conn)
                return
            # Initial build
            _rebuild_hourly_rollups(conn)
            if not in_tx:
                _record_rollup_synced(conn)
            return

        # 2. Fast check 2: if not force and not in_tx, check _LAST_SYNCED_STATE
        if not force and not in_tx:
            cache_key, state = _get_db_sync_state(conn)
            last_state = _LAST_SYNCED_STATE.get(cache_key)
            if last_state is not None and last_state == state:
                return

        # 3. If force, rebuild and record synced
        if force:
            _rebuild_hourly_rollups(conn)
            if not in_tx:
                _record_rollup_synced(conn)
            return

        # 4. When _LAST_SYNCED_STATE misses (e.g. cross-process sync, upgraded DB, or after cache clear):
        # Backfill hourly_model_rollups before any single-conversation refresh can seed a partial table.
        _ensure_model_rollups_populated(conn, cur, in_tx)

        # Self-heal legacy hourly_step_rollups rows if an earlier forced rebuild failed transiently.
        if _needs_step_rollup_backfill(cur):
            _rebuild_hourly_rollups(conn)
            if not in_tx:
                _record_rollup_synced(conn)
            return

        max_id_row = cur.execute("SELECT MAX(id) FROM steps").fetchone()
        max_id = (max_id_row[0] or 0) if max_id_row else 0

        if max_id <= MAX_ID_FULL_SYNC_THRESHOLD:
            # Small databases / unit tests: run full steps vs hourly_step_rollups comparison
            step_stats, rollup_stats = _query_rollup_sync_stats(cur)

            if _rollup_stats_differ(step_stats, rollup_stats):
                _rebuild_hourly_rollups(conn)

            if not in_tx:
                _record_rollup_synced(conn)
        else:
            # Production DB with > MAX_ID_FULL_SYNC_THRESHOLD steps (and not force): check latest conversation
            row = cur.execute(
                "SELECT conversation_id FROM steps WHERE id = ?", (max_id,)
            ).fetchone()
            if row:
                latest_cid = row[0]
                step_stats, rollup_stats = _query_rollup_sync_stats(cur, latest_cid)

                if _rollup_stats_differ(step_stats, rollup_stats):
                    refresh_conversation_rollups(conn, latest_cid)

            if not in_tx:
                _record_rollup_synced(conn)


if __name__ == "__main__":
    init_db()
    print(f"Initialized Antigravity analytics database at: {DEFAULT_DB_PATH}")
