"""
Tests for Ingestion Hook, Ephemeral Indicator, Artifact Reports & Backfill Parity
---------------------------------------------------------------------------------
Covers:
1. Indicator line formatting with live quota, cached quota, quota fallback, turn %, and 5h limit.
2. Clean markdown artifact reports with Subscription & Quota Impact section and zero emojis.
3. Historical backfill script execution and quota_state initialization.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
import sqlite3
from unittest.mock import MagicMock, patch

import pytest
from context_monitor.db import get_db_connection, init_db, upsert_quota_state
from scripts.backfill_analytics import run_backfill
from scripts.ingest import (
    _extract_bucket_view,
    analyze_transcript,
    format_ephemeral_status,
    generate_artifact_report,
    generate_context_usage_report,
    main,
    sync_to_sqlite,
)


def test_format_ephemeral_status_live_quota():
    """Verifies indicator line formatting with active live quota metrics."""
    quota_metrics = {
        "weekly_pct": 0.31,
        "five_hour_pct": 0.88,
        "weekly_remaining_pct": 93.5,
        "five_hour_remaining_pct": 95.9,
        "weekly_reset_countdown": "6d 8h",
        "five_hour_reset_countdown": "4h 19m",
    }
    msg = format_ephemeral_status(
        active_pct=14.9,
        active_tokens=148800,
        active_max=1000000,
        added_tok=3400,
        turn_cost=2.09,
        quota_metrics=quota_metrics,
    )
    assert "Context: 14.9% (148.8k / 1.00M tokens) · +3.4k tok this turn" in msg
    assert "Session: 0.31% wk ($2.09)" in msg
    assert "Quota: 93.5% wk (6d 8h)" in msg
    # 5h remaining is 95.9% (>= 25%), so 5h limit is not appended
    assert "5h Limit" not in msg


def test_format_ephemeral_status_cached_quota():
    """Verifies indicator line formatting when using cached quota values from SQLite."""
    quota_metrics = {
        "session_weekly_pct": 0.45,
        "five_hour_pct": 1.2,
        "weekly_remaining_pct": 88.2,
        "five_hour_remaining_pct": 74.0,
        "weekly_reset_countdown": "5d 2h",
        "five_hour_reset_countdown": "3h 10m",
    }
    msg = format_ephemeral_status(
        active_pct=25.0,
        active_tokens=250000,
        active_max=1000000,
        added_tok=0,
        turn_cost=3.02,
        quota_metrics=quota_metrics,
    )
    assert "Context: 25.0% (250.0k / 1.00M tokens)" in msg
    assert "Session: 0.45% wk ($3.02)" in msg
    assert "Quota: 88.2% wk (5d 2h)" in msg


def test_format_ephemeral_status_quota_fallback():
    """Verifies graceful fallback to Session Value: $X.XX when quota is unavailable."""
    # When quota_metrics is None
    msg_none = format_ephemeral_status(
        active_pct=10.0,
        active_tokens=100000,
        active_max=1000000,
        added_tok=1500,
        turn_cost=1.50,
        quota_metrics=None,
    )
    assert (
        "Context: 10.0% (100.0k / 1.00M tokens) · +1.5k tok this turn · Session Value: $1.50"
        == msg_none
    )

    # When quota_metrics is empty
    msg_empty = format_ephemeral_status(
        active_pct=10.0,
        active_tokens=100000,
        active_max=1000000,
        added_tok=0,
        turn_cost=1.50,
        quota_metrics={},
    )
    assert "Context: 10.0% (100.0k / 1.00M tokens) · Session Value: $1.50" == msg_empty

    # When quota_metrics lacks reset time / countdown (offline / uncalibrated fallback)
    msg_offline = format_ephemeral_status(
        active_pct=5.0,
        active_tokens=50000,
        active_max=1000000,
        added_tok=0,
        turn_cost=0.50,
        quota_metrics={
            "weekly_remaining_pct": 100.0,
            "weekly_reset_countdown": "",
            "weekly_reset_time": "",
        },
    )
    assert "Context: 5.0% (50.0k / 1.00M tokens) · Session Value: $0.50" == msg_offline


def test_format_ephemeral_status_with_turn_percentage():
    """Verifies optional turn % is rendered when turn_wk_pct is provided."""
    quota_metrics = {
        "session_weekly_pct": 0.50,
        "weekly_remaining_pct": 92.0,
        "weekly_reset_countdown": "6d 0h",
    }
    msg = format_ephemeral_status(
        active_pct=12.0,
        active_tokens=120000,
        active_max=1000000,
        added_tok=800,
        turn_cost=3.36,
        quota_metrics=quota_metrics,
        turn_wk_pct=0.08,
    )
    assert "Session: 0.50% wk ($3.36)" in msg
    assert "+0.08% turn" in msg
    assert "Quota: 92.0% wk (6d 0h)" in msg


def test_format_ephemeral_status_5h_limit_warning():
    """Verifies that 5-hour limit warning is appended when remaining fraction drops below 25%."""
    quota_metrics = {
        "session_weekly_pct": 0.31,
        "weekly_remaining_pct": 93.5,
        "five_hour_remaining_pct": 24.1,
        "weekly_reset_countdown": "6d 8h",
        "five_hour_reset_countdown": "1h 12m",
    }
    msg = format_ephemeral_status(
        active_pct=14.9,
        active_tokens=148800,
        active_max=1000000,
        added_tok=3400,
        turn_cost=2.09,
        quota_metrics=quota_metrics,
    )
    assert "Quota: 93.5% wk (6d 8h)" in msg
    assert "5h Limit: 24.1% (1h 12m)" in msg


def test_format_ephemeral_status_compaction_and_warning():
    """Verifies compaction detected and capacity warning messages take precedence."""
    diff_res = MagicMock()
    diff_res.compaction_detected = True
    diff_res.pruned_step_indices = [2, 3, 4]
    diff_res.removed_tokens = 5000
    diff_res.removed = [1, 2, 3]

    msg_comp = format_ephemeral_status(
        active_pct=40.0,
        active_tokens=400000,
        active_max=1000000,
        diff_res=diff_res,
    )
    assert "Context Compaction Detected: Pruned steps #2–#4" in msg_comp

    msg_warn = format_ephemeral_status(
        active_pct=85.0,
        active_tokens=850000,
        active_max=1000000,
    )
    assert "Context Warning: Window at 85.0% capacity" in msg_warn


def test_format_ephemeral_status_replaces_session_with_fleet_when_subagents_present():
    quota_metrics = {
        "weekly_remaining_pct": 75.0,
        "weekly_reset_countdown": "4d 2h",
        "session_weekly_pct": 0.25,
    }
    msg = format_ephemeral_status(
        active_pct=15.0,
        active_tokens=150_000,
        active_max=1_000_000,
        added_tok=2_500,
        turn_cost=0.10,
        session_cost=1.68,
        quota_metrics=quota_metrics,
        fleet_cost=5.38,
        fleet_wk_pct=0.80,
        fleet_agent_count=4,
    )
    assert "Fleet (4): 0.80% wk ($5.38)" in msg
    assert "Session:" not in msg


def test_format_ephemeral_status_fleet_fallback_no_quota():
    msg = format_ephemeral_status(
        active_pct=10.0,
        active_tokens=100_000,
        active_max=1_000_000,
        added_tok=0,
        turn_cost=1.00,
        session_cost=1.00,
        quota_metrics=None,
        fleet_cost=3.50,
        fleet_agent_count=3,
    )
    assert "Fleet (3) Value: $3.50" in msg
    assert "Session Value:" not in msg


def test_format_ephemeral_status_single_agent_retains_session_prefix():
    quota_metrics = {
        "weekly_remaining_pct": 75.0,
        "weekly_reset_countdown": "4d 2h",
        "session_weekly_pct": 0.25,
    }
    msg = format_ephemeral_status(
        active_pct=15.0,
        active_tokens=150_000,
        active_max=1_000_000,
        added_tok=0,
        turn_cost=0.10,
        session_cost=1.68,
        quota_metrics=quota_metrics,
        fleet_cost=1.68,
        fleet_agent_count=1,
    )
    assert "Session: 0.25% wk ($1.68)" in msg
    assert "Fleet (" not in msg


def test_format_ephemeral_status_subagents_without_fleet_cost_retains_session_prefix():
    quota_metrics = {
        "weekly_remaining_pct": 75.0,
        "weekly_reset_countdown": "4d 2h",
        "session_weekly_pct": 0.25,
    }
    msg = format_ephemeral_status(
        active_pct=15.0,
        active_tokens=150_000,
        active_max=1_000_000,
        added_tok=0,
        turn_cost=0.10,
        session_cost=1.68,
        quota_metrics=quota_metrics,
        fleet_cost=None,
        fleet_agent_count=4,
    )
    assert "Session: 0.25% wk ($1.68)" in msg
    assert "Fleet (" not in msg


def test_artifact_report_subscription_and_quota_section_no_emojis(tmp_path: Path):
    """Verifies artifact markdown report includes Subscription & Quota Impact without emojis."""
    analysis = {
        "title": "Test Session",
        "start_time": "2026-10-14T10:00:00Z",
        "end_time": "2026-10-14T10:30:00Z",
        "duration_seconds": 1800,
        "total_chars": 50000,
        "total_tokens": 12000,
        "active_context_tokens": 12000,
        "billed_cost": 2.09,
        "billed_input_tokens": 8000,
        "billed_output_tokens": 4000,
        "latest_model": "Gemini 3.8 Flash (High)",
        "latest_max_tokens": 1000000,
        "category_stats": {"Code Action: Edits": 30000, "System Instructions": 20000},
        "steps": [
            {
                "step_index": 1,
                "created_at": "2026-10-14T10:00:00Z",
                "source": "AI",
                "step_type": "PLANNER_RESPONSE",
                "category": "Code Action: Edits",
                "activity": "Editing code",
                "tool_or_source": "replace_file_content",
                "characters": 30000,
                "est_tokens": 8000,
                "detail": "Fixing bug",
                "billed_cost": 2.09,
            }
        ],
        "quota_state": {
            "gemini-weekly": {
                "bucket_id": "gemini-weekly",
                "group_name": "Gemini Models",
                "remaining_fraction": 0.9348,
                "reset_time": "2026-10-21T02:27:22Z",
                "calibrated_capacity": 672.0,
            },
            "gemini-5h": {
                "bucket_id": "gemini-5h",
                "group_name": "Gemini Models",
                "remaining_fraction": 0.9591,
                "reset_time": "2026-10-14T14:00:00Z",
                "calibrated_capacity": 236.7,
            },
            "3p-weekly": {
                "bucket_id": "3p-weekly",
                "group_name": "Claude and GPT models",
                "remaining_fraction": 1.0,
                "reset_time": "2026-10-21T02:27:22Z",
                "calibrated_capacity": 200.0,
            },
            "3p-5h": {
                "bucket_id": "3p-5h",
                "group_name": "Claude and GPT models",
                "remaining_fraction": 1.0,
                "reset_time": "2026-10-14T14:00:00Z",
                "calibrated_capacity": 70.0,
            },
        },
    }

    report_md = generate_context_usage_report(
        cid="test-conv-quota",
        model_name="Gemini 3.8 Flash (High)",
        max_tokens=1000000,
        analysis=analysis,
        artifact_dir=tmp_path,
    )

    # 1. Check required section header and items
    assert "## Subscription & Quota Impact" in report_md
    assert "- Turn Cost: `$2.09` (`0.31%` of weekly quota)" in report_md
    assert "- Session Cost: `$2.09` (`0.31%` of weekly quota)" in report_md
    assert "- Subscription Quota Status:" in report_md
    assert "- Gemini Weekly: `93.5%` remaining (" in report_md
    assert "calibrated capacity `$672.00`)" in report_md
    assert "- Gemini 5-Hour: `95.9%` remaining (" in report_md
    assert "- Claude & GPT Weekly: `100.0%` remaining (" in report_md
    assert "- Claude & GPT 5-Hour: `100.0%` remaining (" in report_md

    # 2. Check alias generate_artifact_report works identically
    assert generate_artifact_report is generate_context_usage_report
    report_file = tmp_path / "context_usage.md"
    assert report_file.exists()
    assert report_file.read_text(encoding="utf-8") == report_md

    # 3. Core Invariant: Clean markdown - zero decorative emojis in the markdown report
    # Common emoji Unicode blocks: Emoticons, Symbols, Pictographs, Transport, Misc
    emoji_pattern = re.compile(
        r"[\U0001F600-\U0001F64F"  # Emoticons
        r"\U0001F300-\U0001F5FF"  # Misc Symbols and Pictographs
        r"\U0001F680-\U0001F6FF"  # Transport and Map
        r"\U0001F1E0-\U0001F1FF"  # Flags
        r"\U00002702-\U000027B0"  # Dingbats
        r"\U000024C2-\U0001F251"
        r"\U0001F900-\U0001F9FF"  # Supplemental Symbols
        r"\U0001FA00-\U0001FA6F"  # Chess Symbols
        r"\U0001FA70-\U0001FAFF"  # Symbols and Pictographs Extended-A
        r"]+",
        flags=re.UNICODE,
    )
    emoji_matches = emoji_pattern.findall(report_md)
    assert emoji_matches == [], f"Found emojis in markdown report: {emoji_matches}"


def test_backfill_analytics_runs_cleanly(tmp_path: Path):
    """Verifies that run_backfill initializes quota_state and runs cleanly without errors."""
    test_db = tmp_path / "backfill_test.db"
    test_brain = tmp_path / "brain"
    test_conv = test_brain / "test-cid-backfill"
    test_conv.mkdir(parents=True)

    # Write a minimal transcript.jsonl
    transcript_file = test_conv / "transcript.jsonl"
    steps = [
        {"step_index": 0, "type": "USER_INPUT", "content": "Hello", "est_tokens": 10},
        {
            "step_index": 1,
            "type": "PLANNER_RESPONSE",
            "content": "Hi there! Let's code.",
            "est_tokens": 20,
            "characters": 25,
            "created_at": "2026-10-14T10:00:00Z",
        },
    ]
    with open(transcript_file, "w", encoding="utf-8") as f:
        f.writelines(json.dumps(s) + "\n" for s in steps)

    # Run backfill targeted at test_brain and test_db
    run_backfill(brain_dir=test_brain, db_path=test_db)

    # Verify database has conversations, steps, and initialized quota_state table
    with get_db_connection(test_db) as conn:
        c_count = conn.execute("SELECT count(*) FROM conversations").fetchone()[0]
        assert c_count == 1
        s_count = conn.execute("SELECT count(*) FROM steps").fetchone()[0]
        assert s_count == 2

        # Check quota_state table exists and has rows
        quota_rows = conn.execute(
            "SELECT bucket_id, calibrated_capacity FROM quota_state"
        ).fetchall()
        b_ids = [r["bucket_id"] for r in quota_rows]
        assert "gemini-weekly" in b_ids
        assert "gemini-5h" in b_ids
        assert "3p-weekly" in b_ids
        assert "3p-5h" in b_ids


def test_sync_to_sqlite_attaches_quota_state(tmp_path: Path):
    """Verifies sync_to_sqlite populates analysis['quota_state']."""
    test_db = tmp_path / "sync_quota_test.db"
    init_db(test_db)

    import scripts.ingest as ingest_mod

    orig_db = ingest_mod.DEFAULT_DB_PATH
    try:
        ingest_mod.DEFAULT_DB_PATH = test_db
        analysis = {
            "title": "Sync Quota Test",
            "start_time": "2026-10-14T10:00:00Z",
            "end_time": "2026-10-14T10:05:00Z",
            "duration_seconds": 300,
            "total_chars": 1000,
            "total_tokens": 250,
            "active_context_tokens": 250,
            "billed_cost": 0.50,
            "billed_input_tokens": 200,
            "billed_output_tokens": 50,
            "latest_model": "Gemini 3.8 Flash (High)",
            "category_stats": {},
            "steps": [
                {
                    "step_index": 1,
                    "created_at": "2026-10-14T10:00:00Z",
                    "source": "AI",
                    "step_type": "PLANNER_RESPONSE",
                    "category": "Code Action: Edits",
                    "activity": "Editing code",
                    "tool_or_source": "replace_file_content",
                    "characters": 1000,
                    "est_tokens": 250,
                    "detail": "Test",
                    "billed_cost": 0.50,
                    "billed_input_tokens": 200,
                    "billed_output_tokens": 50,
                }
            ],
            "tool_executions": [],
            "parsed_blocks": [],
        }
        sync_to_sqlite("conv-sync-quota", "Gemini 3.8 Flash (High)", analysis)
        assert "quota_state" in analysis
        assert analysis["quota_state"] is not None
        assert "gemini-weekly" in analysis["quota_state"]
        assert "activity_profile" in analysis
        assert analysis["activity_profile"] is not None
        assert "matrix" in analysis["activity_profile"]
    finally:
        ingest_mod.DEFAULT_DB_PATH = orig_db


def test_sync_to_sqlite_commits_with_warm_quota_cache(tmp_path: Path):
    """Verifies sync_to_sqlite commits conversation and step records even when quota cache is warm."""
    from datetime import datetime, timezone

    test_db = tmp_path / "sync_warm_quota_test.db"
    init_db(test_db)

    now_iso = datetime.now(timezone.utc).isoformat()
    warm_rows = [
        {
            "bucket_id": "gemini-weekly",
            "group_name": "Gemini Models",
            "window": "weekly",
            "remaining_fraction": 0.89,
            "reset_time": "2026-10-21T00:00:00Z",
            "calibrated_capacity": 672.0,
            "fetched_at": now_iso,
        },
        {
            "bucket_id": "gemini-5h",
            "group_name": "Gemini Models",
            "window": "5h",
            "remaining_fraction": 0.78,
            "reset_time": "2026-10-15T00:00:00Z",
            "calibrated_capacity": 236.7,
            "fetched_at": now_iso,
        },
    ]
    with get_db_connection(test_db) as conn:
        upsert_quota_state(conn, warm_rows)

    import scripts.ingest as ingest_mod

    orig_db = ingest_mod.DEFAULT_DB_PATH
    try:
        ingest_mod.DEFAULT_DB_PATH = test_db
        analysis = {
            "title": "Warm Cache Commit Test",
            "start_time": now_iso,
            "end_time": now_iso,
            "duration_seconds": 120,
            "total_chars": 2000,
            "total_tokens": 500,
            "active_context_tokens": 500,
            "billed_cost": 0.15,
            "billed_input_tokens": 400,
            "billed_output_tokens": 100,
            "latest_model": "Gemini 3.8 Flash (High)",
            "category_stats": {"User Requests": 500},
            "steps": [
                {
                    "step_index": 0,
                    "created_at": now_iso,
                    "source": "USER_EXPLICIT",
                    "step_type": "USER_INPUT",
                    "category": "User Requests",
                    "activity": "User Prompt",
                    "tool_or_source": "User",
                    "characters": 500,
                    "est_tokens": 125,
                    "detail": "Test prompt",
                    "billed_cost": 0.0,
                    "billed_input_tokens": 0,
                    "billed_output_tokens": 0,
                }
            ],
            "tool_executions": [],
            "parsed_blocks": [],
        }
        sync_to_sqlite("conv-warm-cache-1", "Gemini 3.8 Flash (High)", analysis)

        with get_db_connection(test_db) as verify_conn:
            conv_row = verify_conn.execute(
                "SELECT * FROM conversations WHERE id = 'conv-warm-cache-1'"
            ).fetchone()
            assert conv_row is not None, "Conversation row was rolled back!"
            assert conv_row["title"] == "Warm Cache Commit Test"
            assert conv_row["total_tokens"] == 500

            step_row = verify_conn.execute(
                "SELECT * FROM steps WHERE conversation_id = 'conv-warm-cache-1'"
            ).fetchone()
            assert step_row is not None, "Step row was rolled back!"
            assert step_row["step_index"] == 0
    finally:
        ingest_mod.DEFAULT_DB_PATH = orig_db


def test_ingest_main_e2e_json_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
):
    """Verifies main() reads JSON from stdin, runs silently, and outputs valid ephemeralMessage JSON."""
    test_db = tmp_path / "main_e2e.db"
    init_db(test_db)
    monkeypatch.setattr("scripts.ingest.DEFAULT_DB_PATH", test_db)

    transcript_file = tmp_path / "transcript.jsonl"
    steps = [
        {"step_index": 0, "type": "USER_INPUT", "content": "How's the weather?"},
        {
            "step_index": 1,
            "type": "PLANNER_RESPONSE",
            "content": "Sunny and 72 degrees.",
            "characters": 25,
            "est_tokens": 10,
        },
    ]
    with open(transcript_file, "w", encoding="utf-8") as f:
        f.writelines(json.dumps(s) + "\n" for s in steps)

    input_payload = json.dumps(
        {
            "conversationId": "test-e2e-main",
            "transcriptPath": str(transcript_file),
        }
    )

    monkeypatch.setattr("sys.stdin", MagicMock(read=lambda: input_payload))
    with patch(
        "json.load",
        return_value={
            "conversationId": "test-e2e-main",
            "transcriptPath": str(transcript_file),
        },
    ):
        main()

    captured = capsys.readouterr()
    out = json.loads(captured.out.strip())
    assert "injectSteps" in out
    assert len(out["injectSteps"]) == 1
    assert "ephemeralMessage" in out["injectSteps"][0]
    msg = out["injectSteps"][0]["ephemeralMessage"]
    assert "Context:" in msg
    assert "Quota:" in msg or "Session Value:" in msg


def test_format_ephemeral_status_with_session_cost_kwarg():
    """Verifies that format_ephemeral_status accepts session_cost as a keyword argument."""
    msg = format_ephemeral_status(
        active_pct=20.0,
        active_tokens=200000,
        active_max=1000000,
        session_cost=4.50,
        quota_metrics={
            "session_weekly_pct": 0.67,
            "weekly_remaining_pct": 90.0,
            "weekly_reset_countdown": "5d 0h",
        },
    )
    assert "Session: 0.67% wk ($4.50)" in msg
    assert "Quota: 90.0% wk (5d 0h)" in msg


def test_format_ephemeral_status_computes_countdown_from_reset_time_if_missing():
    """Verifies countdown computation for active reset times and stale fallback for expired reset times."""
    now = datetime.now(timezone.utc)
    qm = {
        "weekly_remaining_pct": 91.5,
        "weekly_reset_time": (now + timedelta(days=5)).isoformat(),
        "five_hour_remaining_pct": 20.0,
        "five_hour_reset_time": (now + timedelta(hours=3)).isoformat(),
    }
    msg = format_ephemeral_status(
        active_pct=10.0,
        active_tokens=100000,
        active_max=1000000,
        quota_metrics=qm,
    )
    assert "Quota: 91.5% wk (" in msg
    assert "5h Limit: 20.0% (" in msg

    # Expired reset_time must not display stale '88.0% wk (0m)'; falls back to Session Value
    qm_expired = {
        "weekly_remaining_pct": 88.0,
        "weekly_reset_time": (now - timedelta(hours=2)).isoformat(),
        "weekly_reset_countdown": "0m",
        "weekly_is_expired": True,
    }
    msg_expired = format_ephemeral_status(
        active_pct=10.0,
        active_tokens=100000,
        active_max=1000000,
        turn_cost=1.25,
        quota_metrics=qm_expired,
    )
    assert "Quota:" not in msg_expired
    assert "(0m)" not in msg_expired
    assert "Session Value: $1.25" in msg_expired


def test_generate_context_usage_report_plain_list_and_camelcase_buckets():
    """Verifies artifact report correctly processes plain list quota_state and camelCase ConnectRPC keys."""
    analysis = {
        "title": "Plain List Test",
        "start_time": "2026-10-14T10:00:00Z",
        "end_time": "2026-10-14T10:15:00Z",
        "duration_seconds": 900,
        "total_chars": 20000,
        "total_tokens": 5000,
        "active_context_tokens": 5000,
        "billed_cost": 1.50,
        "billed_input_tokens": 4000,
        "billed_output_tokens": 1000,
        "latest_model": "Gemini 3.8 Flash (High)",
        "latest_max_tokens": 1000000,
        "category_stats": {"AI Generation": 20000},
        "steps": [
            {
                "step_index": 1,
                "created_at": "2026-10-14T10:00:00Z",
                "source": "AI",
                "step_type": "PLANNER_RESPONSE",
                "category": "AI Generation",
                "activity": "Response",
                "tool_or_source": "Model",
                "characters": 20000,
                "est_tokens": 5000,
                "detail": "Test",
                "billed_cost": 1.50,
            }
        ],
        "quota_state": [
            {
                "bucketId": "gemini-weekly",
                "remainingFraction": 0.85,
                "resetTime": "2026-10-21T02:27:22Z",
                "calibratedCapacity": 672.0,
            },
            {
                "bucketId": "gemini-5h",
                "remainingFraction": 0.90,
                "resetTime": "2026-10-14T14:00:00Z",
                "calibratedCapacity": 236.7,
            },
            {
                "bucketId": "3p-weekly",
                "remainingFraction": 1.0,
                "resetTime": "2026-10-21T02:27:22Z",
                "calibratedCapacity": 200.0,
            },
            {
                "bucketId": "3p-5h",
                "remainingFraction": 1.0,
                "resetTime": "2026-10-14T14:00:00Z",
                "calibratedCapacity": 70.0,
            },
        ],
    }

    report_md = generate_context_usage_report(
        cid="cid-plain-list",
        model_name="Gemini 3.8 Flash (High)",
        max_tokens=1000000,
        analysis=analysis,
    )
    assert len(report_md) > 0
    assert "## Subscription & Quota Impact" in report_md
    assert "- Gemini Weekly: `85.0%` remaining (" in report_md
    assert "- Gemini 5-Hour: `90.0%` remaining (" in report_md


def test_generate_context_usage_report_multi_step_tool_reversed_cost():
    """Verifies that when the last step is a tool call (cost=0), latest_step_cost finds the preceding planner response."""
    analysis = {
        "title": "Multi-Step Tool Test",
        "total_chars": 15000,
        "total_tokens": 3000,
        "active_context_tokens": 3000,
        "billed_cost": 2.50,
        "latest_model": "Gemini 3.8 Flash (High)",
        "latest_max_tokens": 1000000,
        "steps": [
            {
                "step_index": 1,
                "created_at": "2026-10-14T10:00:00Z",
                "source": "AI",
                "step_type": "PLANNER_RESPONSE",
                "category": "AI Generation",
                "activity": "Response",
                "tool_or_source": "Model",
                "characters": 10000,
                "est_tokens": 2500,
                "detail": "Executing tool",
                "billed_cost": 2.50,
            },
            {
                "step_index": 2,
                "created_at": "2026-10-14T10:00:05Z",
                "source": "TOOL",
                "step_type": "TOOL_OUTPUT",
                "category": "Tool Output",
                "activity": "Tool Result",
                "tool_or_source": "run_command",
                "characters": 5000,
                "est_tokens": 500,
                "detail": "Tool executed",
                "billed_cost": 0.0,
            },
        ],
        "quota_state": {
            "gemini-weekly": {
                "bucket_id": "gemini-weekly",
                "remaining_fraction": 0.90,
                "reset_time": "2026-10-21T00:00:00Z",
                "calibrated_capacity": 672.0,
            }
        },
    }

    report_md = generate_context_usage_report(
        cid="cid-multi-step",
        model_name="Gemini 3.8 Flash (High)",
        max_tokens=1000000,
        analysis=analysis,
    )
    # Turn Cost should reflect the $2.50 planner response, NOT $0.00 from step 2
    assert "- Turn Cost: `$2.50` (`0.37%` of weekly quota)" in report_md


def test_extract_bucket_view_helper():
    """Verifies _extract_bucket_view parses snake_case, camelCase, expired resets, and fallbacks."""
    now = datetime.now(timezone.utc)
    future_reset = (now + timedelta(days=5)).isoformat()
    past_reset = (now - timedelta(hours=2)).isoformat()

    buckets = {
        "gemini-weekly": {
            "calibrated_capacity": 672.0,
            "remaining_fraction": 0.85,
            "reset_time": future_reset,
        },
        "3p-weekly": {
            "calibratedCapacity": 250.0,
            "remainingFraction": 0.90,
            "resetTime": past_reset,
        },
    }

    v_gem = _extract_bucket_view(buckets, "gemini-weekly", 672.0)
    assert v_gem["capacity"] == 672.0
    assert v_gem["remaining_pct"] == 85.0
    assert v_gem["is_expired"] is False
    assert "to reset" in v_gem["countdown_str"]

    v_3p = _extract_bucket_view(buckets, "3p-weekly", 200.0)
    assert v_3p["capacity"] == 250.0
    assert v_3p["remaining_pct"] == 90.0
    assert v_3p["is_expired"] is True
    assert v_3p["countdown_str"] == "stale (expired)"

    v_fallback = _extract_bucket_view(buckets, "nonexistent", 100.0)
    assert v_fallback["capacity"] == 100.0
    assert v_fallback["remaining_pct"] == 100.0
    assert v_fallback["countdown_str"] == "no reset scheduled"

    # Test None input robustness
    v_none = _extract_bucket_view(None, "gemini-weekly", 672.0)
    assert v_none["capacity"] == 672.0
    assert v_none["remaining_pct"] == 100.0
    assert v_none["countdown_str"] == "no reset scheduled"

    # Test list input robustness (snake_case and camelCase)
    list_buckets = [
        {
            "bucket_id": "gemini-weekly",
            "calibrated_capacity": 600.0,
            "remaining_fraction": 0.80,
            "reset_time": "2026-10-21T02:27:22Z",
        },
        {
            "bucketId": "3p-weekly",
            "calibratedCapacity": 180.0,
            "remainingFraction": 0.75,
            "resetTime": "2026-10-21T02:27:22Z",
        },
    ]
    v_list_gem = _extract_bucket_view(list_buckets, "gemini-weekly")
    assert v_list_gem["capacity"] == 600.0
    assert v_list_gem["remaining_pct"] == 80.0

    v_list_3p = _extract_bucket_view(list_buckets, "3p-weekly")
    assert v_list_3p["capacity"] == 180.0
    assert v_list_3p["remaining_pct"] == 75.0


def test_generate_context_usage_report_top_steps_and_fleet_weekly_quota_columns(
    tmp_path: Path,
):
    """Verifies % Wk Quota columns in both Top Context Consumers and Delegated Swarm Fleet tables."""
    db_file = tmp_path / "analytics.db"
    init_db(db_file)
    with get_db_connection(db_file) as conn:
        conn.execute(
            """
            INSERT INTO conversations (id, title, model_name, created_at, total_steps, total_tokens, billed_cost)
            VALUES ('parent-100', 'Parent Task', 'Gemini 3.8 Flash (High)', '2026-10-14T10:00:00Z', 10, 50000, 6.72)
            """
        )
        conn.execute(
            """
            INSERT INTO conversations (id, title, model_name, created_at, parent_id, root_id, depth, subagent_role, total_steps, total_tokens, billed_cost)
            VALUES ('sub-101', 'Subagent 1', 'Gemini 3.8 Flash (High)', '2026-10-14T10:05:00Z', 'parent-100', 'parent-100', 1, 'worker', 5, 20000, 3.36)
            """
        )
        conn.commit()

    analysis = {
        "title": "Quota Table Test",
        "total_chars": 20000,
        "total_tokens": 5000,
        "active_context_tokens": 5000,
        "billed_cost": 6.72,
        "latest_model": "Gemini 3.8 Flash (High)",
        "latest_max_tokens": 1000000,
        "steps": [
            {
                "step_index": 1,
                "created_at": "2026-10-14T10:00:00Z",
                "source": "AI",
                "step_type": "PLANNER_RESPONSE",
                "category": "AI Generation",
                "activity": "Response",
                "tool_or_source": "Model",
                "characters": 15000,
                "est_tokens": 3000,
                "detail": "Large output step",
                "billed_cost": 6.72,
            },
        ],
        "quota_state": {
            "gemini-weekly": {
                "bucket_id": "gemini-weekly",
                "remaining_fraction": 0.90,
                "reset_time": "2026-10-21T00:00:00Z",
                "calibrated_capacity": 672.0,
            }
        },
    }

    with patch("scripts.ingest.DEFAULT_DB_PATH", db_file):
        report_md = generate_context_usage_report(
            cid="parent-100",
            model_name="Gemini 3.8 Flash (High)",
            max_tokens=1000000,
            analysis=analysis,
        )

    # 1. Top Context Consumers has % Wk Quota
    assert (
        "| Step # | Activity | Source / Tool | Est. Tokens | % Wk Quota | Detail |"
        in report_md
    )
    # $6.72 / $672.0 * 100 = 1.00%
    assert "| #1 | Response | Model | ~3.0k | 1.00% | Large output step |" in report_md

    # 2. Delegated Swarm Fleet has % Wk Quota
    assert (
        "| Sub-Agent | Role | Tier | Steps | Tokens | Cost | % Wk Quota |" in report_md
    )
    # Subagent cost: $3.36 / $672.0 * 100 = 0.50%
    assert (
        "| [Subagent 1](conversation://sub-101) | worker | Tier 1 | 5 | ~20.0k | $3.36 | 0.50% |"
        in report_md
    )


def test_generate_context_usage_report_resolves_and_caches_activity_profile(
    tmp_path: Path,
):
    from datetime import datetime, timezone

    db_file = tmp_path / "test_ingest_profile.db"
    init_db(db_file)
    conn = get_db_connection(db_file)
    conn.execute(
        "INSERT INTO conversations (id, title, model_name) VALUES ('c1', 'T1', 'Gemini 3.8 Flash')"
    )
    for i in range(60):
        conn.execute(
            "INSERT INTO steps (conversation_id, step_index, created_at, step_type, billed_cost) VALUES ('c1', ?, '2026-10-14T14:00:00Z', 'USER_MESSAGE', 0.1)",
            (i + 1,),
        )
    upsert_quota_state(
        conn,
        [
            {
                "bucket_id": "gemini-weekly",
                "group_name": "Gemini Models",
                "window": "weekly",
                "remaining_fraction": 0.85,
                "reset_time": "2026-10-20T14:00:00Z",
                "calibrated_capacity": 672.0,
                "fetched_at": datetime.now(timezone.utc).isoformat(),
            }
        ],
    )
    conn.commit()
    conn.close()

    analysis = {
        "steps": [{"billed_cost": 0.5}],
        "category_stats": {"tool_result": 500},
        "total_chars": 500,
        "billed_cost": 0.5,
    }

    with patch("scripts.ingest.DEFAULT_DB_PATH", db_file):
        report_md = generate_context_usage_report(
            cid="c1",
            model_name="Gemini 3.8 Flash (High)",
            max_tokens=1000000,
            analysis=analysis,
        )
        assert "quota_state" in analysis
        assert "activity_profile" in analysis
        assert analysis["activity_profile"]["total_steps"] == 60
        assert "## Subscription & Quota Impact" in report_md


def test_analyze_transcript_excludes_mcp_tool_schemas_by_default(tmp_path: Path):
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text(
        '{"step_index": 1, "type": "USER_INPUT", "content": "Hello"}\n'
        '{"step_index": 2, "type": "PLANNER_RESPONSE", "content": "Hi"}\n',
        encoding="utf-8",
    )
    res = analyze_transcript(transcript)
    assert all(b.kind.value != "tools" for b in res["parsed_blocks"])


def test_analyze_transcript_single_pass_model_detection(tmp_path: Path):
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text(
        '{"step_index": 1, "type": "SYSTEM", "content": "Init"}\n'
        '{"step_index": 2, "type": "USER_INPUT", "content": "The user changed setting Model Selection from None to Gemini 2.5 Flash."}\n'
        '{"step_index": 3, "type": "PLANNER_RESPONSE", "content": "Done"}\n',
        encoding="utf-8",
    )
    res = analyze_transcript(transcript)
    assert res["latest_model"] == "Gemini 2.5 Flash"
    assert res["models_used"] == ["Gemini 2.5 Flash"]
    assert res["steps"][0]["model_name"] == "Gemini 2.5 Flash"


def test_sync_to_sqlite_incremental_append_and_compaction_fallback(tmp_path: Path):
    db_file = tmp_path / "test_incremental.db"
    init_db(db_file)
    cid = "test-conv-inc"

    # Step 1: Initial sync with 2 steps
    t1 = tmp_path / "t1.jsonl"
    t1.write_text(
        '{"step_index": 1, "type": "USER_INPUT", "content": "Turn 1", "created_at": "2026-10-20T10:00:00Z"}\n'
        '{"step_index": 2, "type": "PLANNER_RESPONSE", "content": "Resp 1", "created_at": "2026-10-20T10:00:05Z"}\n',
        encoding="utf-8",
    )
    res1 = analyze_transcript(t1)
    with patch("scripts.ingest.DEFAULT_DB_PATH", db_file):
        diff1 = sync_to_sqlite(cid, "Gemini Flash", res1)
        assert diff1 is not None
        assert not diff1.compaction_detected

        conn = get_db_connection(db_file)
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM steps WHERE conversation_id = ?", (cid,)
            ).fetchone()[0]
            == 2
        )
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM transcript_blocks WHERE conversation_id = ?",
                (cid,),
            ).fetchone()[0]
            > 0
        )
        conn.close()

        # Step 2: Incremental append (add step 3)
        t2 = tmp_path / "t2.jsonl"
        t2.write_text(
            '{"step_index": 1, "type": "USER_INPUT", "content": "Turn 1", "created_at": "2026-10-20T10:00:00Z"}\n'
            '{"step_index": 2, "type": "PLANNER_RESPONSE", "content": "Resp 1", "created_at": "2026-10-20T10:00:05Z"}\n'
            '{"step_index": 3, "type": "USER_INPUT", "content": "Turn 2", "created_at": "2026-10-20T10:01:00Z"}\n',
            encoding="utf-8",
        )
        res2 = analyze_transcript(t2)
        diff2 = sync_to_sqlite(cid, "Gemini Flash", res2)
        assert diff2 is not None
        assert not diff2.compaction_detected
        assert len(diff2.added) > 0

        conn = get_db_connection(db_file)
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM steps WHERE conversation_id = ?", (cid,)
            ).fetchone()[0]
            == 3
        )
        conv_row = conn.execute(
            "SELECT compaction_count, pruned_tokens, total_steps FROM conversations WHERE id = ?",
            (cid,),
        ).fetchone()
        assert conv_row["compaction_count"] == 0
        assert conv_row["total_steps"] == 3
        conn.close()

        # Step 3: Compaction occurs (turn 1 removed, replaced by checkpoint)
        t3 = tmp_path / "t3.jsonl"
        t3.write_text(
            '{"step_index": 2, "type": "CHECKPOINT", "content": "Summary of turn 1", "created_at": "2026-10-20T10:02:00Z"}\n'
            '{"step_index": 3, "type": "USER_INPUT", "content": "Turn 2", "created_at": "2026-10-20T10:02:05Z"}\n'
            '{"step_index": 4, "type": "PLANNER_RESPONSE", "content": "Resp 2", "created_at": "2026-10-20T10:02:10Z"}\n',
            encoding="utf-8",
        )
        res3 = analyze_transcript(t3)
        diff3 = sync_to_sqlite(cid, "Gemini Flash", res3)
        assert diff3 is not None
        assert diff3.compaction_detected

        conn = get_db_connection(db_file)
        conv_row = conn.execute(
            "SELECT compaction_count, pruned_tokens, total_steps FROM conversations WHERE id = ?",
            (cid,),
        ).fetchone()
        assert conv_row["compaction_count"] == 1
        assert conv_row["pruned_tokens"] > 0
        db_steps = [
            r[0]
            for r in conn.execute(
                "SELECT step_index FROM steps WHERE conversation_id = ? ORDER BY step_index",
                (cid,),
            ).fetchall()
        ]
        assert db_steps == [2, 3, 4], f"Expected [2, 3, 4] but got {db_steps}"
        conn.close()


def test_sync_to_sqlite_incremental_append_with_ephemeral_steps(tmp_path: Path):
    """Verifies incremental append succeeds when prior turns contain steps without blocks."""
    db_file = tmp_path / "test_ephemeral_append.db"
    init_db(db_file)
    cid = "test-conv-eph"

    t1 = tmp_path / "t1.jsonl"
    t1.write_text(
        '{"step_index": 1, "type": "USER_INPUT", "content": "Turn 1", "created_at": "2026-10-20T10:00:00Z"}\n'
        '{"step_index": 2, "type": "PLANNER_RESPONSE", "content": "Resp 1", "created_at": "2026-10-20T10:00:05Z"}\n'
        '{"step_index": 3, "type": "EPHEMERAL_MESSAGE", "content": "Context: 10%", "created_at": "2026-10-20T10:00:06Z"}\n',
        encoding="utf-8",
    )
    res1 = analyze_transcript(t1)
    with patch("scripts.ingest.DEFAULT_DB_PATH", db_file):
        diff1 = sync_to_sqlite(cid, "Gemini Flash", res1)
        assert diff1 is not None

        # Turn 2: strictly append step 4
        t2 = tmp_path / "t2.jsonl"
        t2.write_text(
            '{"step_index": 1, "type": "USER_INPUT", "content": "Turn 1", "created_at": "2026-10-20T10:00:00Z"}\n'
            '{"step_index": 2, "type": "PLANNER_RESPONSE", "content": "Resp 1", "created_at": "2026-10-20T10:00:05Z"}\n'
            '{"step_index": 3, "type": "EPHEMERAL_MESSAGE", "content": "Context: 10%", "created_at": "2026-10-20T10:00:06Z"}\n'
            '{"step_index": 4, "type": "USER_INPUT", "content": "Turn 2", "created_at": "2026-10-20T10:01:00Z"}\n',
            encoding="utf-8",
        )
        res2 = analyze_transcript(t2)

        executed_deletes = []
        orig_conn = get_db_connection(db_file)

        def trace(stmt):
            if any(
                t in stmt
                for t in (
                    "DELETE FROM steps",
                    "DELETE FROM tool_executions",
                    "DELETE FROM transcript_blocks",
                )
            ):
                executed_deletes.append(stmt)

        orig_conn.set_trace_callback(trace)

        with patch("scripts.ingest.get_db_connection", return_value=orig_conn):
            diff2 = sync_to_sqlite(cid, "Gemini Flash", res2)

        assert diff2 is not None
        assert not diff2.compaction_detected
        assert len(executed_deletes) == 0, (
            f"Expected 0 DELETE statements on append, got {executed_deletes}"
        )


def test_analyze_transcript_project_detection_from_path_and_cmdline(tmp_path: Path):
    """Verifies that analyze_transcript extracts project from modern tool calls with Path or CommandLine."""
    # 1. Antigravity 2.0 read_file with Path
    t1 = tmp_path / "t_path.jsonl"
    t1.write_text(
        '{"step_index": 1, "type": "USER_INPUT", "content": "Inspect file"}\n'
        '{"step_index": 2, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "read_file", "args": {"Path": "/Users/akemp/Workspace/agy-context-monitor/src/db.py"}}]}\n',
        encoding="utf-8",
    )
    res1 = analyze_transcript(t1)
    assert res1["project"] == "agy-context-monitor"

    # 2. run_command with CommandLine in workspace
    t2 = tmp_path / "t_cmd.jsonl"
    t2.write_text(
        '{"step_index": 1, "type": "USER_INPUT", "content": "Run tests"}\n'
        '{"step_index": 2, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "cd /Users/akemp/Workspace/ledger && pytest"}}]}\n',
        encoding="utf-8",
    )
    res2 = analyze_transcript(t2)
    assert res2["project"] == "ledger"


def test_sync_to_sqlite_lineage_cycle_prevention(tmp_path: Path):
    """Verifies that cyclic parent linkages are prevented and broken into root conversations."""
    db_file = tmp_path / "test_cycle.db"
    init_db(db_file)
    cid_a = "conv-cycle-a"
    cid_b = "conv-cycle-b"

    # Step 1: Insert B as initial root, then A with parent B
    conn = get_db_connection(db_file)
    conn.execute(
        "INSERT INTO conversations (id, title, parent_id, root_id, depth) VALUES (?, ?, ?, ?, ?)",
        (cid_b, "Conv B", None, cid_b, 0),
    )
    conn.execute(
        "INSERT INTO conversations (id, title, parent_id, root_id, depth) VALUES (?, ?, ?, ?, ?)",
        (cid_a, "Conv A", cid_b, cid_b, 1),
    )
    conn.commit()
    conn.close()

    # Step 2: Try to sync B with parent A -> cycle would form (B -> A -> B)
    analysis_b = {
        "title": "Conv B",
        "parent_id": cid_a,
        "steps": [],
        "total_chars": 100,
        "total_tokens": 50,
        "duration_seconds": 10,
        "start_time": "2026-10-20T10:00:00Z",
        "end_time": "2026-10-20T10:00:10Z",
    }
    with patch("scripts.ingest.DEFAULT_DB_PATH", db_file):
        sync_to_sqlite(cid_b, "Gemini Flash", analysis_b)

    conn = get_db_connection(db_file)
    row_b = conn.execute(
        "SELECT parent_id, root_id, depth FROM conversations WHERE id = ?", (cid_b,)
    ).fetchone()
    conn.close()

    assert row_b["parent_id"] is None, (
        f"Expected parent_id to be None to break cycle, got {row_b['parent_id']}"
    )
    assert row_b["root_id"] == cid_b
    assert row_b["depth"] == 0


def test_analyze_transcript_attaches_velocity_metrics(tmp_path: Path):
    """Verifies analyze_transcript attaches active timings and velocity dict to analysis."""
    transcript_file = tmp_path / "transcript.jsonl"
    with open(transcript_file, "w", encoding="utf-8") as f:
        f.write(
            json.dumps(
                {
                    "step_index": 1,
                    "type": "USER_INPUT",
                    "created_at": "2026-10-23T10:00:00Z",
                    "content": "Perform coding task",
                    "characters": 19,
                }
            )
            + "\n"
        )
        f.write(
            json.dumps(
                {
                    "step_index": 2,
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-10-23T10:02:00Z",
                    "content": "Working on it now",
                    "est_tokens": 12000,
                    "model_name": "Gemini 3.8 Flash",
                }
            )
            + "\n"
        )

    analysis = analyze_transcript(transcript_file)
    assert "active_agent_seconds" in analysis
    assert "active_pairing_seconds" in analysis
    assert "velocity" in analysis
    vel = analysis["velocity"]
    assert isinstance(vel, dict)
    assert "active_context_tpm" in vel
    assert "active_billed_tpm" in vel
    assert "active_billed_tph" in vel
    assert "pairing_billed_tph" in vel


def test_generate_context_usage_report_includes_velocity_lines(tmp_path: Path):
    """Verifies generate_context_usage_report includes clean, emoji-free velocity lines."""
    analysis = {
        "latest_model": "Gemini 3.8 Flash",
        "latest_max_tokens": 1_000_000,
        "total_tokens": 60_000,
        "active_context_tokens": 60_000,
        "total_chars": 228_000,
        "billed_cost": 1.25,
        "billed_input_tokens": 240_000,
        "billed_output_tokens": 30_000,
        "active_agent_seconds": 180,
        "active_pairing_seconds": 600,
        "category_stats": {"User Requests": 228_000},
        "steps": [],
    }

    report_md = generate_context_usage_report(
        cid="test-vel-report",
        model_name="Gemini 3.8 Flash",
        max_tokens=1_000_000,
        analysis=analysis,
        artifact_dir=tmp_path,
    )

    assert "Active Context Fill Rate" in report_md
    assert "Active Billed Throughput" in report_md
    assert "tok/min" in report_md
    assert "tok/hr" in report_md

    # Zero emoji invariant check
    emoji_pattern = re.compile(
        r"[\U0001F600-\U0001F64F\U0001F300-\U0001F5FF\U0001F680-\U0001F6FF\U0001F700-\U0001F77F\U0001F900-\U0001F9FF\U00002702-\U000027B0]+",
        flags=re.UNICODE,
    )
    assert not emoji_pattern.search(report_md), "Report must not contain emojis"


def test_generate_context_usage_report_handles_none_and_corrupt_velocity(
    tmp_path: Path,
):
    """Verifies generate_context_usage_report does not silently fail when velocity has None values."""
    analysis = {
        "latest_model": "Gemini 3.8 Flash",
        "latest_max_tokens": 1_000_000,
        "total_tokens": 10_000,
        "active_context_tokens": 10_000,
        "total_chars": 38_000,
        "billed_cost": 0.5,
        "billed_input_tokens": 50_000,
        "billed_output_tokens": 5_000,
        "active_agent_seconds": 60,
        "active_pairing_seconds": 120,
        "velocity": {
            "active_context_tpm": None,
            "active_billed_tpm": None,
            "active_billed_tph": None,
        },
        "category_stats": {"User Requests": 38_000},
        "steps": [],
    }

    report_md = generate_context_usage_report(
        cid="test-none-vel",
        model_name="Gemini 3.8 Flash",
        max_tokens=1_000_000,
        analysis=analysis,
        artifact_dir=tmp_path,
    )

    # Must NOT fail silently and return empty string
    assert report_md != "", "Report must not be empty on None velocity keys"
    assert "**Active Context Fill Rate**: **0.0 tok/min**" in report_md
    assert "**Active Billed Throughput**: **0.0 tok/min** / **0.0 tok/hr**" in report_md


def test_sync_to_sqlite_populates_missing_velocity_and_subagent_zero_pairing(
    tmp_path: Path,
):
    """Verifies sync_to_sqlite populates velocity if missing and recomputes for subagents with zero pairing."""
    db_file = tmp_path / "test.db"
    init_db(db_file)

    # Root session with no pre-existing velocity key in analysis
    analysis_root = {
        "title": "Root Task",
        "start_time": "2026-10-23T10:00:00Z",
        "end_time": "2026-10-23T10:10:00Z",
        "duration_seconds": 600.0,
        "active_agent_seconds": 120.0,
        "active_pairing_seconds": 480.0,
        "total_chars": 76_000,
        "total_tokens": 20_000,
        "active_context_tokens": 20_000,
        "billed_cost": 0.5,
        "billed_input_tokens": 60_000,
        "billed_output_tokens": 6_000,
        "steps": [],
    }

    with patch("context_monitor.db.DEFAULT_DB_PATH", db_file):
        sync_to_sqlite(
            "root-sess", "Gemini 3.8 Flash", analysis_root, attach_profile=False
        )

    assert "velocity" in analysis_root
    assert analysis_root["velocity"]["active_context_tpm"] == 10_000.0  # 20k / 2m
    assert (
        analysis_root["velocity"]["pairing_billed_tph"] == 495_000.0
    )  # 66k / (480/3600 = 0.1333h)

    # Subagent session with parent_id and initial pairing time
    analysis_sub = {
        "title": "[DeepCoder] Sub Task",
        "start_time": "2026-10-23T10:05:00Z",
        "end_time": "2026-10-23T10:08:00Z",
        "duration_seconds": 180.0,
        "active_agent_seconds": 120.0,
        "active_pairing_seconds": 60.0,
        "total_chars": 38_000,
        "total_tokens": 10_000,
        "active_context_tokens": 10_000,
        "billed_cost": 0.25,
        "billed_input_tokens": 30_000,
        "billed_output_tokens": 3_000,
        "parent_id": "root-sess",
        "subagent_role": "DeepCoder",
        "steps": [],
    }

    with patch("context_monitor.db.DEFAULT_DB_PATH", db_file):
        sync_to_sqlite(
            "sub-sess", "Gemini 3.8 Flash", analysis_sub, attach_profile=False
        )

    assert analysis_sub["active_pairing_seconds"] == 0.0
    assert analysis_sub["velocity"]["pairing_billed_tph"] == 0.0
    assert analysis_sub["velocity"]["active_context_tpm"] == 5_000.0  # 10k / 2m


def test_backfill_analytics_parity_active_context_tokens_and_subagent(tmp_path: Path):
    """Verifies backfill_analytics parse_conversation produces active_context_tokens and pass 2 recalculates velocity using active_context_tokens."""
    import scripts.backfill_analytics as backfill

    db_file = tmp_path / "backfill.db"
    init_db(db_file)

    brain_dir = tmp_path / "brain"
    root_dir = brain_dir / "root-bf"
    (root_dir / ".system_generated" / "logs").mkdir(parents=True)
    with open(root_dir / ".system_generated" / "logs" / "transcript.jsonl", "w") as f:
        f.write(
            json.dumps(
                {
                    "step_index": 1,
                    "type": "USER_INPUT",
                    "created_at": "2026-10-23T10:00:00Z",
                    "content": "Root task prompt",
                    "characters": 16,
                }
            )
            + "\n"
        )
        f.write(
            json.dumps(
                {
                    "step_index": 2,
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-10-23T10:02:00Z",
                    "content": "Root working",
                    "est_tokens": 20_000,
                }
            )
            + "\n"
        )

    # Subagent with 2 steps where cumulative running_ctx is 15,000 but steps sum could differ
    sub_dir = brain_dir / "sub-bf"
    (sub_dir / ".system_generated" / "logs").mkdir(parents=True)
    with open(sub_dir / ".system_generated" / "logs" / "transcript.jsonl", "w") as f:
        f.write(
            json.dumps(
                {
                    "step_index": 1,
                    "type": "USER_INPUT",
                    "created_at": "2026-10-23T10:03:00Z",
                    "content": "Child task",
                    "characters": 10,
                }
            )
            + "\n"
        )
        f.write(
            json.dumps(
                {
                    "step_index": 2,
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-10-23T10:05:00Z",
                    "content": "Child working",
                    "est_tokens": 15_000,
                }
            )
            + "\n"
        )

    # First test parse_conversation directly
    parsed = backfill.parse_conversation(root_dir)
    assert parsed is not None
    conv = parsed["conversation"]
    assert "active_context_tokens" in conv
    assert conv["active_context_tokens"] >= 20_000
    assert "velocity" in conv
    assert conv["velocity"]["active_context_tpm"] > 0

    # Seed parent in DB so subagent pass 2 identifies it
    with get_db_connection(db_file) as conn:
        conn.execute(
            """
            INSERT INTO conversations (id, title, active_pairing_seconds)
            VALUES ('root-bf', 'Root BF', 600.0)
            """
        )
        # Dispatch subagent
        conn.execute(
            """
            INSERT INTO conversations (id, title, parent_id, root_id, depth, subagent_role, active_pairing_seconds)
            VALUES ('sub-bf', 'Sub BF', 'root-bf', 'root-bf', 1, 'DeepCoder', 120.0)
            """
        )
        conn.commit()

    backfill.run_backfill(
        brain_dir=brain_dir, conversation_id="sub-bf", db_path=db_file
    )

    with get_db_connection(db_file) as conn:
        row = conn.execute(
            "SELECT active_pairing_seconds FROM conversations WHERE id = 'sub-bf'"
        ).fetchone()
        assert row["active_pairing_seconds"] == 0.0


def _encode_pb_varint(v: int) -> bytes:
    buf = bytearray()
    while v >= 0x80:
        buf.append((v & 0x7F) | 0x80)
        v >>= 7
    buf.append(v & 0x7F)
    return bytes(buf)


def _encode_pb_ld(field_num: int, data: bytes) -> bytes:
    return _encode_pb_varint((field_num << 3) | 2) + _encode_pb_varint(len(data)) + data


def test_sync_to_sqlite_invalidates_append_only_on_retroactive_model_change(
    tmp_path: Path,
):
    """Verifies sync_to_sqlite invalidates is_append_only when retroactive gen_metadata changes earlier step models."""
    import sqlite3
    from context_monitor.pricing import DEFAULT_MODEL

    db_file = tmp_path / "test_retroactive_model.db"
    init_db(db_file)
    convs_dir = tmp_path / "conversations"
    convs_dir.mkdir(parents=True)
    cid = "retro-model-cid"

    t_file = tmp_path / "transcript.jsonl"
    t_file.write_text(
        json.dumps(
            {
                "step_index": 1,
                "type": "USER_INPUT",
                "content": "Plan the implementation",
                "est_tokens": 100,
                "created_at": "2026-11-18T10:00:00Z",
            }
        )
        + "\n"
        + json.dumps(
            {
                "step_index": 2,
                "type": "PLANNER_RESPONSE",
                "content": "Here is the plan",
                "est_tokens": 200,
                "created_at": "2026-11-18T10:00:10Z",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    # Initial sync before native <cid>.db exists -> steps default to DEFAULT_MODEL
    res1 = analyze_transcript(t_file, cid=cid, conversations_dir=convs_dir)
    assert res1["has_explicit_model"] is False
    assert res1["latest_model"] == DEFAULT_MODEL
    sync_to_sqlite(
        cid, res1["latest_model"], res1, db_path=db_file, conversations_dir=convs_dir
    )

    with get_db_connection(db_file) as conn:
        rows1 = conn.execute(
            "SELECT step_index, model_name FROM steps WHERE conversation_id = ? ORDER BY step_index",
            (cid,),
        ).fetchall()
        assert [(r["step_index"], r["model_name"]) for r in rows1] == [
            (1, DEFAULT_MODEL),
            (2, DEFAULT_MODEL),
        ]

    # Retroactively create native <cid>.db mapping step 1 to Orchestrator (Neon) without touching transcript
    native_db = convs_dir / f"{cid}.db"
    nconn = sqlite3.connect(native_db)
    nconn.execute(
        "CREATE TABLE gen_metadata (idx integer, data blob, size integer NOT NULL DEFAULT 0, PRIMARY KEY (idx))"
    )
    payload = _encode_pb_ld(2, _encode_pb_varint(1)) + _encode_pb_ld(
        1,
        _encode_pb_ld(19, b"gemini-pro-orchestrator-neon")
        + _encode_pb_ld(21, b"Orchestrator (Neon)"),
    )
    nconn.execute(
        "INSERT INTO gen_metadata (idx, data, size) VALUES (0, ?, ?)",
        (payload, len(payload)),
    )
    nconn.commit()
    nconn.close()

    res2 = analyze_transcript(t_file, cid=cid, conversations_dir=convs_dir)
    assert res2["has_explicit_model"] is True
    assert res2["steps"][0]["model_name"] == "Orchestrator (Neon)"
    sync_to_sqlite(
        cid, res2["latest_model"], res2, db_path=db_file, conversations_dir=convs_dir
    )

    with get_db_connection(db_file) as conn:
        conv_row = conn.execute(
            "SELECT model_name FROM conversations WHERE id = ?", (cid,)
        ).fetchone()
        rows2 = conn.execute(
            "SELECT step_index, model_name, billed_cost FROM steps WHERE conversation_id = ? ORDER BY step_index",
            (cid,),
        ).fetchall()

    assert conv_row["model_name"] == "Orchestrator (Neon)"
    assert [(r["step_index"], r["model_name"]) for r in rows2] == [
        (1, "Orchestrator (Neon)"),
        (2, "Orchestrator (Neon)"),
    ]
    assert rows2[1]["billed_cost"] == pytest.approx(0.0033)


def test_sync_to_sqlite_existing_multimodel_fallback_does_not_write_arrow_to_steps(
    tmp_path: Path,
):
    """Verifies existing multi-model fallback resolves terminal model for steps rather than writing 'A → B'."""
    db_file = tmp_path / "test_multimodel_fallback.db"
    init_db(db_file)
    convs_dir = tmp_path / "conversations"
    convs_dir.mkdir(parents=True)
    cid = "multimodel-fallback-cid"

    with get_db_connection(db_file) as conn:
        conn.execute(
            """
            INSERT INTO conversations (id, title, model_name, models_used, total_steps)
            VALUES (?, 'Orchestrator Conv', 'Orchestrator (Neon) → Gemini 4 Hydrogen (Orchestrator)', 'Orchestrator (Neon), Gemini 4 Hydrogen (Orchestrator)', 2)
            """,
            (cid,),
        )
        conn.commit()

    t_file = tmp_path / "transcript.jsonl"
    t_file.write_text(
        json.dumps(
            {
                "step_index": 1,
                "type": "USER_INPUT",
                "content": "Continue work",
                "est_tokens": 1000,
                "created_at": "2026-11-18T10:00:00Z",
            }
        )
        + "\n"
        + json.dumps(
            {
                "step_index": 2,
                "type": "PLANNER_RESPONSE",
                "content": "Continuing",
                "est_tokens": 1000,
                "created_at": "2026-11-18T10:00:10Z",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    res = analyze_transcript(t_file, cid=cid, conversations_dir=convs_dir)
    assert res["has_explicit_model"] is False
    sync_to_sqlite(
        cid, res["latest_model"], res, db_path=db_file, conversations_dir=convs_dir
    )

    with get_db_connection(db_file) as conn:
        conv_row = conn.execute(
            "SELECT model_name, models_used FROM conversations WHERE id = ?", (cid,)
        ).fetchone()
        step_rows = conn.execute(
            "SELECT step_index, model_name, billed_cost FROM steps WHERE conversation_id = ? ORDER BY step_index",
            (cid,),
        ).fetchall()

    assert (
        conv_row["model_name"]
        == "Orchestrator (Neon) → Gemini 4 Hydrogen (Orchestrator)"
    )
    assert (
        conv_row["models_used"]
        == "Orchestrator (Neon), Gemini 4 Hydrogen (Orchestrator)"
    )
    assert len(step_rows) == 2
    for row in step_rows:
        assert row["model_name"] == "Gemini 4 Hydrogen (Orchestrator)"
        assert "→" not in row["model_name"]
    # Step 2 billed at Hydrogen rates ($1.50/M in + $7.50/M out = $0.009)
    assert step_rows[1]["billed_cost"] == pytest.approx(0.009)


def test_ingest_swarm_worker_before_coordinator_creates_parent_stub_and_persists(
    tmp_path: Path,
):
    """Verifies swarm worker ingested before coordinator skips sender=system, creates 0-step parent stub, and persists."""
    db_file = tmp_path / "test_swarm_order.db"
    init_db(db_file)
    convs_dir = tmp_path / "conversations"
    convs_dir.mkdir(parents=True)

    coord_id = "94aa141b-ea37-4efb-98ea-c5e60e2a00d0"
    worker_id = "ad49d928-156b-476e-bb15-ac5de2b605bd"

    worker_dir = tmp_path / "brain" / worker_id / ".system_generated" / "logs"
    worker_dir.mkdir(parents=True)
    worker_t = worker_dir / "transcript.jsonl"
    worker_t.write_text(
        json.dumps(
            {
                "step_index": 0,
                "type": "SYSTEM_MESSAGE",
                "created_at": "2026-11-29T02:31:03Z",
                "content": (
                    "[Message] timestamp=2026-11-29T02:31:03Z sender=system "
                    "priority=MESSAGE_PRIORITY_HIGH content=[swarm] new board message #1"
                ),
            }
        )
        + "\n"
        + json.dumps(
            {
                "step_index": 1,
                "type": "SYSTEM_MESSAGE",
                "created_at": "2026-11-29T02:31:03Z",
                "content": (
                    f"[Message] timestamp=2026-11-29T02:31:03Z sender={coord_id} "
                    "priority=MESSAGE_PRIORITY_HIGH content=You have just started. "
                    "Your assignment (recorded on the board as #1 for @env-prop-dedup):"
                ),
            }
        )
        + "\n"
        + json.dumps(
            {
                "step_index": 2,
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-11-29T02:31:20Z",
                "model": "gemini-4-hydrogen-xhigh",
                "content": "Completed the deduplication work.",
                "input_tokens": 40000,
                "cache_read_tokens": 10000,
                "output_tokens": 1000,
            }
        )
        + "\n",
        encoding="utf-8",
    )

    worker_analysis = analyze_transcript(
        worker_t,
        initial_model="Gemini 4 Hydrogen (XHigh)",
        cid=worker_id,
        conversations_dir=convs_dir,
    )
    assert worker_analysis["parent_id"] == coord_id
    assert worker_analysis["subagent_role"] == "env-prop-dedup"
    assert worker_analysis["subagent_type"] == "worker"
    assert worker_analysis["billed_cost"] > 0

    sync_to_sqlite(
        worker_id,
        worker_analysis["latest_model"],
        worker_analysis,
        attach_profile=False,
        db_path=db_file,
        conversations_dir=convs_dir,
    )

    with get_db_connection(db_file) as conn:
        w_row = conn.execute(
            "SELECT parent_id, root_id, depth, subagent_role, subagent_type, billed_cost, total_steps FROM conversations WHERE id = ?",
            (worker_id,),
        ).fetchone()
        p_stub = conn.execute(
            "SELECT id, total_steps, billed_cost FROM conversations WHERE id = ?",
            (coord_id,),
        ).fetchone()
        w_steps = conn.execute(
            "SELECT COUNT(*) FROM steps WHERE conversation_id = ?", (worker_id,)
        ).fetchone()[0]

    assert w_row is not None
    assert w_row["parent_id"] == coord_id
    assert w_row["root_id"] == coord_id
    assert w_row["depth"] == 1
    assert w_row["subagent_role"] == "env-prop-dedup"
    assert w_row["subagent_type"] == "worker"
    assert w_row["billed_cost"] > 0
    assert w_row["total_steps"] == 3
    assert w_steps == 3
    assert p_stub is not None
    assert p_stub["total_steps"] == 0

    worker_cost = w_row["billed_cost"]

    # Now ingest the coordinator transcript and verify stub upgrade + worker preservation
    coord_dir = tmp_path / "brain" / coord_id / ".system_generated" / "logs"
    coord_dir.mkdir(parents=True)
    coord_t = coord_dir / "transcript.jsonl"
    coord_t.write_text(
        json.dumps(
            {
                "step_index": 0,
                "type": "USER_INPUT",
                "created_at": "2026-11-29T02:30:00Z",
                "content": "Run swarm cleanup",
            }
        )
        + "\n"
        + json.dumps(
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-11-29T02:30:36Z",
                "content": "Spawning worker",
                "input_tokens": 20000,
                "cache_read_tokens": 5000,
                "output_tokens": 500,
                "tool_calls": [
                    {
                        "name": "swarm",
                        "args": {"action": '"add"', "name": '"env-prop-dedup"'},
                    }
                ],
            }
        )
        + "\n"
        + json.dumps(
            {
                "step_index": 2,
                "type": "GENERIC",
                "created_at": "2026-11-29T02:31:00Z",
                "content": (
                    "Created At: 2026-11-28T20:30:36-06:00\n"
                    "Completed At: 2026-11-28T20:31:00-06:00\n"
                    f'{{"status":"added","name":"env-prop-dedup","model":"gemini-4-hydrogen-xhigh","model_display_name":"Gemini 4 Hydrogen (XHigh)","conversation_id":"{worker_id}"}}'
                ),
            }
        )
        + "\n",
        encoding="utf-8",
    )

    coord_analysis = analyze_transcript(
        coord_t,
        initial_model="Gemini 4 Hydrogen (XHigh)",
        cid=coord_id,
        conversations_dir=convs_dir,
    )
    assert any(d["id"] == worker_id for d in coord_analysis["dispatched_subagents"])

    sync_to_sqlite(
        coord_id,
        coord_analysis["latest_model"],
        coord_analysis,
        attach_profile=False,
        db_path=db_file,
        conversations_dir=convs_dir,
    )

    assert coord_analysis["fleet_agent_count"] == 2

    with get_db_connection(db_file) as conn:
        c_row = conn.execute(
            "SELECT total_steps, billed_cost FROM conversations WHERE id = ?",
            (coord_id,),
        ).fetchone()
        w_row_after = conn.execute(
            "SELECT total_steps, billed_cost, subagent_role FROM conversations WHERE id = ?",
            (worker_id,),
        ).fetchone()
        fleet_count = conn.execute(
            "SELECT COUNT(*) FROM conversations WHERE root_id = ? OR id = ?",
            (coord_id, coord_id),
        ).fetchone()[0]

    assert c_row["total_steps"] == 3
    assert c_row["billed_cost"] > 0
    assert w_row_after["total_steps"] == 3
    assert w_row_after["billed_cost"] == pytest.approx(worker_cost)
    assert w_row_after["subagent_role"] == "env-prop-dedup"
    assert fleet_count == 2


def test_ingest_root_conversation_ignores_later_subagent_sender_message(
    tmp_path: Path,
):
    """Verifies a root conversation receiving a subagent message after PLANNER_RESPONSE does not set parent_id."""
    child_id = "ad49d928-156b-476e-bb15-ac5de2b605bd"
    t_file = tmp_path / "transcript.jsonl"
    t_file.write_text(
        json.dumps(
            {
                "step_index": 0,
                "type": "USER_INPUT",
                "created_at": "2026-11-29T02:30:00Z",
                "content": "Investigate issue",
            }
        )
        + "\n"
        + json.dumps(
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-11-29T02:30:10Z",
                "content": "Dispatching helper",
            }
        )
        + "\n"
        + json.dumps(
            {
                "step_index": 2,
                "type": "SYSTEM_MESSAGE",
                "created_at": "2026-11-29T02:31:00Z",
                "content": f"[Message] timestamp=2026-11-29T02:31:00Z sender={child_id} content=done",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    analysis = analyze_transcript(
        t_file, conversations_dir=tmp_path / "conversations"
    )
    assert analysis["parent_id"] is None


def test_ingest_ignores_non_add_and_errored_swarm_calls(tmp_path: Path):
    """Verifies non-add swarm actions and errored swarm(action='add') calls do not pollute dispatched_subagents or misalign specs."""
    t_file = tmp_path / "transcript.jsonl"
    t_file.write_text(
        json.dumps(
            {
                "step_index": 0,
                "type": "USER_INPUT",
                "created_at": "2026-11-29T02:30:00Z",
                "content": "Manage swarm",
            }
        )
        + "\n"
        + json.dumps(
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-11-29T02:30:05Z",
                "tool_calls": [
                    {"name": "swarm", "args": {"action": '"title"', "title": '"My Swarm"'}},
                    {"name": "swarm", "args": {"action": '"add"', "name": '"bad-worker"'}},
                    {"name": "swarm", "args": {"action": '"status"'}},
                    {"name": "swarm", "args": {"action": '"kill"', "name": '"old-worker"'}},
                ],
            }
        )
        + "\n"
        + json.dumps(
            {
                "step_index": 2,
                "type": "GENERIC",
                "created_at": "2026-11-29T02:30:06Z",
                "content": '{"status":"titled","title":"My Swarm"}',
            }
        )
        + "\n"
        + json.dumps(
            {
                "step_index": 3,
                "type": "GENERIC",
                "created_at": "2026-11-29T02:30:07Z",
                "error": True,
                "content": "Encountered error in step execution: name is invalid",
            }
        )
        + "\n"
        + json.dumps(
            {
                "step_index": 4,
                "type": "GENERIC",
                "created_at": "2026-11-29T02:30:08Z",
                "content": '{"members":[]}',
            }
        )
        + "\n"
        + json.dumps(
            {
                "step_index": 5,
                "type": "GENERIC",
                "created_at": "2026-11-29T02:30:09Z",
                "content": '{"status":"killed","name":"old-worker"}',
            }
        )
        + "\n",
        encoding="utf-8",
    )

    analysis = analyze_transcript(
        t_file, conversations_dir=tmp_path / "conversations"
    )
    assert analysis["dispatched_subagents"] == []


def test_ingest_errored_swarm_add_preserves_subsequent_spec_alignment(tmp_path: Path):
    """Verifies an errored swarm(action='add') pops its pending spec so subsequent subagents get the right role."""
    valid_child = "100e2bb7-7a3f-469a-a34e-d5bacf0dcd4b"
    t_file = tmp_path / "transcript.jsonl"
    t_file.write_text(
        json.dumps(
            {
                "step_index": 0,
                "type": "USER_INPUT",
                "created_at": "2026-11-29T02:30:00Z",
                "content": "Dispatch",
            }
        )
        + "\n"
        + json.dumps(
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-11-29T02:30:05Z",
                "tool_calls": [
                    {"name": "swarm", "args": {"action": '"add"', "name": '"bad-worker"'}},
                    {"name": "invoke_subagent", "args": {"Role": '"Real Worker"', "TypeName": '"research"'}},
                ],
            }
        )
        + "\n"
        + json.dumps(
            {
                "step_index": 2,
                "type": "GENERIC",
                "created_at": "2026-11-29T02:30:06Z",
                "content": "Encountered error in step execution: bad worker",
            }
        )
        + "\n"
        + json.dumps(
            {
                "step_index": 3,
                "type": "GENERIC",
                "created_at": "2026-11-29T02:30:07Z",
                "content": f"Created the following subagent: {valid_child}",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    analysis = analyze_transcript(
        t_file, conversations_dir=tmp_path / "conversations"
    )
    assert len(analysis["dispatched_subagents"]) == 1
    assert analysis["dispatched_subagents"][0]["id"] == valid_child
    assert analysis["dispatched_subagents"][0]["role"] == "Real Worker"
    assert analysis["dispatched_subagents"][0]["type"] == "research"


def test_ingest_merges_brain_metadata_without_duplicating_and_clears_invalid_parent(
    tmp_path: Path,
):
    """Verifies brain metadata discovery enriches missing fields without duplicating IDs and sync clears invalid parent_id."""
    coord_id = "94aa141b-ea37-4efb-98ea-c5e60e2a00d0"
    w1_id = "ad49d928-156b-476e-bb15-ac5de2b605bd"
    w2_id = "100e2bb7-7a3f-469a-a34e-d5bacf0dcd4b"

    conv_dir = tmp_path / "brain" / coord_id
    sys_dir = conv_dir / ".system_generated"
    (sys_dir / "logs").mkdir(parents=True)
    (sys_dir / "subagents").mkdir(parents=True)
    (sys_dir / "swarm").mkdir(parents=True)

    (sys_dir / "subagents" / f"{w1_id}.json").write_text(
        json.dumps(
            {
                "conversationId": w1_id,
                "subagentDescriptor": {"typeName": "worker", "role": "Swarm Worker"},
                "spawnStepIndex": 173,
            }
        ),
        encoding="utf-8",
    )
    (sys_dir / "swarm" / "members.json").write_text(
        json.dumps(
            {
                "members": {
                    "coordinator": {
                        "conversation_id": coord_id,
                        "role": "coordinator",
                        "model": "gemini-4-hydrogen-xhigh",
                    },
                    "env-prop-dedup": {
                        "conversation_id": w1_id,
                        "role": "worker",
                        "model": "gemini-4-hydrogen-xhigh",
                    },
                    "audio-synth-split": {
                        "conversation_id": w2_id,
                        "role": "worker",
                        "model": "gemini-4-hydrogen-xhigh",
                    },
                }
            }
        ),
        encoding="utf-8",
    )

    t_file = sys_dir / "logs" / "transcript.jsonl"
    t_file.write_text(
        json.dumps(
            {
                "step_index": 0,
                "type": "USER_INPUT",
                "created_at": "2026-11-29T02:30:00Z",
                "content": "Run swarm",
            }
        )
        + "\n"
        + json.dumps(
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-11-29T02:30:05Z",
                "tool_calls": [
                    {"name": "swarm", "args": {"action": '"add"', "name": '"env-prop-dedup"'}},
                ],
            }
        )
        + "\n"
        + json.dumps(
            {
                "step_index": 2,
                "type": "GENERIC",
                "created_at": "2026-11-29T02:30:06Z",
                "content": f'{{"status":"added","name":"env-prop-dedup","conversation_id":"{w1_id}"}}',
            }
        )
        + "\n",
        encoding="utf-8",
    )

    analysis = analyze_transcript(
        t_file, conversations_dir=tmp_path / "conversations"
    )
    by_id = {d["id"]: d for d in analysis["dispatched_subagents"]}
    assert len(analysis["dispatched_subagents"]) == 2
    assert set(by_id.keys()) == {w1_id, w2_id}
    assert by_id[w1_id]["model"] == "gemini-4-hydrogen-xhigh"
    assert by_id[w1_id]["step_index"] == 2
    assert by_id[w2_id]["role"] == "audio-synth-split"

    # Also verify sync_to_sqlite rejects invalid stale parent_id='system'
    db_file = tmp_path / "test_invalid_parent.db"
    init_db(db_file)
    stale_analysis = {
        "title": "Worker",
        "parent_id": "system",
        "steps": [],
        "total_chars": 10,
        "total_tokens": 3,
        "duration_seconds": 1.0,
        "start_time": "2026-11-29T02:30:00Z",
        "end_time": "2026-11-29T02:30:01Z",
    }
    sync_to_sqlite(w1_id, "Gemini 4 Hydrogen (XHigh)", stale_analysis, attach_profile=False, db_path=db_file)
    with get_db_connection(db_file) as conn:
        row = conn.execute(
            "SELECT parent_id, root_id, depth FROM conversations WHERE id = ?",
            (w1_id,),
        ).fetchone()
    assert row["parent_id"] is None
    assert row["root_id"] == w1_id
    assert row["depth"] == 0


def test_analyze_transcript_and_parse_conversation_project_tier_priority(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Verifies tiered project extraction (<user_information> > PLANNER_RESPONSE/USER_INPUT > GENERIC/SYSTEM_MESSAGE) and strict registry resolution."""
    from scripts.backfill_analytics import parse_conversation

    projects_dir = tmp_path / "projects"
    projects_dir.mkdir()
    (projects_dir / "healer.json").write_text(
        json.dumps(
            {
                "id": "348f31c6-5c12-4ca4-9b2f-0bdba1754b2e",
                "name": "healer-roguelite",
                "projectResources": {
                    "resources": [
                        {
                            "gitFolder": {
                                "folderUri": "file:///Users/akemp/Workspace/healer-roguelite"
                            }
                        }
                    ]
                },
            }
        ),
        encoding="utf-8",
    )
    (projects_dir / "dps.json").write_text(
        json.dumps(
            {
                "id": "c087618f-1c6c-4b31-b821-1db526480e76",
                "name": "DPS",
                "projectResources": {
                    "resources": [
                        {
                            "gitFolder": {
                                "folderUri": "file:///Users/akemp/Workspace/cortex-ui"
                            }
                        }
                    ]
                },
            }
        ),
        encoding="utf-8",
    )
    (projects_dir / "ledger.json").write_text(
        json.dumps(
            {
                "id": "11075bb5-8485-489c-b30f-6d403e328506",
                "name": "ledger",
                "projectResources": {
                    "resources": [
                        {
                            "gitFolder": {
                                "folderUri": "file:///Users/akemp/Workspace/ledger"
                            }
                        }
                    ]
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGY_PROJECTS_DIR", str(projects_dir))

    brain_dir = tmp_path / "brain"

    def _write_conv(cid: str, steps: list[dict]) -> tuple[Path, Path]:
        conv_dir = brain_dir / cid
        logs_dir = conv_dir / ".system_generated" / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        tx = logs_dir / "transcript.jsonl"
        tx.write_text("\n".join(json.dumps(s) for s in steps) + "\n", encoding="utf-8")
        return conv_dir, tx

    # Case 1: GENERIC truncated + valid Tier 3 + Tier 2 overridden by Tier 1 (<user_information>)
    c1_dir, t1 = _write_conv(
        "11111111-1111-1111-1111-111111111111",
        [
            {
                "step_index": 0,
                "type": "GENERIC",
                "created_at": "2026-11-30T10:00:00Z",
                "content": "file:///Users/akemp/Workspace/healer-rog\n<truncated 500 bytes>",
            },
            {
                "step_index": 1,
                "type": "GENERIC",
                "created_at": "2026-11-30T10:00:01Z",
                "content": "Checked /Users/akemp/Workspace/ledger/README.md",
            },
            {
                "step_index": 2,
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-11-30T10:00:02Z",
                "tool_calls": [
                    {
                        "name": "read_file",
                        "args": {"Path": "/Users/akemp/Workspace/cortex-ui/src/App.tsx"},
                    }
                ],
            },
            {
                "step_index": 3,
                "type": "USER_INPUT",
                "created_at": "2026-11-30T10:00:03Z",
                "content": (
                    "<user_information>\nActive Workspaces:\n"
                    "- /Users/akemp/Workspace/healer-roguelite\n"
                    "</user_information>\nFix bug"
                ),
            },
        ],
    )
    assert analyze_transcript(t1)["project"] == "healer-roguelite"
    assert parse_conversation(c1_dir)["conversation"]["project"] == "healer-roguelite"

    # Case 2: Tier 2 (PLANNER_RESPONSE tool args) beats Tier 3 (SYSTEM_MESSAGE) and maps cortex-ui -> DPS
    c2_dir, t2 = _write_conv(
        "22222222-2222-2222-2222-222222222222",
        [
            {
                "step_index": 0,
                "type": "SYSTEM_MESSAGE",
                "created_at": "2026-11-30T10:00:00Z",
                "content": "Output from /Users/akemp/Workspace/ledger/run.log",
            },
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-11-30T10:00:01Z",
                "tool_calls": [
                    {
                        "name": "read_file",
                        "args": {"Path": "/Users/akemp/Workspace/cortex-ui/src/App.tsx"},
                    }
                ],
            },
        ],
    )
    assert analyze_transcript(t2)["project"] == "DPS"
    assert parse_conversation(c2_dir)["conversation"]["project"] == "DPS"

    # Case 3: Unregistered repo resolves to None under active registry
    c3_dir, t3 = _write_conv(
        "33333333-3333-3333-3333-333333333333",
        [
            {
                "step_index": 0,
                "type": "USER_INPUT",
                "created_at": "2026-11-30T10:00:00Z",
                "content": (
                    "<user_information>\nActive Workspaces:\n"
                    "- /Users/akemp/Workspace/butler-ledger-migrate\n"
                    "</user_information>\nMigrate"
                ),
            },
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-11-30T10:00:01Z",
                "tool_calls": [
                    {
                        "name": "read_file",
                        "args": {
                            "Path": "/Users/akemp/Workspace/butler-ledger-migrate/main.py"
                        },
                    }
                ],
            },
        ],
    )
    assert analyze_transcript(t3)["project"] is None
    assert parse_conversation(c3_dir)["conversation"]["project"] is None


def test_sync_to_sqlite_and_run_backfill_clear_unconfigured_existing_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Verifies sync_to_sqlite, run_backfill, and subagent stub upserts clear unconfigured/UUID projects under an active registry."""
    from context_monitor.subagent import upsert_dispatched_subagent_stubs

    projects_dir = tmp_path / "projects"
    projects_dir.mkdir()
    (projects_dir / "dps.json").write_text(
        json.dumps(
            {
                "id": "c087618f-1c6c-4b31-b821-1db526480e76",
                "name": "DPS",
                "projectResources": {
                    "resources": [
                        {
                            "gitFolder": {
                                "folderUri": "file:///Users/akemp/Workspace/cortex-ui"
                            }
                        }
                    ]
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGY_PROJECTS_DIR", str(projects_dir))

    # 1. sync_to_sqlite + upsert_dispatched_subagent_stubs
    sync_db = tmp_path / "sync_clear.db"
    init_db(sync_db)

    cid_uuid = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    cid_unreg = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
    cid_alias = "cccccccc-cccc-cccc-cccc-cccccccccccc"
    stub_id = "dddddddd-dddd-dddd-dddd-dddddddddddd"

    with get_db_connection(sync_db) as conn:
        conn.executemany(
            "INSERT INTO conversations (id, title, project, root_id, depth) VALUES (?, ?, ?, ?, 0)",
            [
                (cid_uuid, "Stale UUID", "019f56f8-c692-422f-877b-f87941a852f7", cid_uuid),
                (cid_unreg, "Stale Unreg", "butler-ledger-migrate", cid_unreg),
                (cid_alias, "Alias", "cortex-ui", cid_alias),
            ],
        )
        conn.commit()

    def _minimal_analysis(proj: str | None) -> dict:
        return {
            "title": "Session",
            "project": proj,
            "steps": [],
            "total_chars": 10,
            "total_tokens": 3,
            "duration_seconds": 1.0,
            "start_time": "2026-11-30T10:00:00Z",
            "end_time": "2026-11-30T10:00:01Z",
        }

    sync_to_sqlite(cid_uuid, "Gemini 3.8 Flash (High)", _minimal_analysis(None), attach_profile=False, db_path=sync_db)
    sync_to_sqlite(cid_unreg, "Gemini 3.8 Flash (High)", _minimal_analysis("butler-ledger-migrate"), attach_profile=False, db_path=sync_db)
    sync_to_sqlite(cid_alias, "Gemini 3.8 Flash (High)", _minimal_analysis(None), attach_profile=False, db_path=sync_db)

    with get_db_connection(sync_db) as conn:
        upsert_dispatched_subagent_stubs(
            conn,
            parent_id=cid_unreg,
            root_id=cid_unreg,
            parent_depth=0,
            parent_title="Stale Unreg",
            parent_project="butler-ledger-migrate",
            parent_model="Gemini 3.8 Flash (High)",
            dispatched_subagents=[{"id": stub_id, "role": "Worker", "type": "self"}],
        )
        conn.commit()
        rows = dict(conn.execute("SELECT id, project FROM conversations").fetchall())

    assert rows[cid_uuid] is None
    assert rows[cid_unreg] is None
    assert rows[cid_alias] == "DPS"
    assert rows[stub_id] is None

    # 2. run_backfill clears pre-existing unconfigured rows & resolves cortex-ui -> DPS
    brain_dir = tmp_path / "brain"
    for cid, text in (
        (cid_uuid, "Working in /Users/akemp/Workspace/butler-ledger-migrate/a.py"),
        (cid_unreg, "Working in /Users/akemp/Workspace/butler-ledger-migrate/b.py"),
        (cid_alias, "Working in /Users/akemp/Workspace/cortex-ui/src/App.tsx"),
    ):
        logs_dir = brain_dir / cid / ".system_generated" / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        (logs_dir / "transcript.jsonl").write_text(
            json.dumps(
                {
                    "step_index": 0,
                    "type": "USER_INPUT",
                    "created_at": "2026-11-30T10:00:00Z",
                    "content": text,
                }
            )
            + "\n",
            encoding="utf-8",
        )

    backfill_db = tmp_path / "backfill_clear.db"
    init_db(backfill_db)
    with get_db_connection(backfill_db) as conn:
        conn.executemany(
            "INSERT INTO conversations (id, title, project, root_id, depth) VALUES (?, ?, ?, ?, 0)",
            [
                (cid_uuid, "Stale UUID", "019f56f8-c692-422f-877b-f87941a852f7", cid_uuid),
                (cid_unreg, "Stale Unreg", "butler-ledger-migrate", cid_unreg),
            ],
        )
        conn.commit()

    with patch(
        "context_monitor.quota.discover_language_server_credentials",
        return_value=(None, None),
    ):
        run_backfill(brain_dir=brain_dir, db_path=backfill_db)

    with get_db_connection(backfill_db) as conn:
        b_rows = dict(conn.execute("SELECT id, project FROM conversations").fetchall())

    assert b_rows[cid_uuid] is None
    assert b_rows[cid_unreg] is None
    assert b_rows[cid_alias] == "DPS"


def test_analyze_transcript_and_parse_conversation_ignore_planner_prose_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Verifies PLANNER_RESPONSE prose paths without tool_calls do not populate Tier 3 project attribution."""
    from scripts.backfill_analytics import parse_conversation

    projects_dir = tmp_path / "projects"
    projects_dir.mkdir()
    (projects_dir / "ledger.json").write_text(
        json.dumps(
            {
                "id": "11075bb5-8485-489c-b30f-6d403e328506",
                "name": "ledger",
                "projectResources": {
                    "resources": [
                        {
                            "gitFolder": {
                                "folderUri": "file:///Users/akemp/Workspace/ledger"
                            }
                        }
                    ]
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGY_PROJECTS_DIR", str(projects_dir))

    t_dir = tmp_path / "brain" / "44444444-4444-4444-4444-444444444444"
    logs_dir = t_dir / ".system_generated" / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    t_file = logs_dir / "transcript.jsonl"
    t_file.write_text(
        json.dumps(
            {
                "step_index": 0,
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-11-30T10:00:00Z",
                "content": "I checked /Users/akemp/Workspace/ledger/README.md",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    assert analyze_transcript(t_file)["project"] is None
    assert parse_conversation(t_dir)["conversation"]["project"] is None


def test_sync_to_sqlite_invalidates_append_only_when_stored_cache_read_tokens_stale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Verifies sync_to_sqlite invalidates append-only fast path when stored steps.cache_read_tokens is stale."""
    monkeypatch.setattr(
        "context_monitor.quota.discover_language_server_credentials",
        lambda: (None, None),
    )

    db_file = tmp_path / "test_stale_cache.db"
    init_db(db_file)
    convs_dir = tmp_path / "conversations"
    convs_dir.mkdir(parents=True)
    cid = "stale-cache-cid"

    t_file = tmp_path / "transcript.jsonl"
    initial_lines = [
        {
            "step_index": 1,
            "type": "USER_INPUT",
            "source": "USER",
            "created_at": "2026-12-02T10:00:00Z",
            "content": (
                "<USER_SETTINGS_CHANGE>\n"
                "The user changed setting `Model Selection` from None to Gemini 4 Carbon (High).\n"
                "</USER_SETTINGS_CHANGE>\nStart"
            ),
        },
        {
            "step_index": 2,
            "type": "PLANNER_RESPONSE",
            "source": "MODEL",
            "created_at": "2026-12-02T10:00:05Z",
            "content": "Step 2 response",
            "input_tokens": 10_000,
            "cache_read_tokens": 40_000,
            "output_tokens": 1_000,
        },
        {
            "step_index": 3,
            "type": "USER_INPUT",
            "source": "USER",
            "created_at": "2026-12-02T10:00:10Z",
            "content": "Continue",
        },
    ]
    t_file.write_text(
        "\n".join(json.dumps(line) for line in initial_lines) + "\n",
        encoding="utf-8",
    )

    res1 = analyze_transcript(t_file, cid=cid, conversations_dir=convs_dir)
    sync_to_sqlite(
        cid,
        res1["latest_model"],
        res1,
        attach_profile=False,
        db_path=db_file,
        conversations_dir=convs_dir,
    )

    # Simulate a pre-migration database state where existing rows have stale 0 cache metrics
    with get_db_connection(db_file) as conn:
        conn.execute(
            "UPDATE steps SET cache_read_tokens = 0, cache_savings_cost = 0.0 WHERE conversation_id = ?",
            (cid,),
        )
        conn.execute(
            "UPDATE conversations SET cache_read_tokens = 0, cache_savings_cost = 0.0 WHERE id = ?",
            (cid,),
        )
        conn.commit()

    # Append step 4 and sync again; append-only must be invalidated so step 2 is rewritten too
    updated_lines = initial_lines + [
        {
            "step_index": 4,
            "type": "PLANNER_RESPONSE",
            "source": "MODEL",
            "created_at": "2026-12-02T10:00:15Z",
            "content": "Step 4 response",
            "input_tokens": 5_000,
            "cache_read_tokens": 50_000,
            "output_tokens": 500,
        }
    ]
    t_file.write_text(
        "\n".join(json.dumps(line) for line in updated_lines) + "\n",
        encoding="utf-8",
    )

    res2 = analyze_transcript(t_file, cid=cid, conversations_dir=convs_dir)
    sync_to_sqlite(
        cid,
        res2["latest_model"],
        res2,
        attach_profile=False,
        db_path=db_file,
        conversations_dir=convs_dir,
    )

    with get_db_connection(db_file) as conn:
        step_rows = conn.execute(
            "SELECT step_index, cache_read_tokens, cache_savings_cost FROM steps WHERE conversation_id = ? ORDER BY step_index",
            (cid,),
        ).fetchall()
        conv_row = conn.execute(
            "SELECT cache_read_tokens, cache_savings_cost FROM conversations WHERE id = ?",
            (cid,),
        ).fetchone()
        rollup_row = conn.execute(
            "SELECT COALESCE(SUM(cache_read_tokens), 0) AS cache_read_tokens, COALESCE(SUM(cache_savings_cost), 0.0) AS cache_savings_cost FROM hourly_step_rollups WHERE conversation_id = ?",
            (cid,),
        ).fetchone()

    assert [(r["step_index"], r["cache_read_tokens"]) for r in step_rows] == [
        (1, 0),
        (2, 40_000),
        (3, 0),
        (4, 50_000),
    ]
    sum_step_cached = sum(r["cache_read_tokens"] for r in step_rows)
    sum_step_savings = sum(r["cache_savings_cost"] for r in step_rows)
    assert conv_row["cache_read_tokens"] == sum_step_cached == 90_000
    assert conv_row["cache_savings_cost"] == pytest.approx(sum_step_savings)
    assert conv_row["cache_savings_cost"] > 0.0
    assert rollup_row["cache_read_tokens"] == conv_row["cache_read_tokens"]
    assert rollup_row["cache_savings_cost"] == pytest.approx(
        conv_row["cache_savings_cost"]
    )


def test_sync_to_sqlite_two_step_stale_cache_and_model_fallback_cache_metrics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Verifies 2-step append-only invalidation and model-fallback recompute cache parity."""
    monkeypatch.setattr(
        "context_monitor.quota.discover_language_server_credentials",
        lambda: (None, None),
    )

    db_file = tmp_path / "test_fallback_cache.db"
    init_db(db_file)
    convs_dir = tmp_path / "conversations"
    convs_dir.mkdir(parents=True)

    # Seed parent conversation with Gemini 4 Carbon (High)
    parent_id = "11111111-1111-4111-8111-111111111111"
    with get_db_connection(db_file) as conn:
        conn.execute(
            "INSERT INTO conversations (id, title, model_name, models_used, root_id, depth) VALUES (?, 'Parent', 'Gemini 4 Carbon (High)', 'Gemini 4 Carbon (High)', ?, 0)",
            (parent_id, parent_id),
        )
        conn.commit()

    # Subagent transcript with no explicit model (triggers parent inheritance fallback) and 2 initial steps
    child_id = "22222222-2222-4222-8222-222222222222"
    t_file = tmp_path / "child_transcript.jsonl"
    lines_2 = [
        {
            "step_index": 1,
            "type": "SYSTEM_MESSAGE",
            "source": "SYSTEM",
            "created_at": "2026-12-02T10:00:00Z",
            "content": (
                f"[Message] timestamp=2026-12-02T10:00:00Z sender={parent_id} "
                "priority=MESSAGE_PRIORITY_HIGH content=You have just started. "
                "Your assignment (recorded on the board as #1 for @worker):"
            ),
        },
        {
            "step_index": 2,
            "type": "PLANNER_RESPONSE",
            "source": "MODEL",
            "created_at": "2026-12-02T10:00:05Z",
            "content": "Done part 1",
            "input_tokens": 10_000,
            "cache_read_tokens": 40_000,
            "output_tokens": 500,
        },
    ]
    t_file.write_text("\n".join(json.dumps(x) for x in lines_2) + "\n", encoding="utf-8")

    res1 = analyze_transcript(t_file, cid=child_id, conversations_dir=convs_dir)
    assert res1["has_explicit_model"] is False
    assert res1["parent_id"] == parent_id
    sync_to_sqlite(
        child_id,
        res1["latest_model"],
        res1,
        attach_profile=False,
        db_path=db_file,
        conversations_dir=convs_dir,
    )

    # Model fallback inherited Gemini 4 Carbon (High): $3.80/M savings on 40k cached = $0.152
    assert res1["cache_read_tokens"] == 40_000
    assert res1["cache_savings_cost"] == pytest.approx(0.152, rel=1e-6)

    # Simulate stale 2-step DB state and append step 3
    with get_db_connection(db_file) as conn:
        conn.execute(
            "UPDATE steps SET cache_read_tokens = 0, cache_savings_cost = 0.0 WHERE conversation_id = ?",
            (child_id,),
        )
        conn.commit()

    lines_3 = lines_2 + [
        {
            "step_index": 3,
            "type": "PLANNER_RESPONSE",
            "source": "MODEL",
            "created_at": "2026-12-02T10:00:10Z",
            "content": "Done part 2",
            "input_tokens": 5_000,
            "cache_read_tokens": 50_000,
            "output_tokens": 500,
        }
    ]
    t_file.write_text("\n".join(json.dumps(x) for x in lines_3) + "\n", encoding="utf-8")
    res2 = analyze_transcript(t_file, cid=child_id, conversations_dir=convs_dir)
    sync_to_sqlite(
        child_id,
        res2["latest_model"],
        res2,
        attach_profile=False,
        db_path=db_file,
        conversations_dir=convs_dir,
    )

    with get_db_connection(db_file) as conn:
        step_rows = conn.execute(
            "SELECT step_index, cache_read_tokens, cache_savings_cost FROM steps WHERE conversation_id = ? ORDER BY step_index",
            (child_id,),
        ).fetchall()
        conv_row = conn.execute(
            "SELECT cache_read_tokens, cache_savings_cost FROM conversations WHERE id = ?",
            (child_id,),
        ).fetchone()

    assert [(r["step_index"], r["cache_read_tokens"]) for r in step_rows] == [
        (1, 0),
        (2, 40_000),
        (3, 50_000),
    ]
    assert conv_row["cache_read_tokens"] == 90_000
    assert conv_row["cache_savings_cost"] == pytest.approx(0.342, rel=1e-6)


def test_sync_to_sqlite_auto_migrates_pre_migration_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Verifies sync_to_sqlite auto-migrates a pre-migration SQLite DB on OperationalError and retries once."""
    monkeypatch.setattr(
        "context_monitor.quota.discover_language_server_credentials",
        lambda: (None, None),
    )

    pre_mig_db = tmp_path / "pre_mig.db"
    raw_conn = sqlite3.connect(str(pre_mig_db))
    try:
        raw_conn.executescript(
            """
            CREATE TABLE conversations (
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
                parent_id TEXT,
                root_id TEXT,
                depth INTEGER DEFAULT 0,
                subagent_role TEXT,
                subagent_type TEXT,
                invoking_step_index INTEGER,
                compaction_count INTEGER DEFAULT 0,
                pruned_tokens INTEGER DEFAULT 0
            );
            CREATE TABLE steps (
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
                UNIQUE(conversation_id, step_index)
            );
            CREATE TABLE tool_executions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                conversation_id TEXT NOT NULL,
                step_index INTEGER NOT NULL,
                tool_name TEXT NOT NULL,
                mcp_server TEXT,
                mcp_tool TEXT,
                target_path TEXT,
                command_line TEXT,
                exit_code INTEGER,
                is_error INTEGER DEFAULT 0
            );
            CREATE TABLE transcript_blocks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                conversation_id TEXT NOT NULL,
                step_index INTEGER NOT NULL,
                block_type TEXT NOT NULL,
                content TEXT NOT NULL,
                block_hash TEXT NOT NULL,
                call_id TEXT
            );
            CREATE TABLE hourly_step_rollups (
                hour_key TEXT NOT NULL,
                conversation_id TEXT NOT NULL,
                step_count INTEGER DEFAULT 0,
                est_tokens INTEGER DEFAULT 0,
                billed_tokens INTEGER DEFAULT 0,
                billed_cost REAL DEFAULT 0.0,
                PRIMARY KEY (hour_key, conversation_id)
            );
            CREATE TABLE quota_state (
                bucket_id TEXT PRIMARY KEY,
                group_name TEXT NOT NULL,
                window TEXT NOT NULL,
                remaining_fraction REAL NOT NULL,
                reset_time TEXT NOT NULL,
                calibrated_capacity REAL NOT NULL,
                fetched_at TEXT NOT NULL
            );
            """
        )
        raw_conn.execute(
            """
            INSERT INTO conversations (
                id, title, model_name, models_used, created_at, updated_at,
                total_steps, total_characters, total_tokens, root_id, depth
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "c1",
                "Legacy Session",
                "Gemini 4 Carbon",
                "Gemini 4 Carbon",
                "2026-12-01T10:00:00Z",
                "2026-12-01T10:00:00Z",
                1,
                400,
                100,
                "c1",
                0,
            ),
        )
        raw_conn.execute(
            """
            INSERT INTO steps (
                conversation_id, step_index, created_at, source, step_type,
                category, activity, tool_or_source, characters, est_tokens,
                thinking_tokens, phase, model_name, detail,
                billed_cost, billed_input_tokens, billed_output_tokens
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "c1",
                1,
                "2026-12-01T10:00:00Z",
                "MODEL",
                "PLANNER_RESPONSE",
                "Response",
                "PLANNER_RESPONSE",
                "Model",
                400,
                100,
                0,
                "reasoning",
                "Gemini 4 Carbon",
                "Legacy step",
                0.01,
                1_000,
                100,
            ),
        )
        raw_conn.execute(
            """
            INSERT INTO hourly_step_rollups (
                hour_key, conversation_id, step_count, est_tokens, billed_tokens, billed_cost
            )
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            ("2026-12-01T10", "c1", 1, 100, 1_100, 0.01),
        )
        raw_conn.commit()
    finally:
        raw_conn.close()

    analysis_with_cache = {
        "title": "Cache Session",
        "start_time": "2026-12-02T10:00:00Z",
        "end_time": "2026-12-02T10:00:05Z",
        "duration_seconds": 5.0,
        "active_agent_seconds": 5.0,
        "active_pairing_seconds": 0.0,
        "thinking_tokens": 0,
        "user_prompts": 0,
        "tool_calls_count": 0,
        "redundant_file_reads": 0,
        "lines_written": 0,
        "lines_edited": 0,
        "failed_tool_calls": 0,
        "billed_cost": 0.12,
        "billed_input_tokens": 50_000,
        "billed_output_tokens": 1_000,
        "cache_read_tokens": 40_000,
        "cache_savings_cost": 0.152,
        "latest_model": "Gemini 4 Carbon",
        "models_used": ["Gemini 4 Carbon"],
        "model_transitions": ["Gemini 4 Carbon"],
        "has_explicit_model": True,
        "total_chars": 4_000,
        "total_tokens": 1_000,
        "active_context_tokens": 1_000,
        "steps": [
            {
                "step_index": 1,
                "created_at": "2026-12-02T10:00:00Z",
                "source": "MODEL",
                "step_type": "PLANNER_RESPONSE",
                "category": "Response",
                "activity": "PLANNER_RESPONSE",
                "tool_or_source": "Model",
                "characters": 4_000,
                "est_tokens": 1_000,
                "thinking_tokens": 0,
                "phase": "reasoning",
                "model_name": "Gemini 4 Carbon",
                "detail": "Cached turn",
                "billed_cost": 0.12,
                "billed_input_tokens": 50_000,
                "billed_output_tokens": 1_000,
                "cache_read_tokens": 40_000,
                "cache_savings_cost": 0.152,
            }
        ],
        "tool_executions": [],
        "parsed_blocks": [],
    }

    sync_to_sqlite(
        "c2",
        "Gemini 4 Carbon",
        analysis_with_cache,
        attach_profile=False,
        db_path=pre_mig_db,
    )

    with get_db_connection(pre_mig_db) as conn:
        conv_c2 = conn.execute(
            "SELECT cache_read_tokens, cache_savings_cost FROM conversations WHERE id = ?",
            ("c2",),
        ).fetchone()
        step_c2 = conn.execute(
            "SELECT cache_read_tokens, cache_savings_cost FROM steps WHERE conversation_id = ?",
            ("c2",),
        ).fetchone()
        rollup_c2 = conn.execute(
            "SELECT billed_input_tokens, cache_read_tokens, cache_savings_cost FROM hourly_step_rollups WHERE conversation_id = ?",
            ("c2",),
        ).fetchone()

    assert conv_c2 is not None
    assert conv_c2["cache_read_tokens"] == 40_000
    assert conv_c2["cache_savings_cost"] == pytest.approx(0.152, rel=1e-6)
    assert step_c2 is not None
    assert step_c2["cache_read_tokens"] == 40_000
    assert rollup_c2 is not None
    assert rollup_c2["billed_input_tokens"] == 50_000
    assert rollup_c2["cache_read_tokens"] == 40_000

    # Syncing pre-existing conversation c1 also succeeds cleanly after auto-migration
    c1_analysis = {
        "title": "Legacy Session Updated",
        "start_time": "2026-12-01T10:00:00Z",
        "end_time": "2026-12-01T10:00:00Z",
        "duration_seconds": 1.0,
        "billed_cost": 0.01,
        "billed_input_tokens": 1_000,
        "billed_output_tokens": 100,
        "cache_read_tokens": 0,
        "cache_savings_cost": 0.0,
        "latest_model": "Gemini 4 Carbon",
        "models_used": ["Gemini 4 Carbon"],
        "model_transitions": ["Gemini 4 Carbon"],
        "has_explicit_model": True,
        "total_chars": 400,
        "total_tokens": 100,
        "active_context_tokens": 100,
        "steps": [
            {
                "step_index": 1,
                "created_at": "2026-12-01T10:00:00Z",
                "source": "MODEL",
                "step_type": "PLANNER_RESPONSE",
                "category": "Response",
                "activity": "PLANNER_RESPONSE",
                "tool_or_source": "Model",
                "characters": 400,
                "est_tokens": 100,
                "thinking_tokens": 0,
                "phase": "reasoning",
                "model_name": "Gemini 4 Carbon",
                "detail": "Legacy step",
                "billed_cost": 0.01,
                "billed_input_tokens": 1_000,
                "billed_output_tokens": 100,
                "cache_read_tokens": 0,
                "cache_savings_cost": 0.0,
            }
        ],
        "tool_executions": [],
        "parsed_blocks": [],
    }
    sync_to_sqlite(
        "c1",
        "Gemini 4 Carbon",
        c1_analysis,
        attach_profile=False,
        db_path=pre_mig_db,
    )
    with get_db_connection(pre_mig_db) as conn:
        conv_c1 = conn.execute(
            "SELECT title, total_steps FROM conversations WHERE id = ?",
            ("c1",),
        ).fetchone()
    assert conv_c1 is not None
    assert conv_c1["title"] == "Legacy Session Updated"
    assert conv_c1["total_steps"] == 1


def test_sync_to_sqlite_initializes_new_db_and_skips_init_on_migrated_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Verifies brand-new DBs auto-init, already-migrated DBs skip init_db, and helpers preserve fields."""
    from scripts import ingest as ingest_mod

    monkeypatch.setattr(
        "context_monitor.quota.discover_language_server_credentials",
        lambda: (None, None),
    )

    brand_new_db = tmp_path / "brand_new.db"
    assert not brand_new_db.exists()

    init_calls = 0
    orig_init_db = ingest_mod.init_db

    def counting_init_db(conn):
        nonlocal init_calls
        init_calls += 1
        return orig_init_db(conn)

    monkeypatch.setattr(ingest_mod, "init_db", counting_init_db)

    base_analysis = {
        "title": "New DB Session",
        "start_time": "2026-12-02T11:00:00Z",
        "end_time": "2026-12-02T11:00:05Z",
        "duration_seconds": 5.0,
        "billed_cost": 0.05,
        "billed_input_tokens": 10_000,
        "billed_output_tokens": 500,
        "cache_read_tokens": 2_000,
        "cache_savings_cost": 0.01,
        "latest_model": "Gemini 4 Carbon",
        "models_used": ["Gemini 4 Carbon"],
        "model_transitions": ["Gemini 4 Carbon"],
        "has_explicit_model": True,
        "total_chars": 1_000,
        "total_tokens": 250,
        "active_context_tokens": 250,
        "steps": [
            {
                "step_index": 1,
                "created_at": "2026-12-02T11:00:00Z",
                "source": "MODEL",
                "step_type": "PLANNER_RESPONSE",
                "category": "Response",
                "activity": "PLANNER_RESPONSE",
                "tool_or_source": "Model",
                "characters": 1_000,
                "est_tokens": 250,
                "detail": "Turn 1",
                "model_name": "Claude Opus 4.6",
                "billed_cost": 0.05,
                "billed_input_tokens": 10_000,
                "billed_output_tokens": 500,
                "cache_read_tokens": 2_000,
                "cache_savings_cost": 0.01,
            }
        ],
        "tool_executions": [],
        "parsed_blocks": [],
    }

    # 1. Brand-new DB triggers init_db once
    sync_to_sqlite("c-new", "Gemini 4 Carbon", base_analysis, attach_profile=False, db_path=brand_new_db)
    assert init_calls == 1

    # 2. Subsequent sync on already-migrated DB adds zero init_db overhead
    sync_to_sqlite("c-new-2", "Gemini 4 Carbon", base_analysis, attach_profile=False, db_path=brand_new_db)
    assert init_calls == 1

    # 3. Helper contracts
    row_with_step_model = ingest_mod._build_step_row_tuple(
        "c-new", base_analysis["steps"][0], "Gemini 4 Carbon"
    )
    assert len(row_with_step_model) == 20
    assert row_with_step_model[12] == "Claude Opus 4.6"

    step_no_model = dict(base_analysis["steps"][0])
    step_no_model.pop("model_name")
    row_with_fallback = ingest_mod._build_step_row_tuple(
        "c-new", step_no_model, "Gemini 4 Carbon"
    )
    assert row_with_fallback[12] == "Gemini 4 Carbon"

    target = {}
    ingest_mod._apply_recomputed_costs(
        target,
        {
            "billed_cost": 1.25,
            "billed_input_tokens": 20_000,
            "billed_output_tokens": 1_000,
            "cache_read_tokens": 8_000,
            "cache_savings_cost": 0.03,
            "active_context_tokens": 5_000,
        },
    )
    assert target == {
        "billed_cost": 1.25,
        "billed_input_tokens": 20_000,
        "billed_output_tokens": 1_000,
        "cache_read_tokens": 8_000,
        "cache_savings_cost": 0.03,
        "active_context_tokens": 5_000,
    }


def test_sync_to_sqlite_invalidates_append_only_on_step_cost_or_cache_savings_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Verifies append-only fast-path is invalidated when step billed_cost or cache_savings_cost drifts."""
    monkeypatch.setattr(
        "context_monitor.quota.discover_language_server_credentials",
        lambda: (None, None),
    )
    db_file = tmp_path / "opus_cost_drift.db"
    init_db(db_file)
    convs_dir = tmp_path / "conversations"
    convs_dir.mkdir()
    cid = "conv-opus-cost-drift"
    t_file = tmp_path / f"{cid}.jsonl"

    initial_lines = [
        {
            "step_index": 1,
            "type": "USER_INPUT",
            "source": "USER",
            "created_at": "2026-12-10T10:00:00Z",
            "content": (
                "<USER_SETTINGS_CHANGE>\n"
                "The user changed setting `Model Selection` from None to Claude Opus 5.5 (High).\n"
                "</USER_SETTINGS_CHANGE>\nHello Opus"
            ),
        },
        {
            "step_index": 2,
            "type": "PLANNER_RESPONSE",
            "source": "MODEL",
            "created_at": "2026-12-10T10:00:10Z",
            "content": "First reply",
            "input_tokens": 20_000,
            "cache_read_tokens": 80_000,
            "output_tokens": 1_000,
        },
        {
            "step_index": 3,
            "type": "USER_INPUT",
            "source": "USER",
            "created_at": "2026-12-10T10:00:15Z",
            "content": "Continue",
        },
    ]
    t_file.write_text(
        "\n".join(json.dumps(line) for line in initial_lines) + "\n",
        encoding="utf-8",
    )

    res1 = analyze_transcript(t_file, cid=cid, conversations_dir=convs_dir)
    sync_to_sqlite(
        cid,
        res1["latest_model"],
        res1,
        attach_profile=False,
        db_path=db_file,
        conversations_dir=convs_dir,
    )

    # Simulate pre-patch DB where step_index, est_tokens, model_name, cache_read_tokens
    # all match, but billed_cost and cache_savings_cost were computed with old rates.
    with get_db_connection(db_file) as conn:
        conn.execute(
            "UPDATE steps SET billed_cost = 0.30, cache_savings_cost = 0.0 WHERE conversation_id = ?",
            (cid,),
        )
        conn.execute(
            "UPDATE conversations SET billed_cost = 0.60, cache_savings_cost = 0.0 WHERE id = ?",
            (cid,),
        )
        conn.commit()

    updated_lines = initial_lines + [
        {
            "step_index": 4,
            "type": "PLANNER_RESPONSE",
            "source": "MODEL",
            "created_at": "2026-12-10T10:00:20Z",
            "content": "Second reply",
            "input_tokens": 20_000,
            "cache_read_tokens": 85_000,
            "output_tokens": 1_000,
        }
    ]
    t_file.write_text(
        "\n".join(json.dumps(line) for line in updated_lines) + "\n",
        encoding="utf-8",
    )

    res2 = analyze_transcript(t_file, cid=cid, conversations_dir=convs_dir)
    sync_to_sqlite(
        cid,
        res2["latest_model"],
        res2,
        attach_profile=False,
        db_path=db_file,
        conversations_dir=convs_dir,
    )

    with get_db_connection(db_file) as conn:
        conv_row = conn.execute(
            "SELECT billed_cost, cache_savings_cost FROM conversations WHERE id = ?",
            (cid,),
        ).fetchone()
        sum_row = conn.execute(
            "SELECT SUM(billed_cost), SUM(cache_savings_cost) FROM steps WHERE conversation_id = ?",
            (cid,),
        ).fetchone()
        assert abs(float(conv_row[0]) - float(sum_row[0])) < 1e-6
        assert abs(float(conv_row[1]) - float(sum_row[1])) < 1e-6
        assert float(sum_row[1]) > 0.0


def test_generate_context_usage_report_fallback_routes_bare_3p_and_transition_chains(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Verifies report weekly capacity fallback routes bare 3P labels and transition chains via pricing key."""
    monkeypatch.setattr("scripts.ingest.DEFAULT_DB_PATH", tmp_path / "missing.db")
    monkeypatch.setattr(
        "scripts.ingest._resolve_quota_and_activity",
        lambda *args, **kwargs: (None, None),
    )

    for model_label in ("Opus 4.5", "Haiku 4.5"):
        analysis = {
            "latest_model": model_label,
            "latest_max_tokens": 200_000,
            "total_tokens": 10_000,
            "billed_cost": 10.0,
            "steps": [
                {
                    "step_index": 1,
                    "activity": "Turn",
                    "tool_or_source": "Model",
                    "est_tokens": 10_000,
                    "characters": 40_000,
                    "billed_cost": 10.0,
                    "detail": "reply",
                }
            ],
        }
        report = generate_context_usage_report("cid-3p", model_label, 200_000, analysis)
        assert "| 5.00% |" in report
        assert "| 1.49% |" not in report

    chain_model = "Claude Opus 5.5 (High) → Gemini 4 Neon (High)"
    chain_analysis = {
        "latest_model": chain_model,
        "latest_max_tokens": 512_000,
        "total_tokens": 10_000,
        "billed_cost": 6.72,
        "steps": [
            {
                "step_index": 1,
                "activity": "Turn",
                "tool_or_source": "Model",
                "est_tokens": 10_000,
                "characters": 40_000,
                "billed_cost": 6.72,
                "detail": "reply",
            }
        ],
    }
    chain_report = generate_context_usage_report(
        "cid-chain", chain_model, 512_000, chain_analysis
    )
    assert "| 1.00% |" in chain_report
    assert "| 3.36% |" not in chain_report


def _write_jsonl(path: Path, rows: list[dict]) -> Path:
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    return path


def test_sync_run_command_back_propagates_exit_code_and_verify_flag(tmp_path: Path):
    """Synchronous PLANNER_RESPONSE -> GENERIC exit code updates tool_executions."""
    transcript = _write_jsonl(
        tmp_path / "transcript.jsonl",
        [
            {
                "step_index": 0,
                "source": "USER",
                "type": "USER_INPUT",
                "created_at": "2026-04-01T10:00:00Z",
                "content": "<USER_REQUEST>Run tests</USER_REQUEST>",
            },
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-04-01T10:00:05Z",
                "content": "Running pytest.",
                "tool_calls": [
                    {
                        "name": "run_command",
                        "args": {"CommandLine": ".venv/bin/pytest tests/test_x.py -q"},
                    }
                ],
            },
            {
                "step_index": 2,
                "source": "TOOL",
                "type": "GENERIC",
                "created_at": "2026-04-01T10:00:10Z",
                "content": "1 failed\nCommand exited with code 1.",
            },
        ],
    )
    analysis = analyze_transcript(transcript, cid="cid-sync-cmd")
    te = analysis["tool_executions"]
    assert len(te) == 1
    assert te[0]["call_id"] == "1_0"
    assert te[0]["exit_code"] == 1
    assert te[0]["is_error"] == 1
    assert te[0]["is_verify_cmd"] == 1

    db_path = tmp_path / "analytics.db"
    conn = get_db_connection(db_path)
    init_db(conn)
    sync_to_sqlite("cid-sync-cmd", "Claude Sonnet 4.6", analysis, db_path=db_path, sync_children=False)
    row = conn.execute(
        "SELECT call_id, exit_code, is_error, is_verify_cmd FROM tool_executions WHERE conversation_id = ?",
        ("cid-sync-cmd",),
    ).fetchone()
    conn.close()
    assert tuple(row) == ("1_0", 1, 1, 1)


def test_parallel_tool_calls_preserve_raw_call_id_parity_with_block_parser(tmp_path: Path):
    """Non-dict tool_call element before dict calls must preserve raw enumerate index."""
    transcript = _write_jsonl(
        tmp_path / "transcript.jsonl",
        [
            {
                "step_index": 5,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-04-01T10:00:00Z",
                "content": "",
                "tool_calls": [
                    "malformed-entry",
                    {"name": "run_command", "args": {"CommandLine": "pytest -q"}},
                    {"name": "read_file", "args": {"Path": "/repo/app.py"}},
                    {"name": "run_command", "args": {"CommandLine": "git status"}},
                ],
            },
            {
                "step_index": 6,
                "source": "TOOL",
                "type": "GENERIC",
                "created_at": "2026-04-01T10:00:02Z",
                "content": "passed\nCommand exited with code 0.",
            },
            {
                "step_index": 7,
                "source": "TOOL",
                "type": "GENERIC",
                "created_at": "2026-04-01T10:00:03Z",
                "content": "Promise was rejected\nAccess denied",
            },
            {
                "step_index": 8,
                "source": "TOOL",
                "type": "GENERIC",
                "created_at": "2026-04-01T10:00:04Z",
                "content": "fatal\nCommand exited with code 128.",
            },
        ],
    )
    analysis = analyze_transcript(transcript, cid="cid-parallel")
    block_call_ids = [
        b.call_id
        for b in analysis["parsed_blocks"]
        if b.kind.value == "tool_use"
    ]
    te_list = analysis["tool_executions"]
    assert [t["call_id"] for t in te_list] == block_call_ids
    assert [t["call_id"] for t in te_list] == ["5_1", "5_2", "5_3"]
    assert [(t["exit_code"], t["is_error"], t["is_verify_cmd"]) for t in te_list] == [
        (0, 0, 1),
        (None, 0, 0),
        (128, 1, 0),
    ]


def test_interrupted_turn_does_not_shift_exit_codes(tmp_path: Path):
    """Omitted GENERIC result before next USER_INPUT must not steal later exit codes."""
    transcript = _write_jsonl(
        tmp_path / "transcript.jsonl",
        [
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-04-01T10:00:00Z",
                "content": "",
                "tool_calls": [
                    {"name": "run_command", "args": {"CommandLine": "pytest -q"}},
                ],
            },
            {
                "step_index": 2,
                "source": "USER",
                "type": "USER_INPUT",
                "created_at": "2026-04-01T10:00:10Z",
                "content": "<USER_REQUEST>cancel and run ls</USER_REQUEST>",
            },
            {
                "step_index": 3,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-04-01T10:00:15Z",
                "content": "",
                "tool_calls": [
                    {"name": "run_command", "args": {"CommandLine": "ls"}},
                ],
            },
            {
                "step_index": 4,
                "source": "TOOL",
                "type": "GENERIC",
                "created_at": "2026-04-01T10:00:16Z",
                "content": "README.md\nCommand exited with code 2.",
            },
        ],
    )
    analysis = analyze_transcript(transcript, cid="cid-interrupt")
    by_call = {t["call_id"]: t for t in analysis["tool_executions"]}
    assert by_call["1_0"]["exit_code"] is None
    assert by_call["1_0"]["is_error"] == 0
    assert by_call["3_0"]["exit_code"] == 2
    assert by_call["3_0"]["is_error"] == 1


def test_background_task_completion_updates_existing_tool_execution_append_only(
    tmp_path: Path,
):
    """Two incremental sync_to_sqlite calls must retroactively update exit_code."""
    db_path = tmp_path / "analytics.db"
    conn = get_db_connection(db_path)
    init_db(conn)
    transcript = tmp_path / "transcript.jsonl"
    task_id = "11111111-2222-3333-4444-555555555555/task-7"

    step_rows = [
        {
            "step_index": 0,
            "source": "USER",
            "type": "USER_INPUT",
            "created_at": "2026-04-01T10:00:00Z",
            "content": "<USER_REQUEST>Run full suite</USER_REQUEST>",
        },
        {
            "step_index": 1,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-04-01T10:00:05Z",
            "content": "",
            "tool_calls": [
                {"name": "run_command", "args": {"CommandLine": "pytest -q"}},
            ],
        },
    ]
    _write_jsonl(transcript, step_rows)
    a1 = analyze_transcript(transcript, cid="cid-bg")
    sync_to_sqlite("cid-bg", "Claude Sonnet 4.6", a1, db_path=db_path, sync_children=False)
    row1 = conn.execute(
        "SELECT id, call_id, exit_code, is_error FROM tool_executions WHERE conversation_id = ?",
        ("cid-bg",),
    ).fetchone()
    assert (row1["call_id"], row1["exit_code"], row1["is_error"]) == ("1_0", None, 0)
    orig_id = row1["id"]

    step_rows.extend(
        [
            {
                "step_index": 2,
                "source": "TOOL",
                "type": "GENERIC",
                "created_at": "2026-04-01T10:00:06Z",
                "content": f"Tool is running as a background task with task id: {task_id}",
            },
            {
                "step_index": 3,
                "source": "SYSTEM",
                "type": "SYSTEM_MESSAGE",
                "created_at": "2026-04-01T10:00:30Z",
                "content": (
                    f'[Message] content=Task id "{task_id}" finished with result:\n'
                    "Duration: 24s\nCommand exited with code 0."
                ),
            },
        ]
    )
    _write_jsonl(transcript, step_rows)
    a2 = analyze_transcript(transcript, cid="cid-bg")
    sync_to_sqlite("cid-bg", "Claude Sonnet 4.6", a2, db_path=db_path, sync_children=False)
    row2 = conn.execute(
        "SELECT id, call_id, exit_code, is_error FROM tool_executions WHERE conversation_id = ?",
        ("cid-bg",),
    ).fetchone()
    wm = conn.execute(
        "SELECT verify_cmds, verify_passes, verify_fails, first_verify_passed FROM workflow_metrics WHERE conversation_id = ?",
        ("cid-bg",),
    ).fetchone()
    conn.close()

    assert row2["id"] == orig_id
    assert (row2["call_id"], row2["exit_code"], row2["is_error"]) == ("1_0", 0, 0)
    assert tuple(wm) == (1, 1, 0, 1)


def test_workflow_metrics_root_and_fork_exclude_brain_and_inherited(
    tmp_path: Path, monkeypatch
):
    """workflow_metrics ignores brain edits for first_repo_edit_step and excludes inherited steps."""
    from context_monitor.fork import ForkInfo

    transcript = _write_jsonl(
        tmp_path / "transcript.jsonl",
        [
            # Inherited steps (step_index <= 1)
            {
                "step_index": 0,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-04-01T10:00:00Z",
                "content": "",
                "tool_calls": [
                    {"name": "edit_file", "args": {"Path": "/repo/inherited.py", "Target": "a", "Replacement": "b"}},
                    {"name": "run_command", "args": {"CommandLine": "pytest tests/inherited.py"}},
                ],
            },
            {
                "step_index": 1,
                "source": "TOOL",
                "type": "GENERIC",
                "created_at": "2026-04-01T10:00:02Z",
                "content": "Command exited with code 1.",
            },
            # Own steps start at step_index 2
            {
                "step_index": 2,
                "source": "USER",
                "type": "USER_INPUT",
                "created_at": "2026-04-01T10:01:00Z",
                "content": "<USER_REQUEST>Plan and fix</USER_REQUEST>",
            },
            {
                "step_index": 3,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-04-01T10:01:10Z",
                "content": "",
                "tool_calls": [
                    {
                        "name": "write_file",
                        "args": {
                            "Path": "/Users/dev/.gemini/antigravity/brain/cid-fork/implementation_plan.md",
                            "Content": "# Plan",
                        },
                    },
                    {"name": "read_board", "args": {}},
                ],
            },
            {
                "step_index": 4,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-04-01T10:01:20Z",
                "content": "",
                "tool_calls": [
                    {
                        "name": "edit_file",
                        "args": {"Path": "/repo/src/app.py", "Target": "x", "Replacement": "y"},
                    }
                ],
            },
            {
                "step_index": 5,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-04-01T10:01:30Z",
                "content": "",
                "tool_calls": [
                    {"name": "run_command", "args": {"CommandLine": "pytest -q"}},
                ],
            },
            {
                "step_index": 6,
                "source": "TOOL",
                "type": "GENERIC",
                "created_at": "2026-04-01T10:01:35Z",
                "content": "Command exited with code 0.",
            },
            {
                "step_index": 7,
                "source": "USER",
                "type": "USER_INPUT",
                "created_at": "2026-04-01T10:02:00Z",
                "content": "<USER_REQUEST>Still getting the forbidden error</USER_REQUEST>",
            },
            {
                "step_index": 8,
                "source": "USER",
                "type": "USER_INPUT",
                "created_at": "2026-04-01T10:02:10Z",
                "content": "<USER_REQUEST>Instead of that, undo it</USER_REQUEST>",
            },
            {
                "step_index": 9,
                "source": "USER",
                "type": "USER_INPUT",
                "created_at": "2026-04-01T10:02:20Z",
                "content": "<USER_REQUEST>/code-review</USER_REQUEST>",
            },
            {
                "step_index": 10,
                "source": "USER",
                "type": "USER_INPUT",
                "created_at": "2026-04-01T10:02:30Z",
                "content": "<USER_REQUEST>Looks good, ship it</USER_REQUEST>",
            },
        ],
    )
    monkeypatch.setattr(
        "scripts.ingest.extract_native_fork_info",
        lambda cid, conversations_dir=None: ForkInfo(
            forked_from_id="parent-0", fork_step_index=1
        ),
    )
    analysis = analyze_transcript(transcript, cid="cid-fork")
    wm = analysis["workflow_metrics"]
    assert wm["first_repo_edit_step"] == 4
    assert wm["has_plan_artifact"] == 1
    assert wm["swarm_tool_calls"] == 1
    assert wm["post_edit_user_turns"] == 4
    assert wm["post_edit_defects"] == 1
    assert wm["post_edit_reworks"] == 1
    assert wm["post_edit_gates"] == 1
    assert wm["post_edit_approvals"] == 1
    assert wm["verify_cmds"] == 1
    assert wm["verify_passes"] == 1
    assert wm["verify_fails"] == 0
    assert wm["first_verify_passed"] == 1
    assert wm["pre_edit_pairing_seconds"] > 0
    assert wm["post_edit_pairing_seconds"] > 0
    assert round(wm["pre_edit_pairing_seconds"] + wm["post_edit_pairing_seconds"], 2) == analysis["active_pairing_seconds"]
    assert round(wm["pre_edit_agent_seconds"] + wm["post_edit_agent_seconds"], 2) == analysis["active_agent_seconds"]


def test_goldfish_subagent_finalizes_verdict_and_zeroes_pairing_after_lineage(
    tmp_path: Path,
):
    """Existing stub lineage (parent_id + subagent_type) finalizes Goldfish verdict & zeroes pairing."""
    db_path = tmp_path / "analytics.db"
    conn = get_db_connection(db_path)
    init_db(conn)
    conn.execute(
        """
        INSERT INTO conversations (id, title, root_id, depth, total_steps)
        VALUES (?, ?, ?, ?, ?)
        """,
        ("root-1", "Root session", "root-1", 0, 1),
    )
    conn.execute(
        """
        INSERT INTO conversations (id, title, parent_id, root_id, depth, subagent_type, total_steps)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "gf-child-1",
            "Reality check",
            "root-1",
            "root-1",
            1,
            "codebase-reality-goldfish",
            0,
        ),
    )
    conn.commit()

    transcript = _write_jsonl(
        tmp_path / "transcript.jsonl",
        [
            {
                "step_index": 0,
                "source": "USER",
                "type": "USER_INPUT",
                "created_at": "2026-04-01T10:00:00Z",
                "content": "<USER_REQUEST>Audit plan</USER_REQUEST>",
            },
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-04-01T10:00:10Z",
                "content": "",
                "tool_calls": [
                    {
                        "name": "send_message",
                        "args": {
                            "Recipient": "root-1",
                            "Message": (
                                "## Findings\n"
                                "- **[Blocker]** Missing migration column\n"
                                "- **[Major]** Unindexed query\n"
                                "- [Minor] Typo in label"
                            ),
                        },
                    }
                ],
            },
        ],
    )
    analysis = analyze_transcript(transcript, cid="gf-child-1")
    assert analysis.get("subagent_type") is None
    assert analysis["workflow_metrics"]["goldfish_verdict"] is None

    sync_to_sqlite("gf-child-1", "Claude Sonnet 4.6", analysis, db_path=db_path, sync_children=False)
    wm = conn.execute(
        """
        SELECT pre_edit_pairing_seconds, post_edit_pairing_seconds,
               goldfish_verdict, goldfish_blockers, goldfish_majors, goldfish_minors
        FROM workflow_metrics WHERE conversation_id = ?
        """,
        ("gf-child-1",),
    ).fetchone()
    conn.close()

    assert wm["pre_edit_pairing_seconds"] == 0.0
    assert wm["post_edit_pairing_seconds"] == 0.0
    assert wm["goldfish_verdict"] == "blocked"
    assert wm["goldfish_blockers"] == 1
    assert wm["goldfish_majors"] == 1
    assert wm["goldfish_minors"] == 1


def test_ingest_preserves_pending_tool_calls_across_system_and_ephemeral(
    tmp_path: Path,
):
    transcript = _write_jsonl(
        tmp_path / "transcript.jsonl",
        [
            {
                "step_index": 0,
                "source": "USER",
                "type": "USER_INPUT",
                "created_at": "2026-04-01T10:00:00Z",
                "content": "<USER_REQUEST>Run tests</USER_REQUEST>",
            },
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-04-01T10:00:05Z",
                "content": "Running pytest",
                "tool_calls": [
                    {"name": "run_command", "args": {"CommandLine": "pytest -q"}},
                ],
            },
            {
                "step_index": 2,
                "source": "SYSTEM",
                "type": "SYSTEM_MESSAGE",
                "created_at": "2026-04-01T10:00:06Z",
                "content": "[Message] sender=other content=ping",
            },
            {
                "step_index": 3,
                "source": "SYSTEM",
                "type": "EPHEMERAL_MESSAGE",
                "created_at": "2026-04-01T10:00:07Z",
                "content": "Context: 5.0%",
            },
            {
                "step_index": 4,
                "source": "TOOL",
                "type": "GENERIC",
                "created_at": "2026-04-01T10:00:08Z",
                "content": "FAILED\nThe command exited with code 2.",
            },
        ],
    )
    analysis = analyze_transcript(transcript, cid="cid-mid-turn")
    assert analysis is not None
    run_tools = [t for t in analysis["tool_executions"] if t["tool_name"] == "run_command"]
    assert len(run_tools) == 1
    assert run_tools[0]["exit_code"] == 2
    assert run_tools[0]["is_error"] == 1


def test_ingest_pending_bg_tasks_not_hijacked_by_non_bg_tools(tmp_path: Path):
    task_id = "aaaa1111-1111-4111-8111-111111111111/task-1"
    transcript = _write_jsonl(
        tmp_path / "transcript.jsonl",
        [
            {
                "step_index": 0,
                "source": "USER",
                "type": "USER_INPUT",
                "created_at": "2026-04-01T10:00:00Z",
                "content": "<USER_REQUEST>Run bg command</USER_REQUEST>",
            },
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-04-01T10:00:05Z",
                "content": "",
                "tool_calls": [
                    {"name": "run_command", "args": {"CommandLine": "pytest slow/"}},
                    {"name": "manage_task", "args": {"Action": "status", "TaskId": task_id}},
                    {"name": "read_file", "args": {"Path": "/tmp/log.txt"}},
                    {"name": "run_command", "args": {"CommandLine": "echo done"}},
                ],
            },
            {
                "step_index": 2,
                "source": "TOOL",
                "type": "GENERIC",
                "created_at": "2026-04-01T10:00:06Z",
                "content": f"Tool is running as a background task with task id: {task_id}",
            },
            {
                "step_index": 3,
                "source": "TOOL",
                "type": "GENERIC",
                "created_at": "2026-04-01T10:00:07Z",
                "content": f"Tool is running as a background task with task id: {task_id}",
            },
            {
                "step_index": 4,
                "source": "TOOL",
                "type": "GENERIC",
                "created_at": "2026-04-01T10:00:08Z",
                "content": f"Log:\nTool is running as a background task with task id: {task_id}",
            },
            {
                "step_index": 5,
                "source": "TOOL",
                "type": "GENERIC",
                "created_at": "2026-04-01T10:00:09Z",
                "content": (
                    "The command exited with code 0.\n"
                    f"Command output:\nTool is running as a background task with task id: {task_id}"
                ),
            },
            {
                "step_index": 6,
                "source": "SYSTEM",
                "type": "SYSTEM_MESSAGE",
                "created_at": "2026-04-01T10:00:20Z",
                "content": f'Task id "{task_id}" finished with result:\nCommand exited with code 1.',
            },
        ],
    )
    analysis = analyze_transcript(transcript, cid="cid-bg-guard")
    assert analysis is not None
    by_call = {t["call_id"]: t for t in analysis["tool_executions"]}
    assert by_call["1_0"]["exit_code"] == 1
    assert by_call["1_0"]["is_error"] == 1
    assert by_call["1_1"]["exit_code"] is None
    assert by_call["1_2"]["exit_code"] is None
    assert by_call["1_3"]["exit_code"] == 0
    assert by_call["1_3"]["is_error"] == 0


def test_ingest_child_before_parent_race_resyncs_goldfish_and_stops(tmp_path: Path):
    """Goldfish child synced before parent gets verdict & zeroed pairing once parent syncs, without infinite re-sync."""
    from scripts import ingest as ingest_mod

    db_path = tmp_path / "analytics.db"
    brain_dir = tmp_path / "brain"
    root_cid = "1111aaaa-1111-4111-8111-111111111111"
    gf_cid = "2222bbbb-2222-4222-8222-222222222222"

    gf_tx_path = brain_dir / gf_cid / ".system_generated" / "logs" / "transcript.jsonl"
    gf_tx_path.parent.mkdir(parents=True, exist_ok=True)
    gf_tx = _write_jsonl(
        gf_tx_path,
        [
            {
                "step_index": 0,
                "source": "USER",
                "type": "USER_INPUT",
                "created_at": "2026-04-01T10:00:00Z",
                "content": "<USER_REQUEST>Audit plan</USER_REQUEST>",
            },
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-04-01T10:00:30Z",
                "content": "No send_message (will be aborted verdict once lineage exists)",
            },
        ],
    )
    root_tx_path = brain_dir / root_cid / ".system_generated" / "logs" / "transcript.jsonl"
    root_tx_path.parent.mkdir(parents=True, exist_ok=True)
    root_tx = _write_jsonl(
        root_tx_path,
        [
            {
                "step_index": 0,
                "source": "USER",
                "type": "USER_INPUT",
                "created_at": "2026-04-01T09:59:00Z",
                "content": "<USER_REQUEST>Run goldfish</USER_REQUEST>",
            },
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-04-01T09:59:30Z",
                "content": "",
                "tool_calls": [
                    {
                        "name": "invoke_subagent",
                        "args": {
                            "TypeName": "codebase-reality-goldfish",
                            "Role": "Reality Reviewer",
                            "Prompt": "Audit plan",
                        },
                    }
                ],
            },
            {
                "step_index": 2,
                "source": "TOOL",
                "type": "GENERIC",
                "created_at": "2026-04-01T09:59:35Z",
                "content": f"Started subagent conversation_id: {gf_cid}",
            },
        ],
    )

    init_db(db_path)
    # 1. Sync child FIRST (before parent exists)
    gf_analysis = analyze_transcript(gf_tx, cid=gf_cid)
    assert gf_analysis is not None
    sync_to_sqlite(
        gf_cid,
        gf_analysis.get("latest_model", "Claude Sonnet 4.6"),
        gf_analysis,
        db_path=db_path,
        sync_children=False,
        brain_dir=brain_dir,
    )

    with get_db_connection(db_path) as conn:
        wm_before = conn.execute(
            "SELECT goldfish_verdict, pre_edit_pairing_seconds FROM workflow_metrics WHERE conversation_id = ?",
            (gf_cid,),
        ).fetchone()
        assert wm_before["goldfish_verdict"] is None
        assert wm_before["pre_edit_pairing_seconds"] > 0.0

    # 2. Sync parent dispatching that child -> should re-sync child and populate goldfish_verdict='aborted'
    root_analysis = analyze_transcript(root_tx, cid=root_cid)
    assert root_analysis is not None
    sync_to_sqlite(
        root_cid,
        root_analysis.get("latest_model", "Claude Sonnet 4.6"),
        root_analysis,
        db_path=db_path,
        sync_children=True,
        brain_dir=brain_dir,
    )

    with get_db_connection(db_path) as conn:
        wm_after = conn.execute(
            """
            SELECT goldfish_verdict, pre_edit_pairing_seconds, post_edit_pairing_seconds
            FROM workflow_metrics WHERE conversation_id = ?
            """,
            (gf_cid,),
        ).fetchone()
        assert wm_after["goldfish_verdict"] == "aborted"
        assert wm_after["pre_edit_pairing_seconds"] == 0.0
        assert wm_after["post_edit_pairing_seconds"] == 0.0

        # 3. Second call to _sync_stale_fleet_children must NOT re-sync once goldfish_verdict is populated
        synced_again = ingest_mod._sync_stale_fleet_children(
            conn, root_id=root_cid, current_cid=root_cid, brain_dir=brain_dir
        )
        assert synced_again == 0


def test_ingest_disqualifies_append_only_when_legacy_call_id_is_null(tmp_path: Path):
    db_path = tmp_path / "analytics.db"
    init_db(db_path)
    cid = "cccc3333-3333-4333-8333-333333333333"
    task_id = f"{cid}/task-5"

    rows_initial = [
        {
            "step_index": 0,
            "source": "USER",
            "type": "USER_INPUT",
            "created_at": "2026-04-01T10:00:00Z",
            "content": "<USER_REQUEST>Run bg</USER_REQUEST>",
        },
        {
            "step_index": 1,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-04-01T10:00:05Z",
            "content": "",
            "tool_calls": [
                {"name": "run_command", "args": {"CommandLine": "pytest tests/"}},
            ],
        },
        {
            "step_index": 2,
            "source": "TOOL",
            "type": "GENERIC",
            "created_at": "2026-04-01T10:00:06Z",
            "content": f"Tool is running as a background task with task id: {task_id}",
        },
    ]
    tx = _write_jsonl(tmp_path / "transcript.jsonl", rows_initial)
    analysis1 = analyze_transcript(tx, cid=cid)
    assert analysis1 is not None
    sync_to_sqlite(cid, "Claude Sonnet 4.6", analysis1, db_path=db_path, sync_children=False)

    # Simulate legacy pre-migration row with call_id = NULL
    with get_db_connection(db_path) as conn:
        conn.execute(
            "UPDATE tool_executions SET call_id = NULL WHERE conversation_id = ?",
            (cid,),
        )
        conn.commit()

    # Append background task completion step
    rows_initial.append(
        {
            "step_index": 3,
            "source": "SYSTEM",
            "type": "SYSTEM_MESSAGE",
            "created_at": "2026-04-01T10:00:20Z",
            "content": f'Task id "{task_id}" finished with result:\nCommand exited with code 0.',
        }
    )
    tx = _write_jsonl(tmp_path / "transcript.jsonl", rows_initial)
    analysis2 = analyze_transcript(tx, cid=cid)
    assert analysis2 is not None
    sync_to_sqlite(cid, "Claude Sonnet 4.6", analysis2, db_path=db_path, sync_children=False)

    with get_db_connection(db_path) as conn:
        te = conn.execute(
            "SELECT call_id, exit_code, is_error FROM tool_executions WHERE conversation_id = ?",
            (cid,),
        ).fetchone()
        assert te["call_id"] == "1_0"
        assert te["exit_code"] == 0
        assert te["is_error"] == 0


def test_sync_to_sqlite_body_computes_fallback_velocity_for_standalone_goldfish(
    tmp_path: Path,
):
    from scripts import ingest as ingest_mod

    db_path = tmp_path / "analytics.db"
    init_db(db_path)
    cid = "dddd4444-4444-4444-8444-444444444444"
    analysis = {
        "title": "Standalone Goldfish",
        "start_time": "2026-04-01T10:00:00Z",
        "end_time": "2026-04-01T10:00:30Z",
        "total_chars": 19000,
        "duration_seconds": 30.0,
        "total_tokens": 5000,
        "active_context_tokens": 5000,
        "billed_input_tokens": 4000,
        "billed_output_tokens": 1000,
        "active_agent_seconds": 10.0,
        "active_pairing_seconds": 20.0,
        "subagent_type": "strategic-goldfish",
        "parent_id": None,
        "subagent_role": None,
        "depth": 0,
        "send_message_texts": ["## Findings\nLGTM\n"],
        "steps": [],
        "parsed_blocks": [],
        "tool_executions": [],
        "workflow_metrics": {
            "pre_edit_pairing_seconds": 20.0,
            "post_edit_pairing_seconds": 0.0,
            "pre_edit_agent_seconds": 10.0,
            "post_edit_agent_seconds": 0.0,
        },
        # Intentionally omit "velocity" to verify elif branch is attached to subagent if
    }
    with get_db_connection(db_path) as conn:
        ingest_mod._sync_to_sqlite_body(
            conn,
            cid,
            "Claude Sonnet 4.6",
            analysis,
            attach_profile=False,
            sync_children=False,
        )
    assert isinstance(analysis.get("velocity"), dict)
    assert analysis["velocity"].get("active_context_tpm", 0) > 0











