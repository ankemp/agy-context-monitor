from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from context_monitor.db import get_db_connection, init_db
from scripts.ingest import analyze_transcript, format_ephemeral_status, sync_to_sqlite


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


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")


def test_ingest_fork_excludes_inherited_metrics_and_protects_parent_subagents(tmp_path: Path) -> None:
    db_file = tmp_path / "analytics.db"
    init_db(db_file)
    brain_dir = tmp_path / "brain"
    convs_dir = tmp_path / "conversations"

    parent_cid = "11111111-1111-4111-8111-111111111111"
    fork_cid = "22222222-2222-4222-8222-222222222222"
    pre_sub_cid = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    post_sub_cid = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"

    # Large pre-fork payload (~4000 chars / ~1050 tokens) so Turn-1 diff would exceed 1000 tokens if prefix leaked
    large_prefix_prompt = "Build vendor merge feature. " + ("detail " * 600)
    prefix_steps = [
        {
            "step_index": 1,
            "type": "USER_INPUT",
            "source": "user",
            "created_at": "2026-12-11T15:00:00Z",
            "content": large_prefix_prompt,
            "est_tokens": 1100,
        },
        {
            "step_index": 2,
            "type": "PLANNER_RESPONSE",
            "source": "assistant",
            "created_at": "2026-12-11T15:00:10Z",
            "content": "Dispatching researcher",
            "est_tokens": 1000,
            "input_tokens": 20_000,
            "output_tokens": 1_000,
            "tool_calls": [
                {
                    "name": "invoke_subagent",
                    "args": {"TypeName": "research", "Role": "Pre Researcher", "Prompt": "check"},
                },
                {
                    "name": "write_file",
                    "args": {"Path": "/repo/src/a.py", "Content": "a = 1\nb = 2\n"},
                },
            ],
        },
        {
            "step_index": 3,
            "type": "GENERIC",
            "source": "tool",
            "created_at": "2026-12-11T15:00:12Z",
            "tool_name": "invoke_subagent",
            "content": json.dumps({"conversationId": pre_sub_cid}),
            "est_tokens": 200,
        },
    ]

    # Sync parent first so pre_sub_cid is owned by parent_cid
    parent_transcript = brain_dir / parent_cid / ".system_generated" / "logs" / "transcript.jsonl"
    _write_jsonl(parent_transcript, prefix_steps)
    parent_analysis = analyze_transcript(parent_transcript, "Gemini 3.1 Pro", cid=parent_cid, conversations_dir=convs_dir)
    sync_to_sqlite(parent_cid, "Gemini 3.1 Pro", parent_analysis, db_path=db_file, conversations_dir=convs_dir, brain_dir=brain_dir)

    # Fork at step 3 with 3 small new post-fork steps (steps 4..6)
    _write_fork_parent_ref(convs_dir, fork_cid, parent_cid, fork_step=3)
    fork_steps = prefix_steps + [
        {
            "step_index": 4,
            "type": "USER_INPUT",
            "source": "user",
            "created_at": "2026-12-21T17:00:00Z",
            "content": "Adapt for frequency templates",
            "est_tokens": 100,
        },
        {
            "step_index": 5,
            "type": "PLANNER_RESPONSE",
            "source": "assistant",
            "created_at": "2026-12-21T17:00:10Z",
            "content": "Dispatching post-fork researcher",
            "est_tokens": 120,
            "input_tokens": 22_000,
            "output_tokens": 120,
            "tool_calls": [
                {
                    "name": "invoke_subagent",
                    "args": {"TypeName": "research", "Role": "Post Researcher", "Prompt": "check2"},
                },
                {
                    "name": "edit_file",
                    "args": {"Path": "/repo/src/b.py", "Target": "x", "Replacement": "y\nz"},
                },
            ],
        },
        {
            "step_index": 6,
            "type": "GENERIC",
            "source": "tool",
            "created_at": "2026-12-21T17:00:12Z",
            "tool_name": "invoke_subagent",
            "content": json.dumps({"conversationId": post_sub_cid}),
            "est_tokens": 40,
        },
    ]

    fork_transcript = brain_dir / fork_cid / ".system_generated" / "logs" / "transcript.jsonl"
    _write_jsonl(fork_transcript, fork_steps)
    fork_analysis = analyze_transcript(fork_transcript, "Gemini 3.1 Pro", cid=fork_cid, conversations_dir=convs_dir)

    # Active live context includes full inherited prefix + new turns (22_120 + 40)
    assert fork_analysis["active_context_tokens"] == 22_160
    assert fork_analysis["forked_from_id"] == parent_cid
    assert fork_analysis["fork_step_index"] == 3
    # Incremental metrics (including total_tokens) reflect ONLY post-fork steps 4..6
    assert fork_analysis["total_steps"] == 3
    assert 0 < fork_analysis["total_tokens"] < 300
    assert fork_analysis["user_prompts"] == 1
    assert fork_analysis["tool_calls_count"] == 2
    assert fork_analysis["lines_written"] == 0
    assert fork_analysis["lines_edited"] == 2
    assert fork_analysis["start_time"] == "2026-12-21T17:00:00Z"

    diff_res = sync_to_sqlite(
        fork_cid,
        "Gemini 3.1 Pro",
        fork_analysis,
        db_path=db_file,
        conversations_dir=convs_dir,
        brain_dir=brain_dir,
    )

    # Turn-1 diff excludes the ~1050-token pre-fork prefix
    assert diff_res.compaction_detected is False
    assert 0 < diff_res.added_tokens < 250

    # Ephemeral bar shows full live context (~22.2k) and small turn delta
    bar = format_ephemeral_status(
        active_pct=fork_analysis["active_context_tokens"] / 512_000 * 100,
        active_tokens=fork_analysis["active_context_tokens"],
        active_max=512_000,
        added_tok=diff_res.added_tokens,
        diff_res=diff_res,
        session_cost=fork_analysis["billed_cost"],
    )
    assert "22.2k / 512.0k" in bar

    with get_db_connection(db_file) as conn:
        conv_row = conn.execute(
            "SELECT forked_from_id, fork_step_index, total_steps, total_tokens, user_prompts, tool_calls_count, lines_written, lines_edited, created_at FROM conversations WHERE id = ?",
            (fork_cid,),
        ).fetchone()
        assert conv_row["forked_from_id"] == parent_cid
        assert conv_row["fork_step_index"] == 3
        assert conv_row["total_steps"] == 3
        assert conv_row["total_tokens"] == fork_analysis["total_tokens"]
        assert conv_row["user_prompts"] == 1
        assert conv_row["tool_calls_count"] == 2
        assert conv_row["lines_written"] == 0
        assert conv_row["lines_edited"] == 2
        assert conv_row["created_at"] == "2026-12-21T17:00:00Z"

        # Steps & tool_executions have exact is_inherited flags
        step_flags = conn.execute(
            "SELECT step_index, is_inherited, billed_cost FROM steps WHERE conversation_id = ? ORDER BY step_index",
            (fork_cid,),
        ).fetchall()
        assert [(r["step_index"], r["is_inherited"]) for r in step_flags] == [
            (1, 1), (2, 1), (3, 1), (4, 0), (5, 0), (6, 0)
        ]
        assert all(r["billed_cost"] == 0.0 for r in step_flags[:3])
        assert step_flags[4]["billed_cost"] > 0.0

        te_flags = conn.execute(
            "SELECT step_index, is_inherited FROM tool_executions WHERE conversation_id = ? ORDER BY id",
            (fork_cid,),
        ).fetchall()
        assert [(r["step_index"], r["is_inherited"]) for r in te_flags] == [
            (2, 1), (2, 1), (5, 0), (5, 0)
        ]

        # Pre-fork subagent MUST stay owned by parent_cid; post-fork subagent owned by fork_cid with post-fork role
        pre_sub = conn.execute("SELECT parent_id, root_id FROM conversations WHERE id = ?", (pre_sub_cid,)).fetchone()
        post_sub = conn.execute("SELECT parent_id, root_id, subagent_role FROM conversations WHERE id = ?", (post_sub_cid,)).fetchone()
        assert pre_sub["parent_id"] == parent_cid
        assert pre_sub["root_id"] == parent_cid
        assert post_sub["parent_id"] == fork_cid
        assert post_sub["root_id"] == fork_cid
        assert post_sub["subagent_role"] == "Post Researcher"


def test_ingest_self_heals_legacy_pre_fix_fork_rows(tmp_path: Path) -> None:
    db_file = tmp_path / "analytics.db"
    init_db(db_file)
    brain_dir = tmp_path / "brain"
    convs_dir = tmp_path / "conversations"

    parent_cid = "33333333-3333-4333-8333-333333333333"
    fork_cid = "44444444-4444-4444-8444-444444444444"

    steps = [
        {"step_index": 1, "type": "USER_INPUT", "source": "user", "created_at": "2026-12-11T15:00:00Z", "content": "old", "est_tokens": 500},
        {"step_index": 2, "type": "PLANNER_RESPONSE", "source": "assistant", "created_at": "2026-12-11T15:00:10Z", "content": "old reply", "est_tokens": 500, "input_tokens": 10_000, "output_tokens": 500},
        {"step_index": 3, "type": "USER_INPUT", "source": "user", "created_at": "2026-12-21T17:00:00Z", "content": "new", "est_tokens": 200},
    ]
    transcript = brain_dir / fork_cid / ".system_generated" / "logs" / "transcript.jsonl"
    _write_jsonl(transcript, steps)

    # First sync WITHOUT parent_references (simulating pre-fix ingestion)
    pre_analysis = analyze_transcript(transcript, "Gemini 3.1 Pro", cid=fork_cid, conversations_dir=convs_dir)
    sync_to_sqlite(fork_cid, "Gemini 3.1 Pro", pre_analysis, db_path=db_file, conversations_dir=convs_dir, brain_dir=brain_dir)

    # Now parent_references is present and a new step arrives -> is_append_only must detect is_inherited mismatch and self-heal
    _write_fork_parent_ref(convs_dir, fork_cid, parent_cid, fork_step=2)
    steps.append({"step_index": 4, "type": "PLANNER_RESPONSE", "source": "assistant", "created_at": "2026-12-21T17:00:10Z", "content": "new reply", "est_tokens": 300, "input_tokens": 11_000, "output_tokens": 300})
    _write_jsonl(transcript, steps)

    healed_analysis = analyze_transcript(transcript, "Gemini 3.1 Pro", cid=fork_cid, conversations_dir=convs_dir)
    sync_to_sqlite(fork_cid, "Gemini 3.1 Pro", healed_analysis, db_path=db_file, conversations_dir=convs_dir, brain_dir=brain_dir)

    with get_db_connection(db_file) as conn:
        conv = conn.execute("SELECT forked_from_id, fork_step_index, total_steps, created_at FROM conversations WHERE id = ?", (fork_cid,)).fetchone()
        assert conv["forked_from_id"] == parent_cid
        assert conv["fork_step_index"] == 2
        assert conv["total_steps"] == 2
        assert conv["created_at"] == "2026-12-21T17:00:00Z"
        flags = conn.execute("SELECT step_index, is_inherited, billed_cost FROM steps WHERE conversation_id = ? ORDER BY step_index", (fork_cid,)).fetchall()
        assert [(r["step_index"], r["is_inherited"]) for r in flags] == [(1, 1), (2, 1), (3, 0), (4, 0)]
        assert flags[1]["billed_cost"] == 0.0
        assert flags[3]["billed_cost"] > 0.0


def test_ingest_captures_find_by_name_search_dir_and_multi_hunk_edits(tmp_path: Path) -> None:
    db_file = tmp_path / "analytics.db"
    init_db(db_file)
    brain_dir = tmp_path / "brain"
    convs_dir = tmp_path / "conversations"

    parent_cid = "55555555-5555-4555-8555-555555555555"
    fork_cid = "66666666-6666-4666-8666-666666666666"
    _write_fork_parent_ref(convs_dir, fork_cid, parent_cid, fork_step=2)

    steps = [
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

    transcript = brain_dir / fork_cid / ".system_generated" / "logs" / "transcript.jsonl"
    _write_jsonl(transcript, steps)

    analysis = analyze_transcript(transcript, "Gemini 3.1 Pro", cid=fork_cid, conversations_dir=convs_dir)
    sync_to_sqlite(fork_cid, "Gemini 3.1 Pro", analysis, db_path=db_file, conversations_dir=convs_dir, brain_dir=brain_dir)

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
