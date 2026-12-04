"""Tests for preferring transcript_full.jsonl with native JSON arg hardening and storage capping."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from context_monitor.db import get_db_connection, init_db
from scripts import backfill_analytics, ingest


def _write_jsonl(path: Path, steps: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        for step in steps:
            f.write(json.dumps(step) + "\n")


def test_resolve_preferred_transcript_path_prefers_full_and_falls_back(tmp_path: Path):
    from scripts.ingest import resolve_preferred_transcript_path
    from scripts.backfill_analytics import _find_transcript_path

    conv_dir = tmp_path / "11111111-2222-3333-4444-555555555555"
    logs_dir = conv_dir / ".system_generated" / "logs"
    tx = logs_dir / "transcript.jsonl"
    tx_full = logs_dir / "transcript_full.jsonl"

    # 1. Only transcript.jsonl exists
    _write_jsonl(tx, [{"step_index": 0, "type": "USER_INPUT", "content": "hi"}])
    assert resolve_preferred_transcript_path(tx) == tx
    assert resolve_preferred_transcript_path(conv_dir) == tx
    assert _find_transcript_path(conv_dir) == tx

    # 2. Sibling transcript_full.jsonl exists and is 0 bytes -> falls back to transcript.jsonl
    tx_full.write_text("", encoding="utf-8")
    assert resolve_preferred_transcript_path(tx) == tx
    assert resolve_preferred_transcript_path(conv_dir) == tx
    assert _find_transcript_path(conv_dir) == tx

    # 3. Sibling transcript_full.jsonl is non-empty -> preferred over transcript.jsonl
    _write_jsonl(tx_full, [{"step_index": 0, "type": "USER_INPUT", "content": "hi full"}])
    assert resolve_preferred_transcript_path(tx) == tx_full
    assert resolve_preferred_transcript_path(conv_dir) == tx_full
    assert _find_transcript_path(conv_dir) == tx_full

    # 4. Top-level directory fallback (without .system_generated/logs/)
    flat_dir = tmp_path / "22222222-2222-3333-4444-555555555555"
    flat_tx = flat_dir / "transcript.jsonl"
    flat_full = flat_dir / "transcript_full.jsonl"
    _write_jsonl(flat_tx, [{"step_index": 0, "type": "USER_INPUT", "content": "flat"}])
    assert resolve_preferred_transcript_path(flat_dir) == flat_tx
    assert _find_transcript_path(flat_dir) == flat_tx

    flat_full.write_text("", encoding="utf-8")
    assert resolve_preferred_transcript_path(flat_dir) == flat_tx
    assert _find_transcript_path(flat_dir) == flat_tx

    _write_jsonl(flat_full, [{"step_index": 0, "type": "USER_INPUT", "content": "flat full"}])
    assert resolve_preferred_transcript_path(flat_dir) == flat_full
    assert _find_transcript_path(flat_dir) == flat_full

    # 5. Non-standard file name passes through unchanged
    custom = tmp_path / "custom.jsonl"
    _write_jsonl(custom, [{"step_index": 0, "type": "USER_INPUT", "content": "custom"}])
    assert resolve_preferred_transcript_path(custom) == custom


def test_ingest_and_backfill_handle_native_json_args_and_nulls(tmp_path: Path):
    cid = "33333333-4444-5555-6666-777777777777"
    conv_dir = tmp_path / "brain" / cid
    logs_dir = conv_dir / ".system_generated" / "logs"
    tx_full = logs_dir / "transcript_full.jsonl"
    empty_convs = tmp_path / "conversations"
    empty_convs.mkdir(parents=True, exist_ok=True)

    big_read_output = "R" * 16000
    steps = [
        {
            "step_index": 0,
            "type": "USER_INPUT",
            "source": "USER",
            "created_at": "2026-04-01T10:00:00Z",
            "content": "Inspect files and run tests",
        },
        {
            "step_index": 1,
            "type": "PLANNER_RESPONSE",
            "source": "MODEL",
            "created_at": "2026-04-01T10:00:05Z",
            "content": "Calling tools",
            "tool_calls": [
                {"name": "read_board"},
                {"name": "read_file", "args": None},
                {
                    "name": "read_file",
                    "args": {
                        "AbsolutePath": None,
                        "Path": "/tmp/foo.py",
                        "StartLine": 1,
                    },
                },
                {
                    "name": "read_file",
                    "args": {"AbsolutePath": None},
                },
                {
                    "name": "run_command",
                    "args": {
                        "CommandLine": "pytest -q",
                        "WaitMsBeforeAsync": 5000,
                    },
                },
                {"name": "list_dir", "args": {"DirectoryPath": None}},
                {"name": "find_by_name", "args": {"Pattern": 123}},
                {"name": "grep_search", "args": {"Query": None}},
                {
                    "name": "call_mcp_tool",
                    "args": {
                        "ServerName": "srv",
                        "ToolName": "do_thing",
                        "Arguments": {"k": 1},
                    },
                },
                {
                    "name": "write_file",
                    "args": {
                        "Path": "/tmp/out.py",
                        "Content": "line1\nline2\nline3\n",
                    },
                },
            ],
        },
        {
            "step_index": 2,
            "type": "GENERIC",
            "source": "TOOL",
            "created_at": "2026-04-01T10:00:06Z",
            "content": "board ok",
        },
        {
            "step_index": 3,
            "type": "GENERIC",
            "source": "TOOL",
            "created_at": "2026-04-01T10:00:07Z",
            "content": "null args read ok",
        },
        {
            "step_index": 4,
            "type": "GENERIC",
            "source": "TOOL",
            "created_at": "2026-04-01T10:00:08Z",
            "content": big_read_output,
        },
        {
            "step_index": 5,
            "type": "GENERIC",
            "source": "TOOL",
            "created_at": "2026-04-01T10:00:09Z",
            "content": "abs path none read ok",
        },
        {
            "step_index": 6,
            "type": "GENERIC",
            "source": "TOOL",
            "created_at": "2026-04-01T10:00:10Z",
            "content": "The command exited with code 0",
        },
        {
            "step_index": 7,
            "type": "GENERIC",
            "source": "TOOL",
            "created_at": "2026-04-01T10:00:11Z",
            "content": "Summary: This directory contains 2 items",
        },
        {
            "step_index": 8,
            "type": "GENERIC",
            "source": "TOOL",
            "created_at": "2026-04-01T10:00:12Z",
            "content": "Found 1 results",
        },
        {
            "step_index": 9,
            "type": "GENERIC",
            "source": "TOOL",
            "created_at": "2026-04-01T10:00:13Z",
            "content": "LineNumber: 10",
        },
        {
            "step_index": 10,
            "type": "GENERIC",
            "source": "TOOL",
            "created_at": "2026-04-01T10:00:14Z",
            "content": "mcp ok",
        },
        {
            "step_index": 11,
            "type": "GENERIC",
            "source": "TOOL",
            "created_at": "2026-04-01T10:00:15Z",
            "content": "Created file /tmp/out.py",
        },
    ]
    _write_jsonl(tx_full, steps)

    # Test ingest.analyze_transcript
    ingest_res = ingest.analyze_transcript(
        tx_full, cid=cid, conversations_dir=empty_convs
    )
    assert ingest_res["lines_written"] == 3
    run_cmd_execs = [
        te for te in ingest_res["tool_executions"] if te["tool_name"] == "run_command"
    ]
    assert len(run_cmd_execs) == 1
    assert run_cmd_execs[0]["command_line"] == "pytest -q"

    step4_ingest = next(s for s in ingest_res["steps"] if s["step_index"] == 4)
    assert step4_ingest["est_tokens"] > 4000

    # Test backfill_analytics.parse_conversation
    bf_res = backfill_analytics.parse_conversation(
        conv_dir, conversations_dir=empty_convs
    )
    assert bf_res is not None
    assert bf_res["conversation"]["lines_written"] == 3
    bf_run_cmd_execs = [
        te for te in bf_res["tool_executions"] if te["tool_name"] == "run_command"
    ]
    assert len(bf_run_cmd_execs) == 1
    assert bf_run_cmd_execs[0]["command_line"] == "pytest -q"

    step4_bf = next(s for s in bf_res["steps"] if s["step_index"] == 4)
    assert step4_bf["est_tokens"] > 4000

    # Verify backfill writes capped tool_result blocks while preserving tool_use JSON
    db_path = tmp_path / "backfill.db"
    backfill_analytics.run_backfill(
        brain_dir=tmp_path / "brain",
        conversation_id=cid,
        db_path=db_path,
        conversations_dir=empty_convs,
    )
    conn = get_db_connection(db_path)
    try:
        tr_row = conn.execute(
            "SELECT content FROM transcript_blocks WHERE conversation_id = ? AND step_index = 4 AND block_type = 'tool_result'",
            (cid,),
        ).fetchone()
        assert tr_row is not None
        assert len(tr_row["content"]) <= 8300
        assert "<truncated " in tr_row["content"]

        tu_rows = conn.execute(
            "SELECT content FROM transcript_blocks WHERE conversation_id = ? AND step_index = 1 AND block_type = 'tool_use'",
            (cid,),
        ).fetchall()
        assert len(tu_rows) == 10
        for row in tu_rows:
            parsed_args = json.loads(row["content"].strip())
            assert isinstance(parsed_args, dict)
    finally:
        conn.close()


def test_live_cutover_from_truncated_to_full_does_not_trigger_compaction(
    tmp_path: Path, monkeypatch
):
    cid = "44444444-5555-6666-7777-888888888888"
    conv_dir = tmp_path / "brain" / cid
    logs_dir = conv_dir / ".system_generated" / "logs"
    tx = logs_dir / "transcript.jsonl"
    tx_full = logs_dir / "transcript_full.jsonl"
    db_path = tmp_path / "analytics.db"
    empty_convs = tmp_path / "conversations"
    empty_convs.mkdir(parents=True, exist_ok=True)

    # Isolate quota/profile lookups from host environment
    monkeypatch.setattr(ingest, "sync_and_get_quota_state", lambda *a, **kw: None)
    monkeypatch.setattr(ingest, "get_hourly_activity_profile", lambda *a, **kw: None)

    init_db(db_path)

    truncated_steps = [
        {
            "step_index": 0,
            "type": "USER_INPUT",
            "source": "USER",
            "created_at": "2026-04-01T11:00:00Z",
            "content": "Read the large file",
        },
        {
            "step_index": 1,
            "type": "PLANNER_RESPONSE",
            "source": "MODEL",
            "created_at": "2026-04-01T11:00:02Z",
            "content": "Reading file",
            "tool_calls": [
                {
                    "name": "read_file",
                    "args": {
                        "Path": '"/tmp/large.py"',
                        "StartLine": "1",
                    },
                }
            ],
        },
        {
            "step_index": 2,
            "type": "GENERIC",
            "source": "TOOL",
            "created_at": "2026-04-01T11:00:03Z",
            "content": "A" * 2000 + "\n<truncated 12000 bytes>\n" + "B" * 2000,
        },
        {
            "step_index": 3,
            "type": "PLANNER_RESPONSE",
            "source": "MODEL",
            "created_at": "2026-04-01T11:00:05Z",
            "content": "I have read the file.",
        },
    ]
    _write_jsonl(tx, truncated_steps)

    # Phase 1: Initial ingest using transcript.jsonl
    analysis_v1 = ingest.analyze_transcript(
        tx, cid=cid, conversations_dir=empty_convs
    )
    diff_v1 = ingest.sync_to_sqlite(
        cid,
        analysis_v1["latest_model"],
        analysis_v1,
        attach_profile=False,
        db_path=db_path,
        conversations_dir=empty_convs,
    )
    assert diff_v1 is not None
    assert diff_v1.compaction_detected is False

    conn = get_db_connection(db_path)
    try:
        step2_v1 = conn.execute(
            "SELECT est_tokens FROM steps WHERE conversation_id = ? AND step_index = 2",
            (cid,),
        ).fetchone()
        assert step2_v1 is not None
        assert step2_v1["est_tokens"] < 2000
    finally:
        conn.close()

    # Phase 2: Sibling transcript_full.jsonl appears with untruncated step 2,
    # native JSON args on step 1, unchanged step 0 and step 3, plus new step 4.
    full_steps = [
        truncated_steps[0],
        {
            "step_index": 1,
            "type": "PLANNER_RESPONSE",
            "source": "MODEL",
            "created_at": "2026-04-01T11:00:02Z",
            "content": "Reading file",
            "tool_calls": [
                {
                    "name": "read_file",
                    "args": {
                        "Path": "/tmp/large.py",
                        "StartLine": 1,
                    },
                }
            ],
        },
        {
            "step_index": 2,
            "type": "GENERIC",
            "source": "TOOL",
            "created_at": "2026-04-01T11:00:03Z",
            "content": "X" * 16000,
        },
        truncated_steps[3],
        {
            "step_index": 4,
            "type": "USER_INPUT",
            "source": "USER",
            "created_at": "2026-04-01T11:00:10Z",
            "content": "Thanks, now summarize it.",
        },
    ]
    _write_jsonl(tx_full, full_steps)

    # Re-run passing original transcript.jsonl path (simulating live hook cutover)
    analysis_v2 = ingest.analyze_transcript(
        tx, cid=cid, conversations_dir=empty_convs
    )
    diff_v2 = ingest.sync_to_sqlite(
        cid,
        analysis_v2["latest_model"],
        analysis_v2,
        attach_profile=False,
        db_path=db_path,
        conversations_dir=empty_convs,
    )
    assert diff_v2 is not None
    assert diff_v2.compaction_detected is False
    assert diff_v2.pruned_tokens == 0

    conn = get_db_connection(db_path)
    try:
        conv_row = conn.execute(
            "SELECT compaction_count, pruned_tokens FROM conversations WHERE id = ?",
            (cid,),
        ).fetchone()
        assert conv_row["compaction_count"] == 0
        assert conv_row["pruned_tokens"] == 0

        # Interior step 2 must have been rewritten with untruncated est_tokens (> 4000)
        step2_v2 = conn.execute(
            "SELECT est_tokens FROM steps WHERE conversation_id = ? AND step_index = 2",
            (cid,),
        ).fetchone()
        assert step2_v2 is not None
        assert step2_v2["est_tokens"] > 4000

        # Large tool_result content must be capped in transcript_blocks
        tr_row = conn.execute(
            "SELECT content FROM transcript_blocks WHERE conversation_id = ? AND step_index = 2 AND block_type = 'tool_result'",
            (cid,),
        ).fetchone()
        assert tr_row is not None
        assert len(tr_row["content"]) <= 8300
        assert "<truncated " in tr_row["content"]

        # tool_use JSON remains valid and uncapped
        tu_row = conn.execute(
            "SELECT content FROM transcript_blocks WHERE conversation_id = ? AND step_index = 1 AND block_type = 'tool_use'",
            (cid,),
        ).fetchone()
        assert tu_row is not None
        parsed_tu = json.loads(tu_row["content"].strip())
        assert parsed_tu == {"Path": "/tmp/large.py", "StartLine": 1}
    finally:
        conn.close()
