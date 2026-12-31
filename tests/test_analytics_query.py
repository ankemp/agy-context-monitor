"""
Tests for CLI Analytics Integration (scripts/analytics_query.py)
----------------------------------------------------------------
Covers --quota, --cid / --conversation, --summary quota status, --report markdown table,
and clean markdown/output invariant (zero emojis in quota output & report).
"""

from __future__ import annotations

import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pytest
from context_monitor.db import get_db_connection, init_db, upsert_quota_state

# Ensure scripts directory is importable
_root = Path(__file__).resolve().parent.parent
if str(_root / "scripts") not in sys.path:
    sys.path.insert(0, str(_root / "scripts"))

import analytics_query  # noqa: E402


EMOJI_PATTERN = re.compile(
    r"[\U0001F600-\U0001F64F"  # Emoticons
    r"\U0001F300-\U0001F5FF"  # Misc Symbols and Pictographs
    r"\U0001F680-\U0001F6FF"  # Transport and Map
    r"\U0001F700-\U0001F77F"  # Alchemical Symbols
    r"\U0001F780-\U0001F7FF"  # Geometric Shapes Extended
    r"\U0001F800-\U0001F8FF"  # Supplemental Arrows-C
    r"\U0001F900-\U0001F9FF"  # Supplemental Symbols and Pictographs
    r"\U0001FA00-\U0001FA6F"  # Chess Symbols
    r"\U0001FA70-\U0001FAFF"  # Symbols and Pictographs Extended-A
    r"\U00002702-\U000027B0"  # Dingbats
    r"]+",
    flags=re.UNICODE,
)


@pytest.fixture
def analytics_test_db(tmp_path: Path):
    """Creates a temporary test database populated with conversations, steps, and quota state."""
    db_file = tmp_path / "test_analytics.db"
    init_db(db_file)
    now_iso = datetime.now(timezone.utc).isoformat()
    with get_db_connection(db_file) as conn:
        upsert_quota_state(
            conn,
            [
                {
                    "bucket_id": "gemini-weekly",
                    "group_name": "Gemini Models",
                    "window": "weekly",
                    "remaining_fraction": 0.85,
                    "reset_time": "2026-10-21T02:27:22Z",
                    "calibrated_capacity": 700.0,
                    "fetched_at": now_iso,
                },
                {
                    "bucket_id": "gemini-5h",
                    "group_name": "Gemini Models",
                    "window": "5h",
                    "remaining_fraction": 0.90,
                    "reset_time": "2026-10-14T18:00:00Z",
                    "calibrated_capacity": 250.0,
                    "fetched_at": now_iso,
                },
                {
                    "bucket_id": "3p-weekly",
                    "group_name": "Claude and GPT models",
                    "window": "weekly",
                    "remaining_fraction": 0.95,
                    "reset_time": "2026-10-21T02:27:22Z",
                    "calibrated_capacity": 200.0,
                    "fetched_at": now_iso,
                },
                {
                    "bucket_id": "3p-5h",
                    "group_name": "Claude and GPT models",
                    "window": "5h",
                    "remaining_fraction": 0.98,
                    "reset_time": "2026-10-14T18:00:00Z",
                    "calibrated_capacity": 70.0,
                    "fetched_at": now_iso,
                },
            ],
        )

        conn.execute(
            """
            INSERT INTO conversations (
                id, title, project, model_name, created_at, updated_at,
                total_steps, total_tokens, billed_cost, billed_input_tokens, billed_output_tokens,
                parent_id, root_id, depth, subagent_role, subagent_type
            ) VALUES (
                'test-conv-root', 'Primary Analytics Task', 'agy-monitor', 'Gemini 3.8 Flash (High)',
                '2026-10-14T10:00:00Z', '2026-10-14T10:30:00Z',
                10, 60000, 7.00, 50000, 10000,
                NULL, 'test-conv-root', 0, NULL, NULL
            )
            """
        )
        conn.execute(
            """
            INSERT INTO conversations (
                id, title, project, model_name, created_at, updated_at,
                total_steps, total_tokens, billed_cost, billed_input_tokens, billed_output_tokens,
                parent_id, root_id, depth, subagent_role, subagent_type
            ) VALUES (
                'test-conv-sub', 'Worker Subagent 1', 'agy-monitor', 'Gemini 3.8 Flash (High)',
                '2026-10-14T10:05:00Z', '2026-10-14T10:25:00Z',
                5, 20000, 3.50, 15000, 5000,
                'test-conv-root', 'test-conv-root', 1, 'coding-worker', 'subagent'
            )
            """
        )

        for idx in range(1, 4):
            conn.execute(
                """
                INSERT INTO steps (
                    conversation_id, step_index, created_at, source, step_type,
                    category, activity, tool_or_source, est_tokens, thinking_tokens,
                    phase, model_name, billed_cost, billed_input_tokens, billed_output_tokens
                ) VALUES (?, ?, '2026-10-14T10:00:00Z', 'assistant', 'PLANNER_RESPONSE',
                          'Agent Reasoning & Text', 'Reasoning', 'Planner', 5000, 500,
                          'execution', 'Gemini 3.8 Flash (High)', ?, 4000, 1000)
                """,
                ("test-conv-root", idx, 2.0 * idx),
            )
        conn.commit()
    return db_file


def test_print_quota_global(analytics_test_db: Path, capsys: pytest.CaptureFixture):
    """Verifies print_quota without cid outputs bucket status, capacities, countdowns, and top sessions."""
    with patch(
        "context_monitor.quota.discover_language_server_credentials",
        return_value=(None, None),
    ):
        with get_db_connection(analytics_test_db) as conn:
            analytics_query.print_quota(conn, cid=None)

    captured = capsys.readouterr().out
    assert "ANTIGRAVITY SUBSCRIPTION QUOTA & RATE LIMIT STATUS" in captured
    assert "Gemini Weekly Quota" in captured
    assert "Gemini 5-Hour Quota" in captured
    assert "Claude/3P Weekly Quota" in captured
    assert "Claude/3P 5-Hour Quota" in captured
    assert "85.0% remaining" in captured
    assert "90.0% remaining" in captured
    assert "Cap: $700.0" in captured
    assert "Top 5 Sessions by Quota Impact:" in captured
    assert "test-conv-root" in captured

    # Invariant: No decorative emojis in quota CLI output
    assert not EMOJI_PATTERN.search(captured), (
        "CLI quota output must not contain decorative emojis"
    )


def test_print_quota_conversation(
    analytics_test_db: Path, capsys: pytest.CaptureFixture
):
    """Verifies print_quota with cid outputs session, subagent, and turn % breakdown."""
    with patch(
        "context_monitor.quota.discover_language_server_credentials",
        return_value=(None, None),
    ):
        with get_db_connection(analytics_test_db) as conn:
            analytics_query.print_quota(conn, cid="test-conv-root")

    captured = capsys.readouterr().out
    assert "CONVERSATION QUOTA BREAKDOWN: test-conv-root" in captured
    assert "Primary Analytics Task" in captured
    assert "Session Weekly Quota Used" in captured
    assert "Session 5-Hour Quota Used" in captured
    assert "Subagent Fleet Impact" in captured
    assert "Total Fleet Weekly Quota" in captured
    assert "Max Single Turn Impact" in captured
    assert "Avg Turn Impact" in captured
    assert "LIVE SUBSCRIPTION BUCKET STATUS" in captured
    assert "SUBAGENT BREAKDOWN:" in captured
    assert "test-conv-sub" in captured
    assert "coding-worker" in captured
    assert "TOP 5 EXPENSIVE TURNS:" in captured

    # Exact numbers: Session cost $7.0 / $700.0 = 1.0000%
    assert "1.0000%" in captured
    # Subagent cost $3.5 / $700.0 = 0.5000%
    assert "0.5000%" in captured
    # Fleet cost $10.5 / $700.0 = 1.5000%
    assert "1.5000%" in captured

    # Invariant: Clean output (no emojis)
    assert not EMOJI_PATTERN.search(captured), (
        "Conversation quota output must not contain emojis"
    )


def test_print_quota_prefix_matching(
    analytics_test_db: Path, capsys: pytest.CaptureFixture
):
    """Verifies print_quota matches UUID prefixes like 'test-conv-r'."""
    with patch(
        "context_monitor.quota.discover_language_server_credentials",
        return_value=(None, None),
    ):
        with get_db_connection(analytics_test_db) as conn:
            analytics_query.print_quota(conn, cid="test-conv-r")

    captured = capsys.readouterr().out
    assert "CONVERSATION QUOTA BREAKDOWN: test-conv-root" in captured


def test_print_quota_not_found(analytics_test_db: Path, capsys: pytest.CaptureFixture):
    """Verifies print_quota handles nonexistent cid gracefully."""
    with patch(
        "context_monitor.quota.discover_language_server_credentials",
        return_value=(None, None),
    ):
        with get_db_connection(analytics_test_db) as conn:
            analytics_query.print_quota(conn, cid="nonexistent-id-999")

    captured = capsys.readouterr().out
    assert "Conversation 'nonexistent-id-999' not found in database." in captured


def test_print_summary_includes_quota(
    analytics_test_db: Path, capsys: pytest.CaptureFixture
):
    """Verifies print_summary outputs Gemini and Claude/3P weekly and 5h quota lines."""
    with patch(
        "context_monitor.quota.discover_language_server_credentials",
        return_value=(None, None),
    ):
        with get_db_connection(analytics_test_db) as conn:
            analytics_query.print_summary(conn)

    captured = capsys.readouterr().out
    assert "Gemini Weekly Quota" in captured
    assert "Gemini 5-Hour Quota" in captured
    assert "Claude/3P Weekly Quota" in captured
    assert "Claude/3P 5-Hour Quota" in captured
    assert "85.0% remaining" in captured
    assert "Cap: $700.0" in captured


def test_generate_global_report_quota_section(analytics_test_db: Path, tmp_path: Path):
    """Verifies generate_global_report produces Section 5 with clean Markdown table."""
    report_file = tmp_path / "global_analytics.md"
    with patch(
        "context_monitor.quota.discover_language_server_credentials",
        return_value=(None, None),
    ):
        with get_db_connection(analytics_test_db) as conn:
            analytics_query.generate_global_report(conn, output_path=report_file)

    assert report_file.exists()
    content = report_file.read_text(encoding="utf-8")

    assert "## 5. Subscription Quotas & Rate Limits" in content
    assert (
        "| Quota Bucket | Window | Remaining % | Reset Countdown | Calibrated Capacity |"
        in content
    )
    assert "| Gemini Models | Weekly | 85.0% |" in content
    assert "$700.00" in content
    assert "| Claude / 3P Models | Weekly | 95.0% |" in content
    assert "$200.00" in content

    # Clean markdown invariant: verify Section 5 contains no emojis
    section5 = content.split("## 5. Subscription Quotas & Rate Limits")[-1]
    assert not EMOJI_PATTERN.search(section5), (
        "Report Section 5 must not contain decorative emojis"
    )


def test_main_cli_dispatch(analytics_test_db: Path, capsys: pytest.CaptureFixture):
    """Verifies main() CLI argument parsing and dispatch for --quota and --cid."""
    with (
        patch(
            "context_monitor.quota.discover_language_server_credentials",
            return_value=(None, None),
        ),
        patch("analytics_query.DEFAULT_DB_PATH", analytics_test_db),
        patch(
            "analytics_query.get_db_connection",
            lambda: get_db_connection(analytics_test_db),
        ),
    ):
        # 1. Test --quota
        with patch.object(sys, "argv", ["analytics_query.py", "--quota"]):
            analytics_query.main()
        out1 = capsys.readouterr().out
        assert "ANTIGRAVITY SUBSCRIPTION QUOTA & RATE LIMIT STATUS" in out1

        # 2. Test --quota --cid
        with patch.object(
            sys, "argv", ["analytics_query.py", "--quota", "--cid", "test-conv-root"]
        ):
            analytics_query.main()
        out2 = capsys.readouterr().out
        assert "CONVERSATION QUOTA BREAKDOWN: test-conv-root" in out2

        # 3. Test --cid alone
        with patch.object(
            sys, "argv", ["analytics_query.py", "--cid", "test-conv-root"]
        ):
            analytics_query.main()
        out3 = capsys.readouterr().out
        assert "CONVERSATION QUOTA BREAKDOWN: test-conv-root" in out3


def test_quota_capacity_defaults_fallback(
    tmp_path: Path, capsys: pytest.CaptureFixture
):
    """Verifies that uncalibrated/fallback quota states use canonical settings defaults (672, 236.7, 200, 70)."""
    db_file = tmp_path / "test_uncalibrated.db"
    init_db(db_file)
    with patch(
        "context_monitor.quota.discover_language_server_credentials",
        return_value=(None, None),
    ):
        with get_db_connection(db_file) as conn:
            analytics_query.print_quota(conn, cid=None)
            out_quota = capsys.readouterr().out
            assert "Cap: $672.0" in out_quota
            assert "Cap: $236.7" in out_quota
            assert "Cap: $200.0" in out_quota
            assert "Cap: $70.0" in out_quota
            assert "Cap: $48.0" not in out_quota
            assert "Cap: $168.0" not in out_quota
            assert "Cap: $12.0" not in out_quota

            analytics_query.print_summary(conn)
            out_summary = capsys.readouterr().out
            assert "[Cap: $672.0]" in out_summary
            assert "[Cap: $236.7]" in out_summary
            assert "[Cap: $200.0]" in out_summary
            assert "[Cap: $70.0]" in out_summary

            report_file = tmp_path / "fallback_report.md"
            analytics_query.generate_global_report(conn, output_path=report_file)
            report_text = report_file.read_text(encoding="utf-8")
            assert "$672.00" in report_text
            assert "$236.70" in report_text
            assert "$200.00" in report_text
            assert "$70.00" in report_text
            assert "$48.00" not in report_text
            assert "$168.00" not in report_text
            assert "$12.00" not in report_text


def test_project_weekly_quota_summary_and_report(
    analytics_test_db: Path, tmp_path: Path, capsys: pytest.CaptureFixture
):
    """Verifies that both --summary and --report include % Wk Quota for projects with proper weekly window filtering."""
    with patch(
        "context_monitor.quota.discover_language_server_credentials",
        return_value=(None, None),
    ):
        with get_db_connection(analytics_test_db) as conn:
            # Add a second project with an old conversation ($50) and a recent same-day space conversation ($3.50)
            conn.execute(
                """
                INSERT INTO conversations (
                    id, title, project, model_name, created_at, updated_at,
                    total_steps, total_tokens, billed_cost
                ) VALUES (
                    'conv-legacy-old', 'Old Task', 'legacy-proj', 'Gemini 3.8 Flash',
                    '2026-09-01T10:00:00Z', '2026-09-01T10:10:00Z', 5, 20000, 50.00
                )
                """
            )
            conn.execute(
                """
                INSERT INTO conversations (
                    id, title, project, model_name, created_at, updated_at,
                    total_steps, total_tokens, billed_cost
                ) VALUES (
                    'conv-legacy-new', 'New Task Space Time', 'legacy-proj', 'Gemini 3.8 Flash',
                    '2026-10-14 05:00:00', '2026-10-14 05:10:00', 5, 20000, 3.50
                )
                """
            )
            # Align steps with conversation billed_cost for step-level weekly aggregation
            conn.execute(
                "UPDATE steps SET billed_cost = CASE step_index WHEN 1 THEN 1.0 WHEN 2 THEN 2.0 ELSE 4.0 END WHERE conversation_id = 'test-conv-root'"
            )
            conn.executemany(
                """
                INSERT INTO steps (
                    conversation_id, step_index, created_at, source, step_type,
                    category, activity, tool_or_source, est_tokens, thinking_tokens,
                    phase, model_name, billed_cost, billed_input_tokens, billed_output_tokens
                ) VALUES (?, 1, ?, 'assistant', 'PLANNER_RESPONSE',
                          'Agent Reasoning & Text', 'Reasoning', 'Planner', 5000, 500,
                          'execution', ?, ?, 4000, 1000)
                """,
                [
                    ("test-conv-sub", "2026-10-14T10:05:00Z", "Gemini 3.8 Flash (High)", 3.50),
                    ("conv-legacy-old", "2026-09-01T10:00:00Z", "Gemini 3.8 Flash", 50.00),
                    ("conv-legacy-new", "2026-10-14 05:00:00", "Gemini 3.8 Flash", 3.50),
                ],
            )
            conn.commit()

            # 1. Test print_summary
            analytics_query.print_summary(conn)
            out_summary = capsys.readouterr().out
            assert "[4] Cost & Context by Project:" in out_summary
            assert "% Wk Quota" in out_summary
            # Project 'agy-monitor' cost is $10.50, weekly is $10.50, capacity is $700.0 => 1.50%
            assert "1.50%" in out_summary
            assert "agy-monitor" in out_summary
            # Project 'legacy-proj' total cost is $53.50, but weekly is $3.50 => 0.50%
            assert "0.50%" in out_summary
            assert "legacy-proj" in out_summary
            assert "$53.50" in out_summary

            # 2. Test generate_global_report
            report_file = tmp_path / "global_analytics.md"
            analytics_query.generate_global_report(conn, output_path=report_file)
            content = report_file.read_text(encoding="utf-8")

            assert "## 6. Cost & Context by Project" in content
            assert (
                "| Project | Cost | % Wk Quota | Share | Sessions | Tokens |" in content
            )
            assert "| `agy-monitor` | $10.50 | 1.50% |" in content
            assert "| `legacy-proj` | $53.50 | 0.50% |" in content
            assert not EMOJI_PATTERN.search(content)


def test_print_velocity_force_multiplier(tmp_path: Path, capsys: pytest.CaptureFixture):
    """Verifies print_velocity includes Force Multiplier, effective hours, and zero division guards."""
    db_file = tmp_path / "test_velocity.db"
    init_db(db_file)
    with get_db_connection(db_file) as conn:
        # Standard case:
        # pairing_sec = 3600 (1h), agent_sec = 1800 (30m)
        # 20 view_file (600s), 40 run_command (1800s), 40 write_to_file (4800s) => saved_sec = 7200s (2h)
        # effective_output = 3600 + 1800 + 7200 = 12600s = 3.5h
        # denominator = 3600s => force_multiplier = 12600 / 3600 = 3.5x
        # pairing_dur = 1h 0m
        conn.execute(
            """
            INSERT INTO conversations (
                id, title, active_pairing_seconds, active_agent_seconds, total_steps, total_tokens,
                user_prompts, tool_calls_count, lines_written, lines_edited, failed_tool_calls
            ) VALUES (
                'conv_vel', 'Velocity Test', 3600.0, 1800.0, 100, 10000,
                10, 100, 500, 200, 5
            )
            """
        )
        for i in range(20):
            conn.execute(
                "INSERT INTO tool_executions (conversation_id, step_index, tool_name) VALUES ('conv_vel', ?, 'view_file')",
                (i,),
            )
        for i in range(40):
            conn.execute(
                "INSERT INTO tool_executions (conversation_id, step_index, tool_name) VALUES ('conv_vel', ?, 'run_command')",
                (20 + i,),
            )
        for i in range(40):
            conn.execute(
                "INSERT INTO tool_executions (conversation_id, step_index, tool_name) VALUES ('conv_vel', ?, 'write_to_file')",
                (60 + i,),
            )
        conn.commit()

        analytics_query.print_velocity(conn)
        captured = capsys.readouterr().out
        assert "Force Multiplier" in captured
        assert "3.5x" in captured
        assert "(3.5h effective output / 1h 0m active pairing)" in captured
        assert "Human Pairing Time (Inter-Turn)      : 1h 0m" in captured
        assert "Agent Work Time (Root + Subagent Fleet): 30m" in captured
        assert (
            "Est. Dev Time Saved (Tool Execution) : ~2 engineering hours saved to date"
            in captured
        )
        assert "Effective Output Hours               : 3.5h" in captured

    # Edge case: zero pairing and zero agent seconds (no division by zero)
    db_zero = tmp_path / "test_velocity_zero.db"
    init_db(db_zero)
    with get_db_connection(db_zero) as conn:
        conn.execute(
            """
            INSERT INTO conversations (
                id, title, active_pairing_seconds, active_agent_seconds, total_steps, total_tokens,
                user_prompts, tool_calls_count
            ) VALUES (
                'conv_zero', 'Zero Test', 0.0, 0.0, 10, 1000, 2, 5
            )
            """
        )
        conn.commit()
        analytics_query.print_velocity(conn)
        out_zero = capsys.readouterr().out
        assert "Force Multiplier" in out_zero
        assert "1.0x (0.0h effective output / 0m active pairing)" in out_zero

    # Fallback: active_pairing_seconds = 0 but active_agent_seconds = 3600
    db_agent = tmp_path / "test_velocity_agent.db"
    init_db(db_agent)
    with get_db_connection(db_agent) as conn:
        conn.execute(
            """
            INSERT INTO conversations (
                id, title, active_pairing_seconds, active_agent_seconds, total_steps, total_tokens,
                user_prompts, tool_calls_count
            ) VALUES (
                'conv_agent', 'Agent Fallback', 0.0, 3600.0, 10, 1000, 2, 30
            )
            """
        )
        for i in range(30):
            conn.execute(
                "INSERT INTO tool_executions (conversation_id, step_index, tool_name) VALUES ('conv_agent', ?, 'write_to_file')",
                (i,),
            )
        conn.commit()
        analytics_query.print_velocity(conn)
        out_agent = capsys.readouterr().out
        # saved_sec = 30 * 120 = 3600. baseline = 3600. multiplier = 1.0 + (3600/3600) = 2.0x
        # effective_hours = (3600 + 3600) / 3600 = 2.0h. pairing_dur = format_duration(3600) = 1h 0m
        assert "Force Multiplier" in out_agent
        assert "2.0x (2.0h effective output / 1h 0m active pairing)" in out_agent

    # Edge case: negative pairing and agent seconds (sanitized to 0m, no negative hours)
    db_neg = tmp_path / "test_velocity_neg.db"
    init_db(db_neg)
    with get_db_connection(db_neg) as conn:
        conn.execute(
            """
            INSERT INTO conversations (
                id, title, active_pairing_seconds, active_agent_seconds, total_steps, total_tokens,
                user_prompts, tool_calls_count
            ) VALUES (
                'conv_neg', 'Neg Test', -100.0, -50.0, 10, 1000, 2, 5
            )
            """
        )
        conn.commit()
        analytics_query.print_velocity(conn)
        out_neg = capsys.readouterr().out
        assert "Force Multiplier" in out_neg
        assert "1.0x (0.0h effective output / 0m active pairing)" in out_neg
        assert (
            "Agent Work Time (Root + Subagent Fleet): 0m of pure LLM execution"
            in out_neg
        )

    # Case: positive pairing time but zero saved seconds (multiplier = (3600 + 1800) / 3600 = 1.5x)
    db_no_tools = tmp_path / "test_velocity_no_tools.db"
    init_db(db_no_tools)
    with get_db_connection(db_no_tools) as conn:
        conn.execute(
            """
            INSERT INTO conversations (
                id, title, active_pairing_seconds, active_agent_seconds, total_steps, total_tokens,
                user_prompts, tool_calls_count
            ) VALUES (
                'conv_notools', 'No Tools', 3600.0, 1800.0, 10, 1000, 2, 0
            )
            """
        )
        conn.commit()
        analytics_query.print_velocity(conn)
        out_no_tools = capsys.readouterr().out
        assert "1.5x (1.5h effective output / 1h 0m active pairing)" in out_no_tools


def test_format_duration_edge_cases():
    """Verifies format_duration handles negative, zero, and standard durations properly."""
    assert analytics_query.format_duration(0) == "0m"
    assert analytics_query.format_duration(-10) == "0m"
    assert analytics_query.format_duration(-50.0) == "0m"
    assert analytics_query.format_duration(-3600.0) == "0m"
    assert analytics_query.format_duration(1800) == "30m"
    assert analytics_query.format_duration(3600) == "1h 0m"
    assert analytics_query.format_duration(3665) == "1h 1m"


def test_generate_global_report_force_multiplier(tmp_path: Path):
    """Verifies generate_global_report includes Force Multiplier in header block without decorative emojis."""
    db_file = tmp_path / "test_report_fm.db"
    init_db(db_file)
    with get_db_connection(db_file) as conn:
        conn.execute(
            """
            INSERT INTO conversations (
                id, title, active_pairing_seconds, active_agent_seconds, total_steps, total_tokens
            ) VALUES (
                'conv_fm', 'FM Report Test', 1800.0, 900.0, 20, 2000
            )
            """
        )
        for i in range(30):
            conn.execute(
                "INSERT INTO tool_executions (conversation_id, step_index, tool_name) VALUES ('conv_fm', ?, 'replace_file_content')",
                (i,),
            )
        conn.commit()

        report_file = tmp_path / "global_analytics_fm.md"
        with patch(
            "context_monitor.quota.discover_language_server_credentials",
            return_value=(None, None),
        ):
            analytics_query.generate_global_report(conn, output_path=report_file)

        assert report_file.exists()
        content = report_file.read_text(encoding="utf-8")
        assert "> **Force Multiplier**: **3.5x effective output**" in content
        assert "> **Human Pairing Time (Inter-Turn)**: 30m" in content
        assert "> **Agent Work Time (Root + Subagent Fleet)**: 15m" in content
        assert "> **Est. Dev Time Saved (Tool Execution)**: ~1 hours (1h 0m)" in content
        assert "> **Effective Output Hours**: **1.8h**" in content
        # Clean markdown invariant across the entire report
        assert not EMOJI_PATTERN.search(content), (
            "Markdown report must not contain decorative emojis"
        )


def test_print_summary_force_multiplier_and_labels(
    tmp_path: Path, capsys: pytest.CaptureFixture
):
    """Verifies print_summary outputs updated Force Multiplier and timing labels."""
    db_file = tmp_path / "test_summary_fm.db"
    init_db(db_file)
    with patch(
        "context_monitor.quota.discover_language_server_credentials",
        return_value=(None, None),
    ):
        with get_db_connection(db_file) as conn:
            conn.execute(
                """
                INSERT INTO conversations (
                    id, title, active_pairing_seconds, active_agent_seconds, total_steps, total_tokens,
                    user_prompts, tool_calls_count
                ) VALUES (
                    'conv_sum', 'Summary Test', 3600.0, 1800.0, 10, 1000, 2, 40
                )
                """
            )
            for i in range(40):
                conn.execute(
                    "INSERT INTO tool_executions (conversation_id, step_index, tool_name) VALUES ('conv_sum', ?, 'write_to_file')",
                    (i,),
                )
            conn.commit()

            analytics_query.print_summary(conn)
            captured = capsys.readouterr().out
            # 3600s pairing + 1800s agent + 4800s saved (40 * 120) = 10200s (2.833h -> 2.8h)
            # Force Multiplier = 10200 / 3600 = 2.8333 -> 2.8x
            assert "Human Pairing Time (Inter-Turn): 1h 0m" in captured
            assert "Agent Work Time (Root + Fleet): 30m" in captured
            assert (
                "Force Multiplier            : 2.8x (2.8h effective output / 1h 0m active pairing)"
                in captured
            )


def test_ingest_and_backfill_subagent_zero_pairing(tmp_path: Path):
    """Verifies that both ingest.py and backfill_analytics.py enforce active_pairing_seconds = 0.0 for subagents."""
    import json
    import ingest
    import backfill_analytics as backfill

    db_file = tmp_path / "test_subagent_zero.db"
    init_db(db_file)
    with get_db_connection(db_file) as conn:
        conn.execute(
            "INSERT INTO conversations (id, title) VALUES ('root-123', 'Root Task')"
        )
        conn.commit()

    # 1. ingest.sync_to_sqlite: even if analysis had pairing seconds, subagent resolution forces 0.0
    analysis = {
        "title": "Subagent Worker",
        "start_time": "2026-10-23T10:00:00Z",
        "end_time": "2026-10-23T10:10:00Z",
        "duration_seconds": 600.0,
        "active_agent_seconds": 300.0,
        "active_pairing_seconds": 250.0,  # Erroneous pairing time
        "total_chars": 1000,
        "total_tokens": 250,
        "steps": [],
        "parent_id": "root-123",
        "subagent_role": "DeepCoder",
    }
    ingest.sync_to_sqlite("sub-456", "Gemini Pro", analysis, db_path=db_file)
    with get_db_connection(db_file) as conn:
        row = conn.execute(
            "SELECT active_pairing_seconds, active_agent_seconds FROM conversations WHERE id = 'sub-456'"
        ).fetchone()
        assert row["active_pairing_seconds"] == 0.0
        assert row["active_agent_seconds"] == 300.0

    # 2. backfill_analytics parse_conversation & Pass 2
    root_conv_dir = tmp_path / "brain" / "root-conv"
    (root_conv_dir / ".system_generated" / "logs").mkdir(parents=True)
    with open(
        root_conv_dir / ".system_generated" / "logs" / "transcript.jsonl", "w"
    ) as f:
        f.write(
            json.dumps(
                {
                    "step_index": 1,
                    "type": "USER_INPUT",
                    "created_at": "2026-10-23T10:00:00Z",
                    "content": "Hello",
                    "characters": 5,
                }
            )
            + "\n"
        )
        f.write(
            json.dumps(
                {
                    "step_index": 2,
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-10-23T10:00:10Z",
                    "content": "Hi",
                    "est_tokens": 10,
                }
            )
            + "\n"
        )

    sub_conv_dir = tmp_path / "brain" / "sub-conv"
    (sub_conv_dir / ".system_generated" / "logs").mkdir(parents=True)
    with open(
        sub_conv_dir / ".system_generated" / "logs" / "transcript.jsonl", "w"
    ) as f:
        f.write(
            json.dumps(
                {
                    "step_index": 1,
                    "type": "SYSTEM_MESSAGE",
                    "created_at": "2026-10-23T10:00:10Z",
                    "content": "[Message] timestamp=2026-10-23T10:00:10Z sender=root-conv recipient=sub-conv\nDo work",
                }
            )
            + "\n"
        )
        f.write(
            json.dumps(
                {
                    "step_index": 2,
                    "type": "USER_INPUT",
                    "created_at": "2026-10-23T10:00:15Z",
                    "content": "Sub-prompt",
                    "characters": 10,
                }
            )
            + "\n"
        )
        f.write(
            json.dumps(
                {
                    "step_index": 3,
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-10-23T10:00:25Z",
                    "content": "Done",
                    "est_tokens": 20,
                }
            )
            + "\n"
        )

    # Ingest transcript analysis
    parsed_root = ingest.analyze_transcript(root_conv_dir)
    assert parsed_root["active_pairing_seconds"] > 0.0
    parsed_sub = ingest.analyze_transcript(sub_conv_dir)
    assert parsed_sub["active_pairing_seconds"] == 0.0
    assert parsed_sub["parent_id"] == "root-conv"

    # Backfill
    backfill_db = tmp_path / "backfill.db"
    backfill.run_backfill(brain_dir=tmp_path / "brain", db_path=backfill_db)
    with get_db_connection(backfill_db) as conn:
        r_row = conn.execute(
            "SELECT active_pairing_seconds FROM conversations WHERE id = 'root-conv'"
        ).fetchone()
        assert r_row["active_pairing_seconds"] > 0.0
        s_row = conn.execute(
            "SELECT active_pairing_seconds FROM conversations WHERE id = 'sub-conv'"
        ).fetchone()
        assert s_row["active_pairing_seconds"] == 0.0


def test_ingest_dispatched_subagent_prior_pairing_reset(tmp_path: Path):
    """Verifies that when a child subagent is ingested BEFORE its parent, parent sync resets child's pairing seconds."""
    import ingest

    db_file = tmp_path / "test_out_of_order_sub.db"
    init_db(db_file)

    # 1. Child ingests first standalone (no parent known yet)
    child_analysis = {
        "title": "Subagent Standalone",
        "start_time": "2026-10-23T10:00:00Z",
        "end_time": "2026-10-23T10:10:00Z",
        "duration_seconds": 600.0,
        "active_agent_seconds": 300.0,
        "active_pairing_seconds": 200.0,
        "total_chars": 1000,
        "total_tokens": 250,
        "steps": [],
        "parent_id": None,
        "subagent_role": None,
    }
    ingest.sync_to_sqlite("child-sub", "Gemini Pro", child_analysis, db_path=db_file)

    with get_db_connection(db_file) as conn:
        row = conn.execute(
            "SELECT active_pairing_seconds, parent_id, depth FROM conversations WHERE id = 'child-sub'"
        ).fetchone()
        assert row["active_pairing_seconds"] == 200.0
        assert row["parent_id"] is None
        assert row["depth"] == 0

    # 2. Parent ingests and declares child in dispatched_subagents
    parent_analysis = {
        "title": "Root Coordinator Task",
        "start_time": "2026-10-23T10:00:00Z",
        "end_time": "2026-10-23T10:15:00Z",
        "duration_seconds": 900.0,
        "active_agent_seconds": 400.0,
        "active_pairing_seconds": 120.0,
        "total_chars": 2000,
        "total_tokens": 500,
        "steps": [],
        "dispatched_subagents": [
            {
                "id": "child-sub",
                "role": "DeepCoder",
                "type": "DeepCoder",
                "step_index": 2,
            }
        ],
    }
    ingest.sync_to_sqlite("parent-root", "Gemini Pro", parent_analysis, db_path=db_file)

    with get_db_connection(db_file) as conn:
        child_row = conn.execute(
            "SELECT active_pairing_seconds, parent_id, depth, subagent_role FROM conversations WHERE id = 'child-sub'"
        ).fetchone()
        assert child_row["parent_id"] == "parent-root"
        assert child_row["depth"] == 1
        assert child_row["subagent_role"] == "DeepCoder"
        # Invariant: subagents must have active_pairing_seconds reset to 0.0
        assert child_row["active_pairing_seconds"] == 0.0


def test_backfill_subagent_from_existing_db_lineage(tmp_path: Path):
    """Verifies backfill preloads DB lineage and enforces active_pairing_seconds = 0.0 even without transcript sender header."""
    import json
    import backfill_analytics as backfill

    db_file = tmp_path / "test_backfill_db_lineage.db"
    init_db(db_file)

    # Seed parent and subagent with existing lineage in DB, but subagent having non-zero pairing time
    with get_db_connection(db_file) as conn:
        conn.execute(
            """
            INSERT INTO conversations (id, title, active_pairing_seconds, active_agent_seconds, total_steps, total_tokens)
            VALUES ('root-db', 'Root Task', 300.0, 150.0, 5, 500)
            """
        )
        conn.execute(
            """
            INSERT INTO conversations (id, title, parent_id, root_id, depth, subagent_role, active_pairing_seconds, active_agent_seconds, total_steps, total_tokens)
            VALUES ('sub-db', 'Subagent Worker', 'root-db', 'root-db', 1, 'DeepCoder', 180.0, 120.0, 5, 400)
            """
        )
        conn.commit()

    # Subagent transcript has NO [Message] sender header
    sub_dir = tmp_path / "brain" / "sub-db"
    (sub_dir / ".system_generated" / "logs").mkdir(parents=True)
    with open(sub_dir / ".system_generated" / "logs" / "transcript.jsonl", "w") as f:
        f.write(
            json.dumps(
                {
                    "step_index": 1,
                    "type": "USER_INPUT",
                    "created_at": "2026-10-23T10:00:00Z",
                    "content": "Execute task",
                    "characters": 12,
                }
            )
            + "\n"
        )
        f.write(
            json.dumps(
                {
                    "step_index": 2,
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-10-23T10:00:30Z",
                    "content": "Working",
                    "est_tokens": 50,
                }
            )
            + "\n"
        )

    backfill.run_backfill(
        brain_dir=tmp_path / "brain", conversation_id="sub-db", db_path=db_file
    )

    with get_db_connection(db_file) as conn:
        row = conn.execute(
            "SELECT parent_id, depth, subagent_role, active_pairing_seconds FROM conversations WHERE id = 'sub-db'"
        ).fetchone()
        assert row["parent_id"] == "root-db"
        assert row["depth"] == 1
        assert row["subagent_role"] == "DeepCoder"
        assert row["active_pairing_seconds"] == 0.0


def test_generate_analytics_report_velocity_metrics(
    analytics_test_db: Path, tmp_path: Path
):
    """Verifies generate_analytics_report includes Active Context Fill Rate (TPM), Active Billed Throughput (TPM), and Pairing Throughput (TPH)."""
    report_file = tmp_path / "global_analytics_vel.md"
    with patch(
        "context_monitor.quota.discover_language_server_credentials",
        return_value=(None, None),
    ):
        with get_db_connection(analytics_test_db) as conn:
            # Seed active agent and pairing time on root conv
            conn.execute(
                """
                UPDATE conversations
                SET active_agent_seconds = 600.0, active_pairing_seconds = 1800.0
                WHERE id = 'test-conv-root'
                """
            )
            conn.commit()
            content = analytics_query.generate_analytics_report(
                conn, output_path=report_file
            )

    assert "Active Context Fill Rate (TPM)" in content
    assert "Active Billed Throughput (TPM)" in content
    assert "Pairing Throughput (TPH)" in content
    assert "tok/min" in content
    assert "tok/hr" in content

    # Clean markdown invariant: zero emojis in the generated report
    assert not EMOJI_PATTERN.search(content), "Report must not contain emojis"


def test_print_velocity_includes_tpm_tph_rates(
    analytics_test_db: Path, capsys: pytest.CaptureFixture
):
    """Verifies print_velocity includes TPM and TPH velocity lines without decorative emojis."""
    with get_db_connection(analytics_test_db) as conn:
        conn.execute(
            """
            UPDATE conversations
            SET active_agent_seconds = 600.0, active_pairing_seconds = 1800.0
            WHERE id = 'test-conv-root'
            """
        )
        conn.commit()
        analytics_query.print_velocity(conn)

    captured = capsys.readouterr().out
    assert "Active Context Fill Rate (TPM)" in captured
    assert "Active Billed Throughput (TPM)" in captured
    assert "Pairing Throughput (TPH)" in captured
    assert "tok/min" in captured
    assert "tok/hr" in captured

    # Zero emojis in CLI output
    assert not EMOJI_PATTERN.search(captured), (
        "Velocity CLI output must not contain emojis"
    )


def test_generate_analytics_report_creates_parent_directory_and_empty_db(
    tmp_path: Path,
):
    """Verifies generate_analytics_report creates parent directories and handles an empty database safely."""
    empty_db = tmp_path / "empty.db"
    init_db(empty_db)

    deep_report_file = tmp_path / "nested" / "reports" / "deep_analytics.md"

    with patch(
        "context_monitor.quota.discover_language_server_credentials",
        return_value=(None, None),
    ):
        with get_db_connection(empty_db) as conn:
            content = analytics_query.generate_analytics_report(
                conn, output_path=deep_report_file
            )

    assert deep_report_file.exists()
    assert "Active Context Fill Rate (TPM)" in content
    assert "Active Billed Throughput (TPM)" in content
    assert "Pairing Throughput (TPH)" in content
    assert "0.0 tok/min" in content
    assert "0.0 tok/hr" in content
    assert not EMOJI_PATTERN.search(content)


def test_weekly_project_costs_uses_steps_and_excludes_3p(tmp_path: Path):
    """Verifies _get_weekly_project_costs aggregates Gemini-bucket steps across window boundaries,
    excludes 3P models, and falls back cleanly on legacy steps schemas."""
    import sqlite3
    from datetime import timedelta

    now = datetime.now(timezone.utc)
    reset_dt = now + timedelta(days=3)
    window_start = reset_dt - timedelta(days=7)
    old_ts = (window_start - timedelta(days=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
    recent_ts = (now - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    reset_iso = reset_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    gw = {"reset_time": reset_iso, "calibrated_capacity": 700.0}

    db_file = tmp_path / "test_weekly_proj_steps.db"
    init_db(db_file)
    with get_db_connection(db_file) as conn:
        conn.execute(
            """
            INSERT INTO conversations (
                id, title, project, model_name, created_at, updated_at,
                total_steps, total_tokens, billed_cost
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "conv-alpha-old",
                "Long-running alpha",
                "alpha",
                "Gemini 4 Neon (High)",
                old_ts,
                recent_ts,
                3,
                3000,
                169.0,
            ),
        )
        conn.executemany(
            """
            INSERT INTO steps (
                conversation_id, step_index, created_at, step_type, model_name, billed_cost
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            [
                ("conv-alpha-old", 1, old_ts, "PLANNER_RESPONSE", "Gemini 4 Neon (High)", 99.0),
                ("conv-alpha-old", 2, recent_ts, "PLANNER_RESPONSE", "Gemini 4 Neon (High)", 15.0),
                ("conv-alpha-old", 3, recent_ts, "USER_INPUT", None, 5.0),
                ("conv-alpha-old", 4, recent_ts, "PLANNER_RESPONSE", "Claude Opus 5.5 (High)", 50.0),
            ],
        )
        conn.commit()
        cur = conn.cursor()
        weekly_cost_by_proj, cap, w_start = analytics_query._get_weekly_project_costs(cur, gw)
        assert cap == 700.0
        assert w_start is not None
        assert abs(weekly_cost_by_proj["alpha"] - 20.0) < 1e-6

        # Verify empty steps falls back cleanly to Gemini-filtered conversations
        conn.execute("DELETE FROM steps")
        conn.execute(
            """
            INSERT INTO conversations (
                id, title, project, model_name, created_at, updated_at,
                total_steps, total_tokens, billed_cost
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?), (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "conv-alpha-gem-fb", "Recent gem", "alpha", "Gemini 4 Neon (High)",
                recent_ts, recent_ts, 1, 1000, 15.0,
                "conv-alpha-3p-fb", "Recent 3p", "alpha", "Claude 3.5 Haiku",
                recent_ts, recent_ts, 1, 1000, 25.0,
            ),
        )
        conn.commit()
        fallback_by_proj, _, _ = analytics_query._get_weekly_project_costs(cur, gw)
        assert abs(fallback_by_proj["alpha"] - 15.0) < 1e-6

    # Legacy DB whose steps table lacks created_at and model_name columns
    legacy_db = tmp_path / "test_weekly_proj_legacy.db"
    lconn = sqlite3.connect(legacy_db)
    lconn.row_factory = sqlite3.Row
    lconn.executescript(
        f"""
        CREATE TABLE conversations (
            id TEXT PRIMARY KEY, title TEXT, project TEXT, model_name TEXT,
            created_at TEXT, updated_at TEXT, billed_cost REAL DEFAULT 0.0
        );
        CREATE TABLE steps (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            conversation_id TEXT NOT NULL,
            step_index INTEGER NOT NULL,
            billed_cost REAL DEFAULT 0.0
        );
        INSERT INTO conversations VALUES
            ('c1', 'Alpha Gem', 'alpha', 'Gemini 4 Neon (High)', '{recent_ts}', '{recent_ts}', 20.0),
            ('c2', 'Alpha 3P', 'alpha', 'Claude Opus 5.5 (High)', '{recent_ts}', '{recent_ts}', 50.0),
            ('c3', 'Alpha Old', 'alpha', 'Gemini 4 Neon (High)', '{old_ts}', '{old_ts}', 99.0);
        INSERT INTO steps VALUES (1, 'c1', 1, 20.0);
        """
    )
    lconn.commit()
    lcur = lconn.cursor()
    leg_by_proj, _, _ = analytics_query._get_weekly_project_costs(lcur, gw)
    lconn.close()
    assert abs(leg_by_proj["alpha"] - 20.0) < 1e-6


def test_weekly_project_costs_guards_empty_ts_null_3p_model_and_malformed_ts(
    tmp_path: Path,
):
    from datetime import timedelta

    now = datetime.now(timezone.utc)
    reset_iso = (now + timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
    step_iso = (now - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    gw = {"reset_time": reset_iso, "calibrated_capacity": 700.0}

    db_empty = tmp_path / "empty_ts.db"
    init_db(db_empty)
    with get_db_connection(db_empty) as conn:
        conn.execute(
            "INSERT INTO conversations (id, project, model_name, created_at, billed_cost) VALUES ('c1', 'alpha', 'Gemini 4 Carbon', ?, 42.0)",
            (step_iso,),
        )
        conn.execute(
            "INSERT INTO steps (conversation_id, step_index, model_name, created_at, billed_cost) VALUES ('c1', 0, 'Gemini 4 Carbon', '', 42.0)"
        )
        conn.commit()
        costs, _, _ = analytics_query._get_weekly_project_costs(conn.cursor(), gw)
        assert costs == {"alpha": 42.0}

    db_edge = tmp_path / "edge_ts.db"
    init_db(db_edge)
    with get_db_connection(db_edge) as conn:
        conn.execute(
            "INSERT INTO conversations (id, project, model_name, created_at, billed_cost) VALUES ('c1', 'beta', 'Claude Opus 5.5 (High)', ?, 50.0)",
            (step_iso,),
        )
        conn.execute(
            "INSERT INTO steps (conversation_id, step_index, model_name, created_at, billed_cost) VALUES ('c1', 0, NULL, ?, 50.0)",
            (step_iso,),
        )
        conn.execute(
            "INSERT INTO conversations (id, project, model_name, created_at, billed_cost) VALUES ('c2', 'gamma', 'Gemini 4 Carbon', ?, 89.5)",
            (step_iso,),
        )
        conn.execute(
            "INSERT INTO steps (conversation_id, step_index, model_name, created_at, billed_cost) VALUES ('c2', 0, 'Gemini 4 Carbon', 'unknown', 77.0)"
        )
        conn.execute(
            "INSERT INTO steps (conversation_id, step_index, model_name, created_at, billed_cost) VALUES ('c2', 1, 'Gemini 4 Carbon', ?, 12.5)",
            (step_iso,),
        )
        conn.commit()
        costs, _, _ = analytics_query._get_weekly_project_costs(conn.cursor(), gw)
        assert costs == {"gamma": 12.5}


def _seed_builtin_tool_db(db_file: Path) -> None:
    """Seed a DB with read_file, write_file, edit_file, run_command, and inherited rows."""
    init_db(db_file)
    with get_db_connection(db_file) as conn:
        conn.execute(
            """
            INSERT INTO conversations (
                id, title, active_pairing_seconds, active_agent_seconds,
                total_steps, total_tokens, user_prompts, tool_calls_count,
                redundant_file_reads
            ) VALUES (
                'conv_builtin', 'Builtin Tool Parity', 3600.0, 1800.0,
                130, 15000, 10, 130, 2
            )
            """
        )
        rows: list[tuple[str, int, str, str, int]] = []
        idx = 0
        for _ in range(60):
            rows.append(("conv_builtin", idx, "read_file", "/repo/src/app.py", 0))
            idx += 1
        for _ in range(15):
            rows.append(("conv_builtin", idx, "write_file", "/repo/src/app.py", 0))
            idx += 1
        for _ in range(15):
            rows.append(("conv_builtin", idx, "edit_file", "/repo/src/app.py", 0))
            idx += 1
        for _ in range(40):
            rows.append(("conv_builtin", idx, "run_command", "", 0))
            idx += 1
        # Inherited rows that MUST be excluded from all metrics
        for _ in range(100):
            rows.append(("conv_builtin", idx, "read_file", "/repo/src/app.py", 1))
            idx += 1
        for _ in range(50):
            rows.append(("conv_builtin", idx, "write_file", "/repo/src/app.py", 1))
            idx += 1
        for _ in range(50):
            rows.append(("conv_builtin", idx, "edit_file", "/repo/src/app.py", 1))
            idx += 1
        for _ in range(40):
            rows.append(("conv_builtin", idx, "run_command", "", 1))
            idx += 1

        conn.executemany(
            """
            INSERT INTO tool_executions (
                conversation_id, step_index, tool_name, target_path, is_inherited
            ) VALUES (?, ?, ?, ?, ?)
            """,
            rows,
        )
        conn.commit()


def test_print_summary_includes_builtin_tools_and_excludes_inherited(
    tmp_path: Path, capsys: pytest.CaptureFixture
):
    """print_summary Force Multiplier and effective output hours include read_file, write_file, edit_file and exclude is_inherited=1."""
    db_file = tmp_path / "test_summary_builtin.db"
    _seed_builtin_tool_db(db_file)
    with patch(
        "context_monitor.quota.discover_language_server_credentials",
        return_value=(None, None),
    ):
        with get_db_connection(db_file) as conn:
            analytics_query.print_summary(conn)

    captured = capsys.readouterr().out
    # 60*30 + 40*45 + (15+15)*120 = 1800 + 1800 + 3600 = 7200s saved
    # effective = 3600 + 1800 + 7200 = 12600s = 3.5h, multiplier = 12600/3600 = 3.5x
    assert (
        "Force Multiplier            : 3.5x (3.5h effective output / 1h 0m active pairing)"
        in captured
    )


def test_print_velocity_includes_builtin_tools_and_excludes_inherited(
    tmp_path: Path, capsys: pytest.CaptureFixture
):
    """print_velocity saved hours, effective output hours, and Force Multiplier include read_file, write_file, edit_file."""
    db_file = tmp_path / "test_velocity_builtin.db"
    _seed_builtin_tool_db(db_file)
    with get_db_connection(db_file) as conn:
        analytics_query.print_velocity(conn)

    captured = capsys.readouterr().out
    assert (
        "Est. Dev Time Saved (Tool Execution) : ~2 engineering hours saved to date"
        in captured
    )
    assert "Effective Output Hours               : 3.5h" in captured
    assert (
        "Force Multiplier                     : 3.5x (3.5h effective output / 1h 0m active pairing)"
        in captured
    )


def test_generate_global_report_includes_builtin_tools_and_excludes_inherited(
    tmp_path: Path,
):
    """generate_global_report reflects read_file, write_file, edit_file saved hours and Force Multiplier with clean markdown."""
    db_file = tmp_path / "test_report_builtin.db"
    _seed_builtin_tool_db(db_file)
    report_file = tmp_path / "global_analytics_builtin.md"
    with patch(
        "context_monitor.quota.discover_language_server_credentials",
        return_value=(None, None),
    ):
        with get_db_connection(db_file) as conn:
            analytics_query.generate_global_report(conn, output_path=report_file)

    content = report_file.read_text(encoding="utf-8")
    assert "> **Force Multiplier**: **3.5x effective output**" in content
    assert "> **Est. Dev Time Saved (Tool Execution)**: ~2 hours (2h 0m)" in content
    assert "> **Effective Output Hours**: **3.5h**" in content
    assert not EMOJI_PATTERN.search(content)


def test_print_efficiency_includes_read_file_and_excludes_inherited(
    tmp_path: Path, capsys: pytest.CaptureFixture
):
    """print_efficiency counts read_file views (excluding inherited) so re-read rate is accurate and <= 100%."""
    db_file = tmp_path / "test_efficiency_builtin.db"
    init_db(db_file)
    with get_db_connection(db_file) as conn:
        conn.execute(
            """
            INSERT INTO conversations (
                id, title, total_steps, total_tokens, redundant_file_reads
            ) VALUES ('conv_eff', 'Efficiency Test', 10, 5000, 2)
            """
        )
        rows = [
            ("conv_eff", 0, "read_file", 0),
            ("conv_eff", 1, "read_file", 0),
            ("conv_eff", 2, "read_file", 0),
            ("conv_eff", 3, "read_file", 0),
            ("conv_eff", 4, "view_file", 0),
            # Inherited rows must be excluded
            ("conv_eff", 5, "read_file", 1),
            ("conv_eff", 6, "view_file", 1),
        ]
        conn.executemany(
            "INSERT INTO tool_executions (conversation_id, step_index, tool_name, is_inherited) VALUES (?, ?, ?, ?)",
            rows,
        )
        conn.commit()
        analytics_query.print_efficiency(conn)

    captured = capsys.readouterr().out
    assert "Total File Views Tracked    : 5" in captured
    assert "Redundant File Re-Reads     : 2 (40.0% re-read rate)" in captured


def test_print_hot_files_includes_builtin_views_and_edits(
    tmp_path: Path, capsys: pytest.CaptureFixture
):
    """print_hot_files counts read_file as views and edit_file/write_file as edits, excluding inherited rows."""
    db_file = tmp_path / "test_hot_files_builtin.db"
    init_db(db_file)
    with get_db_connection(db_file) as conn:
        conn.execute(
            "INSERT INTO conversations (id, title) VALUES ('conv_hot', 'Hot Files Test')"
        )
        rows = [
            ("conv_hot", 0, "read_file", "/repo/src/app.py", 0),
            ("conv_hot", 1, "read_file", "/repo/src/app.py", 0),
            ("conv_hot", 2, "read_file", "/repo/src/app.py", 0),
            ("conv_hot", 3, "view_file", "/repo/src/app.py", 0),
            ("conv_hot", 4, "edit_file", "/repo/src/app.py", 0),
            ("conv_hot", 5, "edit_file", "/repo/src/app.py", 0),
            ("conv_hot", 6, "write_file", "/repo/src/app.py", 0),
            # Inherited rows must be excluded
            ("conv_hot", 7, "read_file", "/repo/src/app.py", 1),
            ("conv_hot", 8, "edit_file", "/repo/src/app.py", 1),
            ("conv_hot", 9, "write_file", "/repo/src/app.py", 1),
        ]
        conn.executemany(
            "INSERT INTO tool_executions (conversation_id, step_index, tool_name, target_path, is_inherited) VALUES (?, ?, ?, ?, ?)",
            rows,
        )
        conn.commit()
        analytics_query.print_hot_files(conn)

    captured = capsys.readouterr().out
    app_lines = [line for line in captured.splitlines() if "app.py" in line]
    assert len(app_lines) == 1
    parts = [p.strip() for p in app_lines[0].split("|")]
    assert parts[0] == "app.py"
    assert parts[1] == "7"  # touches
    assert parts[2] == "4"  # views (3 read_file + 1 view_file)
    assert parts[3] == "3"  # edits (2 edit_file + 1 write_file)
    assert parts[4] == "1"  # sessions


def test_print_efficiency_clamps_re_read_rate(
    tmp_path: Path, capsys: pytest.CaptureFixture
):
    """print_efficiency clamps re_read_rate to [0.0, 100.0] even when redundant_file_reads exceeds total_views."""
    db_file = tmp_path / "test_efficiency_clamp.db"
    init_db(db_file)
    with get_db_connection(db_file) as conn:
        conn.execute(
            """
            INSERT INTO conversations (
                id, title, total_steps, total_tokens, redundant_file_reads
            ) VALUES ('conv_clamp', 'Clamp Test', 5, 2500, 10)
            """
        )
        conn.execute(
            "INSERT INTO tool_executions (conversation_id, step_index, tool_name, is_inherited) "
            "VALUES ('conv_clamp', 0, 'read_file', 0)"
        )
        conn.commit()
        analytics_query.print_efficiency(conn)

    captured = capsys.readouterr().out
    assert "Total File Views Tracked    : 1" in captured
    assert "Redundant File Re-Reads     : 10 (100.0% re-read rate)" in captured


def test_print_models_and_cli_dispatch(
    tmp_path: Path, capsys: pytest.CaptureFixture
):
    """print_models outputs non-inherited model distribution and main() dispatches --models to print_models."""
    db_file = tmp_path / "test_models.db"
    init_db(db_file)
    with get_db_connection(db_file) as conn:
        conn.executemany(
            """
            INSERT INTO conversations (id, title, model_name, total_steps, total_tokens)
            VALUES (?, ?, ?, ?, ?)
            """,
            [
                ("conv_m1", "Model 1 Conv", "Gemini 4 Neon (High)", 2, 10000),
                ("conv_m2", "Model 2 Conv", "Claude Opus 5.5 (High)", 1, 5000),
            ],
        )
        conn.executemany(
            """
            INSERT INTO steps (
                conversation_id, step_index, model_name,
                billed_input_tokens, billed_output_tokens, is_inherited
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            [
                ("conv_m1", 1, "Gemini 4 Neon (High)", 6000, 1500, 0),
                ("conv_m1", 2, "Gemini 4 Neon (High)", 2000, 500, 0),
                ("conv_m2", 1, "Claude Opus 5.5 (High)", 9000, 1000, 0),
                ("conv_m1", 3, "Gemini 4 Neon (High)", 40000, 10000, 1),
            ],
        )
        conn.commit()

        analytics_query.print_models(conn)

    out_direct = capsys.readouterr().out
    assert "Model Name" in out_direct
    assert "Steps" in out_direct
    assert "Tokens" in out_direct
    assert "Share" in out_direct
    assert "Gemini 4 Neon (High)" in out_direct
    assert "Claude Opus 5.5 (High)" in out_direct

    neon_line = next(
        line for line in out_direct.splitlines() if "Gemini 4 Neon (High)" in line
    )
    opus_line = next(
        line for line in out_direct.splitlines() if "Claude Opus 5.5 (High)" in line
    )
    neon_parts = [p.strip() for p in neon_line.split("|")]
    opus_parts = [p.strip() for p in opus_line.split("|")]
    assert neon_parts[1] == "2"
    assert neon_parts[2] == "10.0k"
    assert neon_parts[3] == "50.0%"
    assert opus_parts[1] == "1"
    assert opus_parts[2] == "10.0k"
    assert opus_parts[3] == "50.0%"

    with (
        patch("analytics_query.DEFAULT_DB_PATH", db_file),
        patch(
            "analytics_query.get_db_connection",
            lambda: get_db_connection(db_file),
        ),
        patch.object(sys, "argv", ["analytics_query.py", "--models"]),
    ):
        analytics_query.main()

    out_cli = capsys.readouterr().out
    assert "Gemini 4 Neon (High)" in out_cli
    assert "Claude Opus 5.5 (High)" in out_cli
    assert "GLOBAL AGGREGATE ANALYTICS" not in out_cli


def test_workflow_roi_cli_velocity_and_clean_markdown(
    tmp_path: Path, capsys: pytest.CaptureFixture
):
    """Verifies --workflow-roi, 30d FM + real command/verify pass rates in --velocity/--report, and zero dashboard imports."""
    db_file = tmp_path / "roi_cli.db"
    init_db(db_file)
    now_iso = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    with get_db_connection(db_file) as conn:
        conn.execute(
            """
            INSERT INTO conversations (
                id, title, project, model_name, created_at, updated_at,
                total_steps, total_tokens, active_agent_seconds, active_pairing_seconds,
                user_prompts, tool_calls_count, failed_tool_calls,
                lines_written, lines_edited, billed_cost,
                billed_input_tokens, billed_output_tokens,
                parent_id, root_id, depth, subagent_type
            ) VALUES (
                'cli-root', 'CLI ROI Root', 'proj-cli', 'Gemini 2.5 Pro', ?, ?,
                10, 50000, 600.0, 300.0,
                5, 20, 1,
                400, 200, 3.0,
                40000, 10000,
                NULL, 'cli-root', 0, NULL
            )
            """,
            (now_iso, now_iso),
        )
        conn.execute(
            """
            INSERT INTO conversations (
                id, title, project, model_name, created_at, updated_at,
                total_steps, total_tokens, active_agent_seconds, active_pairing_seconds,
                user_prompts, tool_calls_count, failed_tool_calls,
                lines_written, lines_edited, billed_cost,
                billed_input_tokens, billed_output_tokens,
                parent_id, root_id, depth, subagent_type
            ) VALUES (
                'cli-gf', 'Goldfish Check', 'proj-cli', 'Claude Sonnet 4.5', ?, ?,
                4, 15000, 150.0, 0.0,
                0, 4, 0,
                0, 0, 1.0,
                12000, 3000,
                'cli-root', 'cli-root', 1, 'codebase-reality-goldfish'
            )
            """,
            (now_iso, now_iso),
        )
        conn.executemany(
            """
            INSERT INTO workflow_metrics (
                conversation_id, first_repo_edit_step,
                pre_edit_pairing_seconds, post_edit_pairing_seconds,
                pre_edit_agent_seconds, post_edit_agent_seconds,
                has_plan_artifact, swarm_tool_calls,
                post_edit_user_turns, post_edit_approvals, post_edit_defects,
                post_edit_reworks, post_edit_gates,
                goldfish_verdict, goldfish_blockers, goldfish_majors, goldfish_minors,
                verify_cmds, verify_passes, verify_fails, first_verify_passed
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                ("cli-root", 2, 100.0, 200.0, 200.0, 400.0, 1, 0, 2, 1, 0, 0, 0, None, 0, 0, 0, 2, 2, 0, 1),
                ("cli-gf", None, 0.0, 0.0, 150.0, 0.0, 0, 0, 0, 0, 0, 0, 0, "pass", 0, 0, 0, 0, 0, 0, None),
            ],
        )
        conn.executemany(
            """
            INSERT INTO tool_executions (
                conversation_id, step_index, tool_name, target_path,
                command_line, exit_code, is_error, is_verify_cmd, is_inherited
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                ("cli-root", 2, "edit_file", "/repo/src/app.py", None, None, 0, 0, 0),
                ("cli-root", 3, "run_command", None, "pytest -q", 0, 0, 1, 0),
                ("cli-root", 4, "run_command", None, "ruff check .", 0, 0, 1, 0),
            ],
        )
        conn.commit()

    # Ensure analytics_query.py never imports context_monitor.dashboard
    script_src = (_root / "scripts" / "analytics_query.py").read_text(encoding="utf-8")
    assert "context_monitor.dashboard" not in script_src

    with (
        patch(
            "context_monitor.quota.discover_language_server_credentials",
            return_value=(None, None),
        ),
        patch("analytics_query.DEFAULT_DB_PATH", db_file),
        patch(
            "analytics_query.get_db_connection",
            lambda: get_db_connection(db_file),
        ),
    ):
        with patch.object(
            sys,
            "argv",
            ["analytics_query.py", "--workflow-roi", "--bucket", "medium", "--days", "30"],
        ):
            analytics_query.main()
        roi_out = capsys.readouterr().out
        assert "WORKFLOW ROI" in roi_out
        assert "goldfish" in roi_out
        assert "Goldfish" in roi_out
        assert not EMOJI_PATTERN.search(roi_out)

        with patch.object(sys, "argv", ["analytics_query.py", "--velocity"]):
            analytics_query.main()
        vel_out = capsys.readouterr().out
        assert "30d" in vel_out
        assert "Command Pass Rate" in vel_out
        assert "Verify Pass Rate" in vel_out

        report_file = tmp_path / "roi_report.md"
        with get_db_connection(db_file) as conn:
            report_text = analytics_query.generate_global_report(
                conn, output_path=report_file
            )
        assert "Force Multiplier (30d)" in report_text
        assert "Command Pass Rate" in report_text
        assert "Verify Pass Rate" in report_text
        assert not EMOJI_PATTERN.search(report_text)


def test_print_workflow_roi_handles_invalid_and_none_days(
    tmp_path: Path, capsys: pytest.CaptureFixture
):
    db_file = tmp_path / "roi_days.db"
    init_db(db_file)
    with get_db_connection(db_file) as conn:
        analytics_query.print_workflow_roi(conn, bucket="medium", days="abc")
        out_abc = capsys.readouterr().out
        assert "WORKFLOW ROI COHORTS (bucket=medium, days=30)" in out_abc

        analytics_query.print_workflow_roi(conn, bucket="medium", days=None)
        out_none = capsys.readouterr().out
        assert "WORKFLOW ROI COHORTS (bucket=medium, days=all)" in out_none



