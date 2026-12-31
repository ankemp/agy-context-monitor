"""
Tests for shared Workflow ROI queries, dashboard API routes, and static export parity.
"""

from __future__ import annotations

import json
import sqlite3
import sys
import threading
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from context_monitor.dashboard import api_routes, server
from context_monitor.db import get_db_connection, init_db
from context_monitor.workflow_roi_queries import (
    query_command_resilience_summary,
    query_session_workflow_enrichment,
    query_workflow_roi_data,
)

_root = Path(__file__).resolve().parent.parent
if str(_root / "scripts") not in sys.path:
    sys.path.insert(0, str(_root / "scripts"))


def _iso_days_ago(days: float) -> str:
    return (
        (datetime.now(timezone.utc) - timedelta(days=days))
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _seed_roi_db(db_path: Path) -> dict[str, str]:
    init_db(db_path)
    ts_recent = _iso_days_ago(2)
    ts_recent_sub = _iso_days_ago(2)
    ts_mid = _iso_days_ago(5)
    ts_old = _iso_days_ago(45)

    with get_db_connection(db_path) as conn:
        # 1. Goldfish medium tree (root + 2 goldfish subagents, 1200 lines)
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
                'gf-root', 'Goldfish Feature', 'proj-a', 'Gemini 2.5 Pro', ?, ?,
                20, 100000, 1200.0, 600.0,
                10, 40, 2,
                800, 400, 8.0,
                80000, 20000,
                NULL, 'gf-root', 0, NULL
            )
            """,
            (ts_recent, ts_recent),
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
                'gf-sub-1', 'Goldfish Review 1', 'proj-a', 'Claude Sonnet 4.5', ?, ?,
                8, 30000, 300.0, 0.0,
                0, 10, 0,
                0, 0, 1.5,
                25000, 5000,
                'gf-root', 'gf-root', 1, 'codebase-reality-goldfish'
            )
            """,
            (_iso_days_ago(2.01), _iso_days_ago(2.01)),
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
                'gf-sub-2', 'Goldfish Review 2', 'proj-a', 'Claude Sonnet 4.5', ?, ?,
                5, 20000, 100.0, 0.0,
                0, 5, 0,
                0, 0, 0.5,
                16000, 4000,
                'gf-root', 'gf-root', 1, 'spec-adherence-goldfish'
            )
            """,
            (ts_recent_sub, ts_recent_sub),
        )

        # 2. Plan-only small tree (150 lines)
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
                'plan-root', 'Plan Only Small', 'proj-a', 'Gemini 2.5 Flash', ?, ?,
                10, 40000, 400.0, 200.0,
                4, 16, 1,
                100, 50, 1.0,
                32000, 8000,
                NULL, 'plan-root', 0, NULL
            )
            """,
            (ts_mid, ts_mid),
        )

        # 3. Swarm-only large tree (2500 lines)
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
                'swarm-root', 'Swarm Large', 'proj-a', 'Gemini 2.5 Pro', ?, ?,
                30, 120000, 1800.0, 900.0,
                12, 48, 4,
                2000, 500, 10.0,
                96000, 24000,
                NULL, 'swarm-root', 0, NULL
            )
            """,
            (ts_mid, ts_mid),
        )

        # 4. Direct medium tree (500 lines) — 45d ago (excluded from 30d, included in 90d/all)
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
                'direct-old', 'Direct Old Medium', 'proj-a', 'Gemini 2.5 Flash', ?, ?,
                12, 50000, 600.0, 300.0,
                6, 18, 0,
                300, 200, 2.5,
                40000, 10000,
                NULL, 'direct-old', 0, NULL
            )
            """,
            (ts_old, ts_old),
        )

        # 5. Zero-edit tree (unassigned project)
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
                'zero-edit-root', 'Research Q&A', NULL, 'Gemini 2.5 Flash', ?, ?,
                4, 10000, 120.0, 60.0,
                2, 4, 0,
                0, 0, 0.2,
                8000, 2000,
                NULL, 'zero-edit-root', 0, NULL
            )
            """,
            (ts_recent, ts_recent),
        )

        # workflow_metrics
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
                (
                    "gf-root",
                    4,
                    180.0,
                    420.0,
                    400.0,
                    800.0,
                    1,
                    0,
                    4,
                    2,
                    1,
                    0,
                    1,
                    None,
                    0,
                    0,
                    0,
                    3,
                    2,
                    1,
                    1,
                ),
                (
                    "gf-sub-1",
                    None,
                    0.0,
                    0.0,
                    300.0,
                    0.0,
                    0,
                    0,
                    0,
                    0,
                    0,
                    0,
                    0,
                    "blocked",
                    1,
                    2,
                    1,
                    0,
                    0,
                    0,
                    None,
                ),
                (
                    "gf-sub-2",
                    None,
                    0.0,
                    0.0,
                    100.0,
                    0.0,
                    0,
                    0,
                    0,
                    0,
                    0,
                    0,
                    0,
                    "pass",
                    0,
                    0,
                    0,
                    0,
                    0,
                    0,
                    None,
                ),
                (
                    "plan-root",
                    2,
                    60.0,
                    140.0,
                    100.0,
                    300.0,
                    1,
                    0,
                    2,
                    1,
                    0,
                    1,
                    0,
                    None,
                    0,
                    0,
                    0,
                    2,
                    2,
                    0,
                    1,
                ),
                (
                    "swarm-root",
                    3,
                    300.0,
                    600.0,
                    600.0,
                    1200.0,
                    0,
                    8,
                    5,
                    1,
                    2,
                    1,
                    1,
                    None,
                    0,
                    0,
                    0,
                    2,
                    1,
                    1,
                    0,
                ),
                (
                    "direct-old",
                    1,
                    60.0,
                    240.0,
                    120.0,
                    480.0,
                    0,
                    0,
                    0,
                    0,
                    0,
                    0,
                    0,
                    None,
                    0,
                    0,
                    0,
                    1,
                    1,
                    0,
                    1,
                ),
                (
                    "zero-edit-root",
                    None,
                    60.0,
                    0.0,
                    120.0,
                    0.0,
                    0,
                    0,
                    0,
                    0,
                    0,
                    0,
                    0,
                    None,
                    0,
                    0,
                    0,
                    0,
                    0,
                    0,
                    None,
                ),
            ],
        )

        # tool_executions (edits, reads, commands, verify commands, brain artifacts)
        conn.executemany(
            """
            INSERT INTO tool_executions (
                conversation_id, step_index, tool_name, target_path,
                command_line, exit_code, is_error, is_verify_cmd, is_inherited
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                # gf-root repo edits (2 files, 3 edits) + 1 brain artifact edit (excluded!)
                ("gf-root", 2, "write_file", "/Users/dev/.gemini/antigravity/brain/x/implementation_plan.md", None, None, 0, 0, 0),
                ("gf-root", 4, "edit_file", "/repo/src/a.py", None, None, 0, 0, 0),
                ("gf-root", 5, "edit_file", "/repo/src/a.py", None, None, 0, 0, 0),
                ("gf-root", 6, "write_file", "/repo/src/b.py", None, None, 0, 0, 0),
                ("gf-root", 7, "read_file", "/repo/src/a.py", None, None, 0, 0, 0),
                ("gf-root", 8, "run_command", None, "pytest -q", 0, 0, 1, 0),
                ("gf-root", 9, "run_command", None, "pytest -q", 1, 1, 1, 0),
                ("gf-root", 10, "run_command", None, "git status", 0, 0, 0, 0),
                # plan-root
                ("plan-root", 2, "edit_file", "/repo/src/p.py", None, None, 0, 0, 0),
                ("plan-root", 3, "run_command", None, "ruff check .", 0, 0, 1, 0),
                # swarm-root
                ("swarm-root", 3, "edit_file", "/repo/src/s.py", None, None, 0, 0, 0),
                ("swarm-root", 4, "run_command", None, "pytest", 1, 1, 1, 0),
                # direct-old
                ("direct-old", 1, "edit_file", "/repo/src/d.py", None, None, 0, 0, 0),
                ("direct-old", 2, "run_command", None, "pytest", 0, 0, 1, 0),
                # inherited row should be excluded
                ("direct-old", 0, "run_command", None, "pytest", 1, 1, 1, 1),
                # zero-edit-root: only read
                ("zero-edit-root", 1, "read_file", "/repo/README.md", None, None, 0, 0, 0),
            ],
        )

        # git_session_correlations
        conn.executemany(
            """
            INSERT INTO git_session_correlations (
                root_id, project, repo_root, matched_commits,
                net_lines_added, net_lines_deleted,
                revert_commits_48h, followup_fix_commits_48h,
                lines_authored_7d, lines_survived_7d, computed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                ("gf-root", "proj-a", "/repo", 2, 800, 100, 0, 1, 500, 450, ts_recent),
                ("swarm-root", "proj-a", "/repo", 1, 2000, 200, 1, 0, 1000, 600, ts_mid),
            ],
        )

        # steps rows matching rollups so ensure_rollups_synced preserves exact rollup totals
        conn.executemany(
            """
            INSERT INTO steps (
                conversation_id, step_index, created_at, source, step_type,
                est_tokens, model_name, billed_cost,
                billed_input_tokens, billed_output_tokens,
                cache_read_tokens, cache_savings_cost, is_inherited
            ) VALUES (?, 1, ?, 'assistant', 'PLANNER_RESPONSE', ?, ?, ?, ?, ?, ?, ?, 0)
            """,
            [
                (ts_recent_cid, ts_recent_val, tok, model, cost, bin_tok, bout_tok, cr_tok, cs_cost)
                for ts_recent_cid, ts_recent_val, tok, model, cost, bin_tok, bout_tok, cr_tok, cs_cost in [
                    ("gf-root", ts_recent, 100000, "Gemini 2.5 Pro", 8.0, 80000, 20000, 40000, 1.0),
                    ("gf-sub-1", ts_recent, 30000, "Claude Sonnet 4.5", 1.5, 25000, 5000, 10000, 0.2),
                    ("gf-sub-2", ts_recent, 20000, "Claude Sonnet 4.5", 0.5, 16000, 4000, 5000, 0.1),
                    ("zero-edit-root", ts_recent, 10000, "Gemini 2.5 Flash", 0.2, 8000, 2000, 0, 0.0),
                    ("plan-root", ts_mid, 40000, "Gemini 2.5 Flash", 1.0, 32000, 8000, 0, 0.0),
                    ("swarm-root", ts_mid, 120000, "Gemini 2.5 Pro", 10.0, 96000, 24000, 0, 0.0),
                ]
            ],
        )

        # hourly_step_rollups & hourly_model_rollups
        h_recent = ts_recent[:13]
        h_mid = ts_mid[:13]
        conn.executemany(
            """
            INSERT INTO hourly_step_rollups (
                hour_key, conversation_id, step_count, est_tokens,
                billed_tokens, billed_cost, billed_input_tokens,
                cache_read_tokens, cache_savings_cost
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (h_recent, "gf-root", 20, 100000, 100000, 8.0, 80000, 40000, 1.0),
                (h_recent, "gf-sub-1", 8, 30000, 30000, 1.5, 25000, 10000, 0.2),
                (h_recent, "gf-sub-2", 5, 20000, 20000, 0.5, 16000, 5000, 0.1),
                (h_recent, "zero-edit-root", 4, 10000, 10000, 0.2, 8000, 0, 0.0),
                (h_mid, "plan-root", 10, 40000, 40000, 1.0, 32000, 0, 0.0),
                (h_mid, "swarm-root", 30, 120000, 120000, 10.0, 96000, 0, 0.0),
            ],
        )
        conn.executemany(
            """
            INSERT INTO hourly_model_rollups (
                hour_key, conversation_id, model_name, step_count, billed_tokens, billed_cost
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            [
                (h_recent, "gf-root", "Gemini 2.5 Pro", 20, 100000, 8.0),
                (h_recent, "gf-sub-1", "Claude Sonnet 4.5", 8, 30000, 1.5),
                (h_recent, "gf-sub-2", "Claude Sonnet 4.5", 5, 20000, 0.5),
                (h_recent, "zero-edit-root", "Gemini 2.5 Flash", 4, 10000, 0.2),
                (h_mid, "plan-root", "Gemini 2.5 Flash", 10, 40000, 1.0),
                (h_mid, "swarm-root", "Gemini 2.5 Pro", 30, 120000, 10.0),
            ],
        )

    return {"recent_day": ts_recent[:10], "mid_day": ts_mid[:10], "old_day": ts_old[:10]}


def test_command_resilience_summary_and_legacy_fallback(tmp_path: Path):
    db_file = tmp_path / "roi.db"
    _seed_roi_db(db_file)

    with get_db_connection(db_file) as conn:
        all_res = query_command_resilience_summary(conn)
        assert all_res["cmd_total"] == 6  # excludes inherited direct-old step 0
        assert all_res["cmd_failed"] == 2
        assert all_res["cmd_pass_rate"] == 66.7
        assert all_res["verify_total"] == 5
        assert all_res["verify_passed"] == 3
        assert all_res["verify_failed"] == 2
        assert all_res["verify_pass_rate"] == 60.0
        # 4 roots with first_verify_passed: gf=1, plan=1, swarm=0, direct=1 => 75.0%
        assert all_res["first_pass_verify_rate"] == 75.0

        proj_res = query_command_resilience_summary(conn, project="(unassigned)")
        assert proj_res["cmd_total"] == 0
        assert proj_res["cmd_pass_rate"] is None
        assert proj_res["verify_pass_rate"] is None
        assert proj_res["first_pass_verify_rate"] is None

    # Pre-migration legacy DB missing workflow_metrics & is_verify_cmd
    legacy_db = tmp_path / "legacy.db"
    conn = sqlite3.connect(legacy_db)
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE conversations (id TEXT PRIMARY KEY, project TEXT);
        CREATE TABLE tool_executions (
            id INTEGER PRIMARY KEY, conversation_id TEXT, tool_name TEXT,
            exit_code INTEGER, is_error INTEGER DEFAULT 0
        );
        INSERT INTO conversations VALUES ('c1', 'p1');
        INSERT INTO tool_executions VALUES (1, 'c1', 'run_command', 0, 0);
        INSERT INTO tool_executions VALUES (2, 'c1', 'run_command', 1, 1);
        """
    )
    res = query_command_resilience_summary(conn)
    assert res["cmd_total"] == 2
    assert res["cmd_failed"] == 1
    assert res["cmd_pass_rate"] == 50.0
    assert res["verify_total"] == 0
    assert res["verify_pass_rate"] is None
    assert res["first_pass_verify_rate"] is None
    conn.close()


def test_query_summary_data_adds_rolling_30d_and_resilience(tmp_path: Path):
    db_file = tmp_path / "roi.db"
    _seed_roi_db(db_file)

    with get_db_connection(db_file) as conn:
        with patch(
            "context_monitor.dashboard.api_routes.query_quota_data", return_value={}
        ):
            summary = api_routes.query_summary_data(conn, tz="UTC")
        assert summary["force_multiplier_30d"] > 0
        assert summary["effective_output_hours_30d"] > 0
        assert summary["agent_ratio_all_time"] > 0
        assert summary["saved_ratio_all_time"] >= 0
        assert summary["agent_ratio_30d"] > 0
        assert summary["cmd_total"] == 6
        assert summary["cmd_failed"] == 2
        assert summary["cmd_pass_rate"] == 66.7
        assert summary["verify_total"] == 5
        assert summary["verify_passed"] == 3
        assert summary["verify_failed"] == 2
        assert summary["verify_pass_rate"] == 60.0
        assert summary["first_pass_verify_rate"] == 75.0


def test_query_timeline_data_leverage_metrics_and_direct_project_filter(tmp_path: Path):
    db_file = tmp_path / "roi.db"
    days_meta = _seed_roi_db(db_file)

    with get_db_connection(db_file) as conn:
        # Unfiltered view: top_model_family still populated while models/model_costs stay empty
        timeline = api_routes.query_timeline_data(conn, days=10, tz="UTC", project=None)
        by_day = {item["day"]: item for item in timeline}
        rec = by_day[days_meta["recent_day"]]
        assert rec["output_tokens"] == 31000  # 160000 billed - 129000 billed_in
        assert rec["pairing_seconds"] == 660.0
        assert rec["agent_seconds"] == 1720.0
        assert rec["saved_seconds"] > 0
        assert rec["force_multiplier"] is not None and rec["force_multiplier"] > 0
        assert rec["agent_per_pairing"] == round(1720.0 / 660.0, 2)
        assert rec["output_tok_per_pairing_hr"] == round(31000 / (660.0 / 3600.0), 1)
        assert rec["uncached_input_per_pairing_hr"] == round(
            rec["uncached_input_tokens"] / (660.0 / 3600.0), 1
        )
        assert rec["blended_cost_per_mtok"] == round(10.2 / (160000 / 1_000_000.0), 3)
        assert rec["top_model_family"] == "Gemini 2.5 Pro"
        assert rec["models"] == {}
        assert rec["model_costs"] == {}

        # Named project filter
        tl_proj = api_routes.query_timeline_data(
            conn, days=10, tz="UTC", project="proj-a"
        )
        rec_a = {item["day"]: item for item in tl_proj}[days_meta["recent_day"]]
        assert rec_a["pairing_seconds"] == 600.0
        assert rec_a["agent_seconds"] == 1600.0
        assert rec_a["output_tokens"] == 29000
        assert rec_a["top_model_family"] == "Gemini 2.5 Pro"

        # (unassigned) project filter
        tl_un = api_routes.query_timeline_data(
            conn, days=10, tz="UTC", project="(unassigned)"
        )
        rec_u = {item["day"]: item for item in tl_un}[days_meta["recent_day"]]
        assert rec_u["pairing_seconds"] == 60.0
        assert rec_u["agent_seconds"] == 120.0
        assert rec_u["output_tokens"] == 2000
        assert rec_u["top_model_family"] == "Gemini 2.5 Flash"


def test_query_workflow_roi_data_buckets_scoping_and_formulas(tmp_path: Path):
    db_file = tmp_path / "roi.db"
    _seed_roi_db(db_file)

    with get_db_connection(db_file) as conn:
        med = query_workflow_roi_data(conn, tz="UTC", days=30, bucket="medium")
        assert med["bucket"] == "medium"
        assert med["days"] == 30
        assert med["has_backfilled_metrics"] is True
        assert med["has_git_correlations"] is True
        cohorts = {c["cohort"]: c for c in med["cohorts"]}
        assert list(cohorts.keys()) == ["goldfish", "plan_only", "swarm_only", "direct"]

        gf = cohorts["goldfish"]
        assert gf["trees"] == 1
        assert gf["avg_lines"] == 1200.0
        assert gf["avg_pairing_min"] == 10.0
        assert gf["pre_edit_pairing_min"] == 3.0
        assert gf["post_edit_pairing_min"] == 7.0
        assert gf["goldfish_runs_per_tree"] == 2.0
        # 2.0 / 10.0 total cost = 20.0%, 400 / 1600 total agent = 25.0%
        assert gf["overhead_cost_pct"] == 20.0
        assert gf["overhead_time_pct"] == 25.0
        # 3 repo edits (excluding brain artifact) / 2 distinct repo files = 1.5
        assert gf["edits_per_file"] == 1.5
        assert gf["cmd_fail_pct"] == 33.3
        assert gf["verify_pass_rate"] == 66.7
        assert gf["first_pass_verify_rate"] == 100.0
        assert gf["post_edit_approval_rate"] == 50.0
        assert gf["post_edit_defect_rate"] == 25.0
        assert gf["post_edit_rework_rate"] == 0.0
        assert gf["git_matched_trees"] == 1
        assert gf["git_survival_7d_rate"] == 90.0
        assert gf["git_followup_fix_rate"] == 100.0
        assert gf["git_revert_rate"] == 0.0

        # Non-goldfish cohorts empty in medium/30d
        assert cohorts["direct"]["trees"] == 0

        # Goldfish summary spans all trees in (project, days) regardless of bucket
        gs = med["goldfish_summary"]
        assert gs["trees"] == 1
        assert gs["total_runs"] == 2
        assert gs["runs_per_tree"] == 2.0
        assert gs["cost_share_pct"] == 20.0
        assert gs["time_share_pct"] == 25.0
        assert gs["blocked_count"] == 1
        assert gs["pass_count"] == 1
        assert gs["round1_pass_rate"] == 0.0  # gf-sub-1 was earlier and blocked
        assert gs["catch_rate"] == 50.0
        assert gs["total_blockers"] == 1
        assert gs["total_majors"] == 2

        # work_mix_weekly spans all trees in (project, days)
        assert len(med["work_mix_weekly"]) >= 1
        total_zero = sum(w["zero_edit_trees"] for w in med["work_mix_weekly"])
        total_exec = sum(w["exec_trees"] for w in med["work_mix_weekly"])
        assert total_zero == 1
        assert total_exec == 3  # gf-root, plan-root, swarm-root within 30d

        # bucket="all" excludes zero_edit trees
        all_b = query_workflow_roi_data(conn, tz="UTC", days=30, bucket="all")
        assert sum(c["trees"] for c in all_b["cohorts"]) == 3

        # bucket="zero_edit" includes only zero_edit
        ze = query_workflow_roi_data(conn, tz="UTC", days=30, bucket="zero_edit")
        ze_cohorts = {c["cohort"]: c for c in ze["cohorts"]}
        assert ze_cohorts["direct"]["trees"] == 1
        assert sum(c["trees"] for c in ze["cohorts"]) == 1

        # days=90 includes direct-old (45d ago) in medium
        med90 = query_workflow_roi_data(conn, tz="UTC", days=90, bucket="medium")
        c90 = {c["cohort"]: c for c in med90["cohorts"]}
        assert c90["direct"]["trees"] == 1

        # SQL injection / invalid bucket falls back to medium
        bad = query_workflow_roi_data(
            conn, tz="UTC", days=30, bucket="medium'; DROP TABLE conversations;--"
        )
        assert bad["bucket"] == "medium"


def test_query_session_details_enriches_fleet_and_standalone(tmp_path: Path):
    db_file = tmp_path / "roi.db"
    _seed_roi_db(db_file)

    with get_db_connection(db_file) as conn:
        with patch(
            "context_monitor.dashboard.api_routes.query_quota_data", return_value={}
        ):
            gf_detail = api_routes.query_session_details(conn, "gf-root", tz="UTC")
            plan_detail = api_routes.query_session_details(conn, "plan-root", tz="UTC")

        fs = gf_detail["fleet_summary"]
        assert fs["workflow_cohort"] == "goldfish"
        assert fs["goldfish_runs"] == 2
        assert fs["goldfish_cost_pct"] == 20.0
        assert len(fs["goldfish_verdicts"]) == 2
        assert fs["pre_edit_pairing_seconds"] == 180.0
        assert fs["post_edit_pairing_seconds"] == 420.0
        assert fs["verify_cmds"] == 3
        assert fs["verify_passed"] == 2
        assert fs["verify_pass_rate"] == 66.7
        assert fs["post_edit_steering"]["total_turns"] == 4
        assert fs["post_edit_steering"]["approvals"] == 2
        assert fs["post_edit_steering"]["defects"] == 1
        assert fs["post_edit_steering"]["reworks"] == 0
        assert fs["post_edit_steering"]["gates"] == 1
        assert fs["post_edit_steering"]["neutrals"] == 0
        assert fs["git_correlation"]["matched_commits"] == 2
        assert fs["git_correlation"]["survival_7d_rate"] == 90.0

        pfs = plan_detail["fleet_summary"]
        assert pfs["subagent_count"] == 0
        assert pfs["workflow_cohort"] == "plan_only"
        assert pfs["goldfish_runs"] == 0
        assert pfs["goldfish_cost_pct"] == 0.0
        assert pfs["git_correlation"] is None

        # Direct helper smoke test on empty legacy DB
        legacy = sqlite3.connect(":memory:")
        legacy.row_factory = sqlite3.Row
        enr = query_session_workflow_enrichment(
            legacy, "x", [{"id": "x", "billed_cost": 1.0, "subagent_type": None}]
        )
        assert enr["workflow_cohort"] == "direct"
        assert enr["git_correlation"] is None
        legacy.close()


def test_http_endpoint_and_static_export_bundle(tmp_path: Path):
    db_file = tmp_path / "roi.db"
    _seed_roi_db(db_file)
    out_html = tmp_path / "dashboard.html"

    with (
        patch.object(server, "get_db_connection", lambda: get_db_connection(db_file)),
        patch.object(server, "init_db", lambda: None),
        patch(
            "context_monitor.dashboard.api_routes.query_quota_data", return_value={}
        ),
    ):
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.DashboardHTTPHandler)
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{port}/api/workflow-roi?bucket=medium&days=30"
            with urllib.request.urlopen(url, timeout=5) as resp:
                assert resp.status == 200
                payload = json.loads(resp.read().decode("utf-8"))
                assert payload["bucket"] == "medium"
                assert payload["days"] == 30
                assert len(payload["cohorts"]) == 4
        finally:
            httpd.shutdown()
            httpd.server_close()

        with get_db_connection(db_file) as conn:
            bundle = server.build_static_bundle(conn, target_tz="UTC")
        assert "workflow_roi" in bundle
        expected_keys = {
            f"{d}:{b}"
            for d in ("30", "90", "all")
            for b in ("small", "medium", "large", "zero_edit", "all")
        }
        assert set(bundle["workflow_roi"].keys()) == expected_keys
        assert bundle["workflow_roi"]["90:large"]["days"] == 90
        assert bundle["workflow_roi"]["90:large"]["bucket"] == "large"

        server.export_standalone_html(out_html, tz="UTC")
        html_text = out_html.read_text(encoding="utf-8")
        assert "/api/workflow-roi" in html_text
        assert "STATIC_DATA.workflow_roi" in html_text


def test_git_zero_matched_commits_excluded_from_flags_and_rates(tmp_path: Path):
    db_file = tmp_path / "roi_git_zero.db"
    _seed_roi_db(db_file)
    ts_recent = _iso_days_ago(2)

    with get_db_connection(db_file) as conn:
        # Case 1: Only matched_commits=0 row exists -> has_git_correlations False
        conn.execute("DELETE FROM git_session_correlations")
        conn.execute(
            """
            INSERT INTO git_session_correlations (
                root_id, project, repo_root, matched_commits,
                net_lines_added, net_lines_deleted,
                revert_commits_48h, followup_fix_commits_48h,
                lines_authored_7d, lines_survived_7d, computed_at
            ) VALUES ('gf-root', 'proj-a', '/repo', 0, 0, 0, 0, 0, 0, 0, ?)
            """,
            (ts_recent,),
        )
        conn.commit()
        res_zero = query_workflow_roi_data(conn, tz="UTC", days=30, bucket="medium")
        assert res_zero["has_git_correlations"] is False
        gf_zero = {c["cohort"]: c for c in res_zero["cohorts"]}["goldfish"]
        assert gf_zero["git_matched_trees"] == 0
        assert gf_zero["git_followup_fix_rate"] is None
        assert gf_zero["git_revert_rate"] is None

        # Case 2: Pair matched_commits=0 with matched_commits=2 (1 followup fix)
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
                'gf-root-2', 'Goldfish Feature 2', 'proj-a', 'Gemini 2.5 Pro', ?, ?,
                10, 50000, 600.0, 300.0,
                5, 20, 0,
                500, 200, 4.0,
                40000, 10000,
                NULL, 'gf-root-2', 0, NULL
            )
            """,
            (ts_recent, ts_recent),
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
                'gf-sub-2b', 'Goldfish Review 2b', 'proj-a', 'Claude Sonnet 4.5', ?, ?,
                4, 10000, 100.0, 0.0,
                0, 4, 0,
                0, 0, 0.5,
                8000, 2000,
                'gf-root-2', 'gf-root-2', 1, 'codebase-reality-goldfish'
            )
            """,
            (ts_recent, ts_recent),
        )
        conn.execute(
            """
            INSERT INTO tool_executions (
                conversation_id, step_index, tool_name, target_path, is_error, is_verify_cmd, is_inherited
            ) VALUES ('gf-root-2', 1, 'edit_file', '/repo/src/c.py', 0, 0, 0)
            """
        )
        conn.execute(
            """
            INSERT INTO git_session_correlations (
                root_id, project, repo_root, matched_commits,
                net_lines_added, net_lines_deleted,
                revert_commits_48h, followup_fix_commits_48h,
                lines_authored_7d, lines_survived_7d, computed_at
            ) VALUES ('gf-root-2', 'proj-a', '/repo', 2, 500, 50, 0, 1, 500, 400, ?)
            """,
            (ts_recent,),
        )
        conn.commit()
        res_pair = query_workflow_roi_data(conn, tz="UTC", days=30, bucket="medium")
        assert res_pair["has_git_correlations"] is True
        gf_pair = {c["cohort"]: c for c in res_pair["cohorts"]}["goldfish"]
        assert gf_pair["trees"] == 2
        assert gf_pair["git_matched_trees"] == 1
        assert gf_pair["git_followup_fix_rate"] == 100.0
        assert gf_pair["git_revert_rate"] == 0.0


def test_goldfish_catch_rate_none_when_workflow_metrics_missing(tmp_path: Path):
    db_file = tmp_path / "legacy_gf.db"
    conn = sqlite3.connect(db_file)
    conn.row_factory = sqlite3.Row
    ts_recent = _iso_days_ago(1)
    conn.executescript(
        """
        CREATE TABLE conversations (
            id TEXT PRIMARY KEY,
            root_id TEXT,
            parent_id TEXT,
            project TEXT,
            created_at TEXT,
            updated_at TEXT,
            user_prompts INTEGER DEFAULT 0,
            tool_calls_count INTEGER DEFAULT 0,
            failed_tool_calls INTEGER DEFAULT 0,
            lines_written INTEGER DEFAULT 0,
            lines_edited INTEGER DEFAULT 0,
            billed_cost REAL DEFAULT 0.0,
            active_agent_seconds REAL DEFAULT 0.0,
            active_pairing_seconds REAL DEFAULT 0.0,
            subagent_type TEXT
        );
        """
    )
    conn.execute(
        """
        INSERT INTO conversations VALUES (
            'r1', 'r1', NULL, 'proj-a', ?, ?, 2, 5, 0, 100, 50, 1.0, 100.0, 50.0, NULL
        )
        """,
        (ts_recent, ts_recent),
    )
    conn.execute(
        """
        INSERT INTO conversations VALUES (
            's1', 'r1', 'r1', 'proj-a', ?, ?, 0, 3, 0, 0, 0, 0.5, 50.0, 0.0, 'spec-adherence-goldfish'
        )
        """,
        (ts_recent, ts_recent),
    )
    conn.commit()
    try:
        res = query_workflow_roi_data(conn, tz="UTC", days=30, bucket="small")
        assert res["goldfish_summary"]["total_runs"] == 1
        assert res["goldfish_summary"]["catch_rate"] is None
    finally:
        conn.close()


def test_session_workflow_enrichment_chunking_and_verify_fields(tmp_path: Path):
    db_file = tmp_path / "enrichment.db"
    init_db(db_file)
    ts = _iso_days_ago(1)

    with get_db_connection(db_file) as conn:
        conn.execute(
            """
            INSERT INTO conversations (
                id, title, project, model_name, created_at, updated_at,
                total_steps, total_tokens, active_agent_seconds, active_pairing_seconds,
                parent_id, root_id, depth, billed_cost
            ) VALUES (
                'v-root', 'Verify Test', 'proj-a', 'Gemini 2.5 Pro', ?, ?,
                5, 10000, 100.0, 50.0,
                NULL, 'v-root', 0, 1.0
            )
            """,
            (ts, ts),
        )
        # 1 passed + 1 unresolved (exit_code=NULL, is_error=0) verify command
        conn.execute(
            """
            INSERT INTO workflow_metrics (
                conversation_id, verify_cmds, verify_passes, verify_fails
            ) VALUES ('v-root', 2, 1, 0)
            """
        )
        conn.execute(
            """
            INSERT INTO tool_executions (
                conversation_id, step_index, tool_name, command_line, exit_code, is_error, is_verify_cmd
            ) VALUES
                ('v-root', 1, 'run_command', 'pytest -q', 0, 0, 1),
                ('v-root', 2, 'run_command', 'pytest -q', NULL, 0, 1)
            """
        )
        conn.commit()

        # >950 conversation IDs should not hit SQLite variable limit
        many_nodes = [{"id": "v-root", "billed_cost": 1.0, "subagent_type": None}] + [
            {"id": f"fake-{i}", "billed_cost": 0.0, "subagent_type": None}
            for i in range(960)
        ]
        enr = query_session_workflow_enrichment(conn, "v-root", many_nodes)
        assert enr["verify_cmds"] == 2
        assert enr["verify_passed"] == 1
        assert enr["verify_failed"] == 0
        assert enr["verify_resolved"] == 1
        assert enr["verify_pass_rate"] == 100.0

        with patch(
            "context_monitor.dashboard.api_routes.query_quota_data", return_value={}
        ):
            detail = api_routes.query_session_details(conn, "v-root", tz="UTC")
        fs = detail["fleet_summary"]
        assert fs["verify_cmds"] == 2
        assert fs["verify_passed"] == 1
        assert fs["verify_failed"] == 0
        assert fs["verify_resolved"] == 1
        assert fs["verify_pass_rate"] == 100.0


def test_query_workflow_roi_matrix_matches_individual_calls(tmp_path: Path):
    from context_monitor.workflow_roi_queries import query_workflow_roi_matrix

    db_file = tmp_path / "matrix.db"
    _seed_roi_db(db_file)
    days_list = ("30", "90", "all")
    buckets = ("small", "medium", "large", "zero_edit", "all")

    with get_db_connection(db_file) as conn:
        matrix = query_workflow_roi_matrix(
            conn, tz="UTC", project=None, days_list=days_list, buckets=buckets
        )
        assert hasattr(api_routes, "query_workflow_roi_matrix")
        expected_keys = {f"{d}:{b}" for d in days_list for b in buckets}
        assert set(matrix.keys()) == expected_keys
        for d in days_list:
            for b in buckets:
                expected = query_workflow_roi_data(
                    conn,
                    tz="UTC",
                    project=None,
                    days=(None if d == "all" else int(d)),
                    bucket=b,
                )
                assert matrix[f"{d}:{b}"] == expected


def test_query_summary_data_project_all_matches_none(tmp_path: Path):
    db_file = tmp_path / "summary_all.db"
    _seed_roi_db(db_file)

    with get_db_connection(db_file) as conn:
        with patch(
            "context_monitor.dashboard.api_routes.query_quota_data", return_value={}
        ):
            s_none = api_routes.query_summary_data(conn, tz="UTC", project=None)
            s_all = api_routes.query_summary_data(conn, tz="UTC", project="all")
    assert s_all == s_none


def test_query_timeline_data_cycle_bounds_and_missing_tool_executions(tmp_path: Path):
    db_file = tmp_path / "cycle_bounds.db"
    init_db(db_file)
    now_utc = datetime.now(timezone.utc).replace(microsecond=0)
    reset_dt = (now_utc + timedelta(days=3)).replace(hour=12, minute=0, second=0)
    start_dt = reset_dt - timedelta(days=7)
    pre_cycle_ts = (start_dt - timedelta(hours=2)).isoformat().replace("+00:00", "Z")
    in_cycle_ts = (start_dt + timedelta(hours=2)).isoformat().replace("+00:00", "Z")
    start_day_key = start_dt.strftime("%Y-%m-%d")

    with get_db_connection(db_file) as conn:
        conn.execute(
            """
            INSERT INTO quota_state (
                bucket_id, group_name, window, remaining_fraction, reset_time, calibrated_capacity, fetched_at
            ) VALUES (
                'gemini-weekly', 'Gemini Models', 'weekly', 0.8, ?, 700.0, ?
            )
            """,
            (
                reset_dt.isoformat().replace("+00:00", "Z"),
                now_utc.isoformat().replace("+00:00", "Z"),
            ),
        )
        conn.execute(
            """
            INSERT INTO conversations (
                id, title, project, model_name, created_at, updated_at,
                active_agent_seconds, active_pairing_seconds
            ) VALUES
                ('pre-cycle', 'Before Cycle', 'proj-a', 'Gemini 2.5 Pro', ?, ?, 500.0, 400.0),
                ('in-cycle', 'In Cycle', 'proj-a', 'Gemini 2.5 Pro', ?, ?, 120.0, 60.0)
            """,
            (pre_cycle_ts, pre_cycle_ts, in_cycle_ts, in_cycle_ts),
        )
        conn.execute(
            """
            INSERT INTO tool_executions (conversation_id, step_index, tool_name)
            VALUES
                ('pre-cycle', 1, 'write_file'),
                ('pre-cycle', 2, 'write_file'),
                ('in-cycle', 1, 'read_file')
            """
        )
        conn.execute(
            """
            INSERT INTO steps (
                conversation_id, step_index, created_at, source, step_type,
                est_tokens, model_name, billed_cost,
                billed_input_tokens, billed_output_tokens, is_inherited
            ) VALUES (
                'in-cycle', 1, ?, 'assistant', 'PLANNER_RESPONSE',
                1000, 'Gemini 2.5 Pro', 0.5, 800, 200, 0
            )
            """,
            (in_cycle_ts,),
        )
        conn.execute(
            """
            INSERT INTO hourly_step_rollups (
                hour_key, conversation_id, step_count, est_tokens,
                billed_tokens, billed_cost, billed_input_tokens,
                cache_read_tokens, cache_savings_cost
            ) VALUES (?, 'in-cycle', 1, 1000, 1000, 0.5, 800, 0, 0.0)
            """,
            (in_cycle_ts[:13],),
        )
        conn.commit()

        tl = api_routes.query_timeline_data(conn, days="cycle", tz="UTC")
        by_day = {item["day"]: item for item in tl}
        row = by_day[start_day_key]
        assert row["pairing_seconds"] == 60.0
        assert row["agent_seconds"] == 120.0
        # Only 1 read_file (in-cycle) vs 2 write_file (pre-cycle)
        assert row["saved_seconds"] > 0
        assert row["saved_seconds"] < 120

        # Missing tool_executions table must not raise OperationalError
        conn.execute("DROP TABLE tool_executions")
        conn.commit()
        tl_no_te = api_routes.query_timeline_data(conn, days="cycle", tz="UTC")
        assert isinstance(tl_no_te, list)


def test_parse_to_local_dt_naive_utc_and_string_tz():
    res = api_routes.parse_to_local_dt("2026-10-14 22:00:00", "UTC")
    assert res is not None
    assert res.isoformat() == "2026-10-14T22:00:00+00:00"


def test_export_standalone_html_escapes_script_tag(tmp_path: Path):
    db_file = tmp_path / "escape.db"
    _seed_roi_db(db_file)
    out_html = tmp_path / "escaped.html"
    with get_db_connection(db_file) as conn:
        conn.execute(
            "UPDATE conversations SET title = ? WHERE id = 'gf-root'",
            ("Bad </script><img src=x onerror=alert(1)>",),
        )
        conn.commit()

    with (
        patch.object(server, "get_db_connection", lambda: get_db_connection(db_file)),
        patch.object(server, "init_db", lambda: None),
        patch(
            "context_monitor.dashboard.api_routes.query_quota_data", return_value={}
        ),
    ):
        server.export_standalone_html(out_html, include_conversations=True, tz="UTC")
    html_text = out_html.read_text(encoding="utf-8")
    assert "</script><img" not in html_text
    assert "\\u003c/script\\u003e" in html_text
