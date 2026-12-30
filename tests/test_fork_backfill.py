from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from unittest.mock import patch

from context_monitor.db import get_db_connection, init_db
from scripts.backfill_analytics import run_backfill


def _encode_varint(val: int) -> bytes:
    out = bytearray()
    while True:
        b = val & 0x7F
        val >>= 7
        if val:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _write_fork_parent_ref(convs_dir: Path, cid: str, parent_cid: str, fork_step: int) -> None:
    convs_dir.mkdir(parents=True, exist_ok=True)
    blob = (
        _encode_varint((2 << 3) | 0)
        + _encode_varint(fork_step)
        + _encode_varint((6 << 3) | 2)
        + _encode_varint(len(parent_cid))
        + parent_cid.encode("utf-8")
    )
    conn = sqlite3.connect(convs_dir / f"{cid}.db")
    conn.execute("CREATE TABLE parent_references (idx INTEGER PRIMARY KEY, data BLOB)")
    conn.execute("INSERT INTO parent_references (idx, data) VALUES (0, ?)", (blob,))
    conn.commit()
    conn.close()


def _write_transcript(brain_dir: Path, cid: str, rows: list[dict]) -> None:
    p = brain_dir / cid / ".system_generated" / "logs" / "transcript.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")


def test_backfill_deduplicates_fork_history_heals_existing_rows_and_preserves_subagents(tmp_path: Path) -> None:
    db_file = tmp_path / "analytics.db"
    init_db(db_file)
    brain_dir = tmp_path / "brain"
    convs_dir = tmp_path / "conversations"

    parent_cid = "11111111-1111-4111-8111-111111111111"
    fork_cid = "22222222-2222-4222-8222-222222222222"
    pre_sub_cid = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    post_sub_cid = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"

    # Seed a stale pre-fix fork row (old parent created_at + stolen pre_sub_cid) to verify --force healing
    with get_db_connection(db_file) as conn:
        conn.execute(
            """
            INSERT INTO conversations (id, title, created_at, updated_at, total_steps, total_tokens, billed_cost)
            VALUES (?, 'Stale Fork', '2026-12-11T15:00:00Z', '2026-12-21T17:00:12Z', 6, 9999, 50.0)
            """,
            (fork_cid,),
        )
        conn.execute(
            """
            INSERT INTO conversations (id, title, parent_id, root_id, depth)
            VALUES (?, 'Stolen Sub', ?, ?, 1)
            """,
            (pre_sub_cid, fork_cid, fork_cid),
        )
        conn.commit()

    prefix = [
        {"step_index": 1, "type": "USER_INPUT", "source": "user", "created_at": "2026-12-11T15:00:00Z", "content": "Original task " + ("a" * 3800), "est_tokens": 1000},
        {
            "step_index": 2,
            "type": "PLANNER_RESPONSE",
            "source": "assistant",
            "created_at": "2026-12-11T15:00:10Z",
            "content": "Spawning pre-fork subagent",
            "est_tokens": 600,
            "input_tokens": 20_000,
            "output_tokens": 600,
            "tool_calls": [
                {"name": "invoke_subagent", "args": {"TypeName": "research", "Role": "Pre Sub", "Prompt": "x"}},
                {"name": "write_file", "args": {"Path": "/repo/x.py", "Content": "1\n2\n3\n"}},
            ],
        },
        {"step_index": 3, "type": "GENERIC", "source": "tool", "created_at": "2026-12-11T15:00:12Z", "tool_name": "invoke_subagent", "content": json.dumps({"conversationId": pre_sub_cid}), "est_tokens": 100},
    ]
    _write_transcript(brain_dir, parent_cid, prefix)
    _write_transcript(
        brain_dir,
        pre_sub_cid,
        [
            {"step_index": 1, "type": "USER_INPUT", "source": "user", "created_at": "2026-12-11T15:00:15Z", "content": "sub prompt", "est_tokens": 100},
            {"step_index": 2, "type": "PLANNER_RESPONSE", "source": "assistant", "created_at": "2026-12-11T15:00:20Z", "content": "sub done", "est_tokens": 200, "input_tokens": 1_000, "output_tokens": 200},
        ],
    )

    _write_fork_parent_ref(convs_dir, fork_cid, parent_cid, fork_step=3)
    fork_rows = prefix + [
        {"step_index": 4, "type": "USER_INPUT", "source": "user", "created_at": "2026-12-21T17:00:00Z", "content": "Branch work", "est_tokens": 50},
        {
            "step_index": 5,
            "type": "PLANNER_RESPONSE",
            "source": "assistant",
            "created_at": "2026-12-21T17:00:10Z",
            "content": "Spawning post-fork subagent",
            "est_tokens": 80,
            "input_tokens": 21_000,
            "output_tokens": 80,
            "tool_calls": [
                {"name": "invoke_subagent", "args": {"TypeName": "research", "Role": "Post Sub", "Prompt": "y"}},
            ],
        },
        {"step_index": 6, "type": "GENERIC", "source": "tool", "created_at": "2026-12-21T17:00:12Z", "tool_name": "invoke_subagent", "content": json.dumps({"conversationId": post_sub_cid}), "est_tokens": 40},
    ]
    _write_transcript(brain_dir, fork_cid, fork_rows)
    _write_transcript(
        brain_dir,
        post_sub_cid,
        [
            {"step_index": 1, "type": "USER_INPUT", "source": "user", "created_at": "2026-12-21T17:00:15Z", "content": "post sub", "est_tokens": 100},
        ],
    )

    with patch("context_monitor.quota.discover_language_server_credentials", return_value=(None, None)):
        run_backfill(brain_dir=brain_dir, db_path=db_file, conversations_dir=convs_dir, force=True)

    with get_db_connection(db_file) as conn:
        parent_row = conn.execute("SELECT total_steps, total_tokens, billed_cost, lines_written FROM conversations WHERE id = ?", (parent_cid,)).fetchone()
        fork_row = conn.execute(
            "SELECT forked_from_id, fork_step_index, total_steps, total_tokens, billed_cost, lines_written, created_at FROM conversations WHERE id = ?",
            (fork_cid,),
        ).fetchone()
        assert parent_row["total_steps"] == 3
        assert parent_row["total_tokens"] > 1000
        assert parent_row["lines_written"] == 3
        assert fork_row["forked_from_id"] == parent_cid
        assert fork_row["fork_step_index"] == 3
        assert fork_row["total_steps"] == 3
        assert 0 < fork_row["total_tokens"] < 300
        assert fork_row["lines_written"] == 0
        # Existing stale pre-fix row's created_at healed to post-fork timestamp
        assert fork_row["created_at"] == "2026-12-21T17:00:00Z"

        # Hourly rollups for 2026-12-11T15 contain ONLY parent_cid + pre_sub_cid, NOT fork_cid
        dec11_cids = {
            r["conversation_id"]
            for r in conn.execute("SELECT conversation_id FROM hourly_step_rollups WHERE hour_key = '2026-12-11T15'").fetchall()
        }
        assert parent_cid in dec11_cids
        assert fork_cid not in dec11_cids

        # Subagent ownership restored to parent_cid; post-fork subagent owned by fork_cid with post-fork role
        pre_sub = conn.execute("SELECT parent_id, root_id FROM conversations WHERE id = ?", (pre_sub_cid,)).fetchone()
        post_sub = conn.execute("SELECT parent_id, root_id, subagent_role FROM conversations WHERE id = ?", (post_sub_cid,)).fetchone()
        assert pre_sub["parent_id"] == parent_cid
        assert pre_sub["root_id"] == parent_cid
        assert post_sub["parent_id"] == fork_cid
        assert post_sub["root_id"] == fork_cid
        assert post_sub["subagent_role"] == "Post Sub"


def test_backfill_captures_find_by_name_search_dir_and_multi_hunk_edits(tmp_path: Path) -> None:
    db_file = tmp_path / "analytics.db"
    init_db(db_file)
    brain_dir = tmp_path / "brain"
    convs_dir = tmp_path / "conversations"

    parent_cid = "55555555-5555-4555-8555-555555555555"
    fork_cid = "66666666-6666-4666-8666-666666666666"
    _write_fork_parent_ref(convs_dir, fork_cid, parent_cid, fork_step=2)

    rows = [
        {
            "step_index": 1,
            "type": "USER_INPUT",
            "source": "user",
            "created_at": "2026-12-11T15:00:00Z",
            "content": "Inherited task",
            "est_tokens": 50,
        },
        {
            "step_index": 2,
            "type": "PLANNER_RESPONSE",
            "source": "assistant",
            "created_at": "2026-12-11T15:00:10Z",
            "content": "Inherited multi-hunk edit",
            "est_tokens": 80,
            "input_tokens": 1000,
            "output_tokens": 80,
            "tool_calls": [
                {
                    "name": "edit_file",
                    "args": {
                        "Path": "/repo/src/inherited.py",
                        "Edits": [
                            {"Target": "a", "Replacement": "b\nc\nd"},
                            {"Target": "e", "Replacement": "f\ng"},
                        ],
                    },
                },
            ],
        },
        {
            "step_index": 3,
            "type": "USER_INPUT",
            "source": "user",
            "created_at": "2026-12-21T17:00:00Z",
            "content": "Search and edit files",
            "est_tokens": 50,
        },
        {
            "step_index": 4,
            "type": "PLANNER_RESPONSE",
            "source": "assistant",
            "created_at": "2026-12-21T17:00:10Z",
            "content": "Running find and multi-hunk edits",
            "est_tokens": 100,
            "input_tokens": 1200,
            "output_tokens": 100,
            "tool_calls": [
                {
                    "name": "find_by_name",
                    "args": {"SearchDirectory": "/repo/src", "Pattern": "*.py"},
                },
                {
                    "name": "edit_file",
                    "args": {
                        "Path": "/repo/src/a.py",
                        "Edits": [
                            {"Target": "x", "Replacement": "y\nz"},
                            {"Target": "p", "Replacement": "q"},
                        ],
                    },
                },
                {
                    "name": "multi_replace_file_content",
                    "args": {
                        "TargetFile": "/repo/src/b.py",
                        "ReplacementChunks": [{"ReplacementContent": "r\ns"}],
                    },
                },
            ],
        },
    ]
    _write_transcript(brain_dir, fork_cid, rows)

    with patch("context_monitor.quota.discover_language_server_credentials", return_value=(None, None)):
        run_backfill(brain_dir=brain_dir, db_path=db_file, conversations_dir=convs_dir, force=True)

    with get_db_connection(db_file) as conn:
        find_row = conn.execute(
            "SELECT target_path FROM tool_executions WHERE conversation_id = ? AND tool_name = 'find_by_name'",
            (fork_cid,),
        ).fetchone()
        conv_row = conn.execute(
            "SELECT lines_edited FROM conversations WHERE id = ?",
            (fork_cid,),
        ).fetchone()
        assert find_row is not None
        assert find_row["target_path"] == "/repo/src"
        assert conv_row["lines_edited"] == 5
