"""
Tests for Dashboard Quota Integration, API Routes, SSE Stream, and Frontend Invariants
--------------------------------------------------------------------------------------
Covers /api/quota, /events, /api/stream, /api/conversations/<id>, summary & session quota metrics,
zero polling invariant, static charts invariant, and standalone HTML export.
"""

from __future__ import annotations

import json
import re
import socket
import subprocess
import threading
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from context_monitor.dashboard import api_routes, server
from context_monitor.dashboard.api_routes import query_activity_matrix
from context_monitor.db import (
    get_db_connection,
    init_db,
    insert_quota_reset_events,
    upsert_quota_state,
)

get_connection = get_db_connection


@pytest.fixture
def temp_db(tmp_path: Path):
    """Creates a fresh temporary SQLite test database initialized with full schema."""
    db_file = tmp_path / "temp_dashboard.db"
    init_db(db_file)
    return db_file


@pytest.fixture
def test_db(tmp_path: Path):
    """Creates a temporary SQLite test database initialized with full schema and fresh quota state."""
    db_file = tmp_path / "test_dashboard.db"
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

        # Seed conversations: 1 root thread and 1 subagent
        conn.execute(
            """
            INSERT INTO conversations (
                id, title, project, model_name, created_at, updated_at,
                total_steps, total_tokens, billed_cost, billed_input_tokens, billed_output_tokens,
                parent_id, root_id, depth, subagent_role, subagent_type,
                active_agent_seconds, active_pairing_seconds
            ) VALUES (
                'root-conv-1', 'Root Task Conversation', 'test-proj', 'Gemini 3.8 Flash (High)',
                '2026-10-14T10:00:00Z', '2026-10-14T10:30:00Z',
                10, 50000, 7.00, 40000, 10000,
                NULL, 'root-conv-1', 0, NULL, NULL,
                300.0, 120.0
            )
            """
        )
        conn.execute(
            """
            INSERT INTO conversations (
                id, title, project, model_name, created_at, updated_at,
                total_steps, total_tokens, billed_cost, billed_input_tokens, billed_output_tokens,
                parent_id, root_id, depth, subagent_role, subagent_type,
                active_agent_seconds, active_pairing_seconds
            ) VALUES (
                'sub-conv-1', 'Subagent Worker 1', 'test-proj', 'Gemini 3.8 Flash (High)',
                '2026-10-14T10:05:00Z', '2026-10-14T10:25:00Z',
                5, 20000, 3.50, 15000, 5000,
                'root-conv-1', 'root-conv-1', 1, 'code-reviewer', 'subagent',
                150.0, 0.0
            )
            """
        )

        # Seed steps for root conversation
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
                ("root-conv-1", idx, 2.0 * idx),
            )
        conn.commit()
    return db_file


def test_query_quota_data(test_db: Path):
    """Verifies query_quota_data returns valid bucket structures and model-routed metrics."""
    with patch(
        "context_monitor.quota.discover_language_server_credentials",
        return_value=(None, None),
    ):
        with get_db_connection(test_db) as conn:
            q_data = api_routes.query_quota_data(
                conn, model_name="Gemini 3.8 Flash (High)", billed_cost=7.0
            )

    assert "gemini-weekly" in q_data
    assert "gemini-5h" in q_data
    assert "3p-weekly" in q_data
    assert "3p-5h" in q_data

    # Gemini weekly capacity calibrated to 700.0 in test_db
    assert q_data["gemini-weekly"]["calibrated_capacity"] == 700.0
    assert q_data["gemini-weekly"]["quota_remaining_pct"] == 85.0
    assert q_data["gemini-weekly"]["turn_pct"] == 1.0  # 7.0 / 700.0 * 100

    # 3P model routing check
    with patch(
        "context_monitor.quota.discover_language_server_credentials",
        return_value=(None, None),
    ):
        with get_db_connection(test_db) as conn:
            q_claude = api_routes.query_quota_data(
                conn, model_name="Claude 3.7 Sonnet", billed_cost=4.0
            )
    assert q_claude["pricing_key"] == "claude"
    assert q_claude["bucket_prefix"] == "3p"
    assert q_claude["weekly_pct"] == 2.0  # 4.0 / 200.0 * 100


def test_query_summary_data_quota_enrichment(test_db: Path):
    """Verifies query_summary_data enriches summary payload with quota metrics."""
    with patch(
        "context_monitor.quota.discover_language_server_credentials",
        return_value=(None, None),
    ):
        with get_db_connection(test_db) as conn:
            summary = api_routes.query_summary_data(conn)

    assert "quota" in summary
    assert "quota_summary" in summary

    quota = summary["quota"]
    assert "gemini-weekly" in quota
    assert quota["gemini-weekly"]["calibrated_capacity"] == 700.0

    qs = summary["quota_summary"]
    assert qs["gemini-weekly"]["quota_remaining_pct"] == 85.0
    assert qs["gemini-5h"]["quota_remaining_pct"] == 90.0
    assert qs["3p-weekly"]["quota_remaining_pct"] == 95.0
    assert qs["3p-5h"]["quota_remaining_pct"] == 98.0

    # Timing and force multiplier metrics
    assert summary["total_pairing_work"] == 120.0
    assert summary["total_agent_work"] == 450.0
    assert summary["force_multiplier"] == 4.8
    assert summary["effective_output_hours"] == 0.2


def test_query_conversations_list_quota_enrichment(test_db: Path):
    """Verifies query_conversations_list includes session and fleet quota percentages."""
    with patch(
        "context_monitor.quota.discover_language_server_credentials",
        return_value=(None, None),
    ):
        with get_db_connection(test_db) as conn:
            convs = api_routes.query_conversations_list(conn, view_mode="hierarchy")

    assert len(convs) >= 1
    root = next(c for c in convs if c["id"] == "root-conv-1")

    # Root session billed_cost = 7.0, capacity = 700.0 -> weekly_quota_pct = 1.0%
    assert root["weekly_quota_pct"] == 1.0
    assert root["five_hour_quota_pct"] == 2.8  # 7.0 / 250.0 * 100
    assert root["active_agent_seconds"] == 300.0
    assert root["fleet_agent_seconds"] == 450.0
    assert root["active_pairing_seconds"] == 120.0

    # Fleet includes subagent (7.0 + 3.5 = 10.5) -> fleet_weekly_quota_pct = 1.5%
    assert root["fleet_cost"] == 10.50
    assert root["fleet_weekly_quota_pct"] == 1.5
    assert root["fleet_5h_quota_pct"] == 4.2  # 10.5 / 250.0 * 100

    # Subagent in root subagents list
    assert len(root["subagents"]) == 1
    sub = root["subagents"][0]
    assert sub["id"] == "sub-conv-1"
    assert sub["weekly_quota_pct"] == 0.5  # 3.5 / 700.0 * 100
    assert sub["active_agent_seconds"] == 150.0
    assert sub["fleet_agent_seconds"] == 150.0
    assert sub["active_pairing_seconds"] == 0.0


def test_query_conversations_list_nested_subagent_fleet_timing(tmp_path: Path):
    """Verifies that multi-tier subagents (depth > 1) roll up descendant agent seconds."""
    db_file = tmp_path / "test_nested_fleet.db"
    init_db(db_file)
    with get_db_connection(db_file) as conn:
        # Root Coordinator (depth 0)
        conn.execute(
            """
            INSERT INTO conversations (
                id, title, project, parent_id, root_id, depth,
                active_agent_seconds, active_pairing_seconds, duration_seconds
            ) VALUES ('root-n1', 'Root Coordinator', 'test-p', NULL, 'root-n1', 0, 200.0, 100.0, 500.0)
            """
        )
        # Subagent 1 (depth 1, child of root-n1)
        conn.execute(
            """
            INSERT INTO conversations (
                id, title, project, parent_id, root_id, depth,
                active_agent_seconds, active_pairing_seconds, duration_seconds
            ) VALUES ('sub-n1', 'Subagent Worker', 'test-p', 'root-n1', 'root-n1', 1, 150.0, 0.0, 300.0)
            """
        )
        # Subagent 2 (depth 2, child of sub-n1)
        conn.execute(
            """
            INSERT INTO conversations (
                id, title, project, parent_id, root_id, depth,
                active_agent_seconds, active_pairing_seconds, duration_seconds
            ) VALUES ('sub-n2', 'Nested Subagent Worker', 'test-p', 'sub-n1', 'root-n1', 2, 50.0, 0.0, 100.0)
            """
        )
        conn.commit()

        convs = api_routes.query_conversations_list(conn, view_mode="hierarchy")
        assert len(convs) == 1
        root = convs[0]
        assert root["id"] == "root-n1"
        assert root["active_agent_seconds"] == 200.0
        # Root fleet: 200 + 150 + 50 = 400.0
        assert root["fleet_agent_seconds"] == 400.0
        assert root["active_pairing_seconds"] == 100.0

        subagents = root["subagents"]
        assert len(subagents) == 2
        s1 = next(s for s in subagents if s["id"] == "sub-n1")
        s2 = next(s for s in subagents if s["id"] == "sub-n2")

        # Subagent 1 has depth 1 and child sub-n2: fleet = 150 + 50 = 200.0
        assert s1["active_agent_seconds"] == 150.0
        assert s1["fleet_agent_seconds"] == 200.0
        assert s1["active_pairing_seconds"] == 0.0

        # Subagent 2 has depth 2 and no children: fleet = 50.0
        assert s2["active_agent_seconds"] == 50.0
        assert s2["fleet_agent_seconds"] == 50.0
        assert s2["active_pairing_seconds"] == 0.0


def test_query_session_details_quota_enrichment(test_db: Path):
    """Verifies query_session_details enriches steps, subagents, and top-level quota."""
    with patch(
        "context_monitor.quota.discover_language_server_credentials",
        return_value=(None, None),
    ):
        with get_db_connection(test_db) as conn:
            details = api_routes.query_session_details(conn, "root-conv-1")

    assert details is not None
    assert "quota" in details
    assert details["quota"]["weekly_pct"] == 1.0

    # Step quota percentages
    steps = details["steps"]
    assert len(steps) == 3
    # Step 1: cost 2.0 -> 2.0 / 700.0 * 100 = 0.2857%
    assert round(steps[0]["weekly_quota_pct"], 4) == 0.2857
    assert round(steps[0]["five_hour_quota_pct"], 4) == 0.8

    # Subagent node quota percentages
    children = details["children"]
    assert len(children) == 1
    assert children[0]["weekly_quota_pct"] == 0.5

    # Fleet summary
    fleet = details["fleet_summary"]
    assert fleet["total_cost"] == 10.50
    assert fleet["weekly_quota_pct"] == 1.5
    assert fleet["total_agent_seconds"] == 450.0
    assert fleet["total_pairing_seconds"] == 120.0


def test_server_http_and_sse_endpoints(test_db: Path):
    """Verifies server routes /api/quota, /api/conversations/<id>, and SSE /events /api/stream."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("", 0))
        port = s.getsockname()[1]

    # Patch get_db_connection in server, and discover_language_server_credentials
    with (
        patch(
            "context_monitor.dashboard.server.get_db_connection",
            lambda *args, **kwargs: get_db_connection(test_db),
        ),
        patch(
            "context_monitor.quota.discover_language_server_credentials",
            return_value=(None, None),
        ),
    ):
        httpd = server.ThreadingHTTPServer(
            ("127.0.0.1", port), server.DashboardHTTPHandler
        )
        server_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        server_thread.start()

        base_url = f"http://127.0.0.1:{port}"

        try:
            # 1. Test /api/quota
            req = urllib.request.Request(f"{base_url}/api/quota")
            with urllib.request.urlopen(req, timeout=5) as resp:
                assert resp.status == 200
                data = json.loads(resp.read().decode("utf-8"))
                assert "gemini-weekly" in data
                assert data["gemini-weekly"]["calibrated_capacity"] == 700.0

            # 2. Test /api/quota with model param
            req = urllib.request.Request(
                f"{base_url}/api/quota?model=Claude%203.7%20Sonnet"
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                assert resp.status == 200
                data = json.loads(resp.read().decode("utf-8"))
                assert data["bucket_prefix"] == "3p"

            # 2b. Test /api/quota with cost and model param
            req = urllib.request.Request(
                f"{base_url}/api/quota?model=Gemini%203.8%20Flash%20(High)&cost=14.0"
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                assert resp.status == 200
                data = json.loads(resp.read().decode("utf-8"))
                assert data["weekly_pct"] == 2.0
                assert data["gemini-weekly"]["turn_pct"] == 2.0

            # 3. Test /api/conversations/<id> alias for session details
            req = urllib.request.Request(f"{base_url}/api/conversations/root-conv-1")
            with urllib.request.urlopen(req, timeout=5) as resp:
                assert resp.status == 200
                data = json.loads(resp.read().decode("utf-8"))
                assert data["conversation"]["id"] == "root-conv-1"
                assert "quota" in data
                assert data["weekly_quota_pct"] == 1.0

            # 3b. Test /api/conversations/<id>/ with trailing slash
            req = urllib.request.Request(f"{base_url}/api/conversations/root-conv-1/")
            with urllib.request.urlopen(req, timeout=5) as resp:
                assert resp.status == 200
                data = json.loads(resp.read().decode("utf-8"))
                assert data["conversation"]["id"] == "root-conv-1"
                assert "quota" in data
                assert data["weekly_quota_pct"] == 1.0

            # 4. Test SSE endpoints: /events and /api/stream receive initial connected event with quota
            for sse_path in ("/events", "/api/stream", "/api/events"):
                req = urllib.request.Request(f"{base_url}{sse_path}")
                with urllib.request.urlopen(req, timeout=5) as resp:
                    assert resp.status == 200
                    line1 = resp.readline().decode("utf-8")
                    line2 = resp.readline().decode("utf-8")
                    assert "event: connected" in line1
                    assert "data: " in line2
                    event_data = json.loads(line2.replace("data: ", "").strip())
                    assert "quota" in event_data
                    assert (
                        event_data["quota"]["gemini-weekly"]["calibrated_capacity"]
                        == 700.0
                    )

        finally:
            httpd.shutdown()
            server_thread.join(timeout=2)


def test_dashboard_frontend_invariants():
    """
    Verifies critical frontend architectural invariants:
    - Zero polling: No setInterval/setTimeout loops fetching data in client JS.
    - Static charts: Chart animations disabled and transitions none.
    - Subscription Quota UI elements present in templates/index.html.
    """
    dashboard_dir = (
        Path(__file__).resolve().parent.parent / "src" / "context_monitor" / "dashboard"
    )
    html_file = dashboard_dir / "templates" / "index.html"
    js_file = dashboard_dir / "static" / "script.js"

    html_content = html_file.read_text(encoding="utf-8")
    js_content = js_file.read_text(encoding="utf-8")

    # Invariant 1: Zero polling
    assert "setInterval(" not in js_content, (
        "Client JS must not use setInterval polling loops"
    )
    assert "setInterval(" not in html_content, (
        "HTML must not use setInterval polling loops"
    )

    # Invariant 2: Static charts (Chart animations disabled)
    assert (
        "Chart.defaults.animation = false" in js_content
        or "animation: false" in js_content
        or "duration: 0" in js_content
    ), "Static charts invariant violated: chart animations must be disabled"

    # Quota UI elements in index.html
    assert (
        "Subscription Quotas &amp; Rate Limits" in html_content
        or "Subscription Quotas & Rate Limits" in html_content
    )
    assert "quotaSection" in html_content
    assert "quotaGeminiWeeklyRem" in html_content
    assert "quotaGemini5hRem" in html_content
    assert "quota3pWeeklyRem" in html_content
    assert "quota3p5hRem" in html_content
    assert "sessionQuotaImpactBanner" in html_content
    assert "sessionQuotaImpactWk" in html_content
    assert "sessionQuotaImpact5h" in html_content
    assert "quotaCalibrationNote" in html_content
    assert "pacingBadge" in html_content
    assert "End-of-Week Projection" in html_content
    assert "5-Hour Cycle Pace" in html_content
    assert "Cost (% Quota)" in html_content

    # Turn Inspector quota in script.js
    assert "weekly_quota_pct" in js_content
    assert "stepCostStr" in js_content

    # SSE listeners in script.js
    assert "connected" in js_content
    assert "db_update" in js_content
    assert "quota_update" in js_content
    assert "renderQuotaSection" in js_content
    assert "pacingBadge" in js_content
    assert "weekly_pacing" in js_content
    assert "five_hour_pacing" in js_content
    assert "projected_weekly_pct" in js_content
    assert "pacing_status" in js_content

    # Token Consumption Velocity % Quota Integration
    assert "% weekly quota capacity" in html_content
    assert "Est. API Value ($ / % wk)" in js_content
    assert "currentWeeklyQuotaCapacity" in js_content
    assert "% of weekly quota" in js_content
    assert "wk quota" in js_content
    assert "geminiWeeklyBucket" in js_content
    assert "weeklyCalibratedCapacity" in js_content

    assert "cardForceMultiplier" in html_content
    assert "kpiForceMultiplier" in html_content
    assert "kpiForceMultiplierSub" in html_content
    assert "Force Multiplier" in html_content
    assert (
        "grid-cols-2 md:grid-cols-3 lg:grid-cols-6" in html_content
        or "grid-cols-2 md:grid-cols-3 lg:grid-cols-5" in html_content
    )
    assert "border-l-4 border-l-cyan-500" in html_content
    assert "bg-cyan-500/10 text-cyan-400" in html_content
    assert 'data-lucide="rocket"' in html_content
    assert (
        "Pairing Force Multiplier: (Human Pairing + Agent Work + Dev Time Saved) / Human Pairing (capped at 15m AFK)"
        in html_content
    )
    assert "cardForceMultiplier" in js_content
    assert "kpiForceMultiplier" in js_content
    assert "kpiForceMultiplierSub" in js_content
    assert "force_multiplier" in js_content
    assert (
        "(Human Pairing + Agent Work + Dev Time Saved) / Human Pairing (capped at 15m AFK)"
        in js_content
    )
    assert "• Effective Engineering Output: ~" in js_content
    assert "• Human Pairing Time:" in js_content
    assert "• Agent Work Time:" in js_content
    assert "• Equivalent Dev Time Saved: ~" in js_content
    assert "• Direct speed-up ratio: +" in js_content
    assert "speed-up vs manual" in js_content

    # Agent Work Time and Pairing Time KPI card invariants
    assert "cardActiveTime" in html_content
    assert "Agent Work Time" in html_content
    assert "kpiPairingSub" in html_content
    assert (
        "Agent Execution Time: Pure active LLM reasoning & tool runs across root + fleet. Inter-Turn Human Pairing Time: Reading/thinking/writing time (capped at 15m AFK). Total Wall-Clock Span: Open session lifecycle."
        in html_content
    )
    assert "cardActiveTime" in js_content
    assert "kpiPairingSub" in js_content
    assert "Agent Execution Time:" in js_content
    assert "Inter-Turn Human Pairing Time:" in js_content

    # Prompt cache rate & savings UI invariants (Task 5)
    for dom_id in (
        "cardApiValue",
        "kpiCacheSavings",
        "cardDiagCacheRate",
        "diagCacheRate",
        "diagCacheBar",
        "diagCacheTokens",
        "diagCacheSavings",
        "btnTmCache",
        "modalCacheRateCard",
        "modalCacheRate",
    ):
        assert dom_id in html_content, f"Missing {dom_id} in index.html"
        assert dom_id in js_content, f"Missing {dom_id} in script.js"

    # Accurate re-read tooltips (must not claim context cache efficiency/health)
    assert "Measures context cache efficiency" not in html_content
    assert "Context cache health" not in html_content
    assert "Context cache health" not in js_content
    assert "Measures file inspection efficiency" in html_content
    assert "File re-read health" in html_content
    assert "File re-read health" in js_content


def test_standalone_html_export_quota(test_db: Path, tmp_path: Path):
    """Verifies standalone HTML export embeds quota in STATIC_DATA and includes quota UI."""
    out_file = tmp_path / "standalone_export.html"
    with (
        patch(
            "context_monitor.dashboard.server.get_db_connection",
            lambda *args, **kwargs: get_db_connection(test_db),
        ),
        patch(
            "context_monitor.quota.discover_language_server_credentials",
            return_value=(None, None),
        ),
    ):
        server.export_standalone_html(out_file)

    assert out_file.exists()
    html = out_file.read_text(encoding="utf-8")
    assert "<!DOCTYPE html>" in html
    assert "STATIC_DATA" in html
    assert '"quota":' in html
    assert '"timeline_cycle":' in html
    assert '"token_velocity":' in html
    assert '"hourly_series":' in html
    assert "quotaGeminiWeeklyRem" in html
    assert "Subscription Quotas" in html
    assert "24x7 Activity Matrix Weighted" in html
    assert "Linear Wall-Clock" in html
    assert "cardForceMultiplier" in html
    assert "kpiForceMultiplier" in html
    assert "Force Multiplier" in html


def test_build_static_bundle(test_db: Path):
    """Verifies build_static_bundle constructs the full static bundle including timeline_cycle."""
    conn = get_db_connection(test_db)
    try:
        # 1. Default invocation
        bundle = server.build_static_bundle(conn)
        assert isinstance(bundle, dict)
        expected_keys = {
            "summary",
            "timeline",
            "timeline_cycle",
            "cost_by_project",
            "tools",
            "mcp",
            "hot_files",
            "activity_matrix",
            "conversations",
            "quota",
        }
        assert expected_keys.issubset(bundle.keys())
        assert isinstance(bundle["timeline_cycle"], list)
        assert len(bundle["timeline_cycle"]) > 0
        for item in bundle["timeline_cycle"]:
            assert "day" in item
            assert "tokens" in item
            assert "cost" in item
            assert "label" in item
            assert "is_start" in item
            assert "is_reset" in item
            assert "is_future" in item

        # 2. Parameterized invocation with timezone and project
        bundle_proj = server.build_static_bundle(
            conn,
            target_tz="America/New_York",
            project="test-project",
            include_conversations=True,
        )
        assert isinstance(bundle_proj["timeline_cycle"], list)
        assert isinstance(bundle_proj["conversations"], list)
    finally:
        conn.close()


def test_standalone_html_export_cycle_offline_execution(test_db: Path, tmp_path: Path):
    """Verifies static offline HTML export embeds timeline_cycle, and that the actual
    embedded window.fetch router and script.js render cycle data immediately with 0 network requests."""
    out_file = tmp_path / "standalone_export.html"
    with (
        patch(
            "context_monitor.dashboard.server.get_db_connection",
            lambda *args, **kwargs: get_db_connection(test_db),
        ),
        patch(
            "context_monitor.quota.discover_language_server_credentials",
            return_value=(None, None),
        ),
    ):
        server.export_standalone_html(out_file, tz="America/Chicago")

    assert out_file.exists()
    html = out_file.read_text(encoding="utf-8")
    assert '"timeline_cycle":' in html
    assert "days=cycle" in html

    # Extract the actual embedded JS block produced by server.py
    embedded_match = re.search(
        r"<script>(\s*const IS_STATIC_EXPORT = true;[\s\S]*?)</script>", html
    )
    assert embedded_match is not None, (
        "Embedded static JS block was not found in exported HTML"
    )
    embedded_js = embedded_match.group(1)

    node_script = f"""
    const fs = require('fs');
    const scriptCode = fs.readFileSync('src/context_monitor/dashboard/static/script.js', 'utf8');

    // 1. Initialize browser window mock
    const window = {{
      location: {{ search: '' }},
      addEventListener: () => {{}},
      history: {{ pushState: () => {{}} }}
    }};

    // 2. Evaluate the REAL embedded JS block from the exported HTML file
    const evalEmbedded = new Function('window', `{embedded_js}; return {{ STATIC_DATA, IS_STATIC_EXPORT }};`);
    const {{ STATIC_DATA, IS_STATIC_EXPORT }} = evalEmbedded(window);

    // Verify window.fetch was attached and routes days=cycle to STATIC_DATA.timeline_cycle
    if (typeof window.fetch !== 'function') {{
      throw new Error('window.fetch was not registered by exported embedded JS');
    }}

    async function runStaticOfflineTest() {{
      // Verify direct mock fetch calls on the exported window.fetch
      const cycleFetchRes = await (await window.fetch('/api/timeline?days=cycle&tz=America/Chicago')).json();
      if (!Array.isArray(cycleFetchRes) || cycleFetchRes.length !== STATIC_DATA.timeline_cycle.length) {{
        throw new Error('Exported window.fetch failed to return timeline_cycle on /api/timeline?days=cycle');
      }}

      const standardFetchRes = await (await window.fetch('/api/timeline?days=30')).json();
      if (!Array.isArray(standardFetchRes) || standardFetchRes.length !== STATIC_DATA.timeline.length) {{
        throw new Error('Exported window.fetch failed to return standard timeline on non-cycle request');
      }}

      // Set up spy on window.fetch to count subsequent network requests
      let fetchCalls = [];
      const realExportedFetch = window.fetch;
      window.fetch = async (...args) => {{
        fetchCalls.push(args[0]);
        return realExportedFetch(...args);
      }};

      const mockCanvas = {{ getContext: () => ({{}}) }};
      const elements = {{}};
      const getEl = (id) => {{
        if (id === 'timelineChart') return mockCanvas;
        if (!elements[id]) {{
          elements[id] = {{ textContent: '', className: '', style: {{}}, options: [], classList: {{ remove: () => {{}}, add: () => {{}} }}, appendChild: () => {{}}, addEventListener: () => {{}} }};
        }}
        return elements[id];
      }};
      const mockDocument = {{
        getElementById: getEl,
        querySelectorAll: () => [],
        createElement: () => ({{ value: '', textContent: '' }}),
        addEventListener: () => {{}}
      }};
      const mockChart = {{
        defaults: {{ font: {{}}, elements: {{}}, plugins: {{}} }},
        register: () => {{}}
      }};

      let capturedConfig = null;
      const modCode = scriptCode.replace(
        'function upsertChart(existingChart, canvas, config) {{',
        'function upsertChart(existingChart, canvas, config) {{ capturedConfig = config; return {{ update: () => {{}} }};'
      );

      const fn = new Function('window', 'document', 'Chart', 'lucide', 'fetch', 'STATIC_DATA', 'IS_STATIC_EXPORT', `
        ${{modCode}}
        return {{
          setTimelineRange,
          renderTimelineChart,
          getCycleTimelineData: () => cycleTimelineData,
          getCachedCycleProject: () => cachedCycleProject,
          getConfig: () => capturedConfig,
          getFetchCalls: () => fetchCalls,
          mockFetch: window.fetch
        }};
      `);

      const api = fn(window, mockDocument, mockChart, {{ createIcons: () => {{}} }}, window.fetch, STATIC_DATA, IS_STATIC_EXPORT);

      // Verify cycleTimelineData and cachedCycleProject were initialized synchronously from STATIC_DATA
      const initialCycle = api.getCycleTimelineData();
      if (!initialCycle || initialCycle.length !== STATIC_DATA.timeline_cycle.length) {{
        throw new Error('cycleTimelineData was not pre-initialized from STATIC_DATA.timeline_cycle');
      }}
      if (api.getCachedCycleProject() !== 'all') {{
        throw new Error('cachedCycleProject was not initialized to "all" in static mode');
      }}

      // Simulate clicking #btnCycle (which calls setTimelineRange('cycle'))
      api.setTimelineRange('cycle');

      // Assert that chart was configured with the static cycle data
      const cfg = api.getConfig();
      if (!cfg || !cfg.data || !cfg.data.labels) {{
        throw new Error('Chart was not rendered after setTimelineRange("cycle")');
      }}
      const expectedFirstLabel = STATIC_DATA.timeline_cycle[0].label;
      const expectedLastLabel = STATIC_DATA.timeline_cycle[STATIC_DATA.timeline_cycle.length - 1].label;
      if (cfg.data.labels[0] !== expectedFirstLabel) {{
        throw new Error(`Expected first boundary label '${{expectedFirstLabel}}', got ${{cfg.data.labels[0]}}`);
      }}
      if (cfg.data.labels[cfg.data.labels.length - 1] !== expectedLastLabel) {{
        throw new Error(`Expected last boundary label '${{expectedLastLabel}}', got ${{cfg.data.labels[cfg.data.labels.length - 1]}}`);
      }}

      // Verify that NO external fetch calls were made (zero network requests, instant offline render)
      const zeroFetchCalls = fetchCalls.length === 0;
      if (!zeroFetchCalls) {{
        throw new Error("Expected 0 fetch calls for static offline cycle switch, got " + fetchCalls.length + ": " + JSON.stringify(fetchCalls));
      }}

      console.log(JSON.stringify({{
        status: 'ok',
        cycleInitialized: true,
        zeroFetchCalls: zeroFetchCalls,
        firstLabel: cfg.data.labels[0],
        lastLabel: cfg.data.labels[cfg.data.labels.length - 1]
      }}));
    }}

    runStaticOfflineTest().catch(err => {{
      console.error(err);
      process.exit(1);
    }});
    """

    res = subprocess.run(
        ["node", "-e", node_script], capture_output=True, text=True, cwd=Path.cwd()
    )
    assert res.returncode == 0, f"Node script failed: {res.stderr}"
    json_line = [
        line for line in res.stdout.strip().splitlines() if line.startswith("{")
    ][-1]
    data = json.loads(json_line)
    assert data["status"] == "ok"
    assert data["cycleInitialized"] is True
    assert data["zeroFetchCalls"] is True


def test_standalone_html_export_cycle_offline_empty_quota(tmp_path: Path):
    """Verifies static offline HTML export when quota_state table is completely empty:
    gracefully includes 7-day fallback timeline_cycle and renders without crashing or network requests."""
    empty_db = tmp_path / "empty_quota.db"
    init_db(empty_db)
    out_file = tmp_path / "empty_quota_export.html"
    with (
        patch(
            "context_monitor.dashboard.server.get_db_connection",
            lambda *args, **kwargs: get_db_connection(empty_db),
        ),
        patch(
            "context_monitor.quota.discover_language_server_credentials",
            return_value=(None, None),
        ),
    ):
        server.export_standalone_html(out_file, tz="America/Chicago")

    assert out_file.exists()
    html = out_file.read_text(encoding="utf-8")
    assert '"timeline_cycle":' in html

    embedded_match = re.search(
        r"<script>(\s*const IS_STATIC_EXPORT = true;[\s\S]*?)</script>", html
    )
    assert embedded_match is not None
    embedded_js = embedded_match.group(1)

    node_script = f"""
    const fs = require('fs');
    const scriptCode = fs.readFileSync('src/context_monitor/dashboard/static/script.js', 'utf8');

    const window = {{
      location: {{ search: '' }},
      addEventListener: () => {{}},
      history: {{ pushState: () => {{}} }}
    }};

    const evalEmbedded = new Function('window', `{embedded_js}; return {{ STATIC_DATA, IS_STATIC_EXPORT }};`);
    const {{ STATIC_DATA, IS_STATIC_EXPORT }} = evalEmbedded(window);

    let fetchCalls = [];
    window.fetch = async (...args) => {{
      fetchCalls.push(args[0]);
      return {{ json: async () => STATIC_DATA.timeline_cycle }};
    }};

    const mockCanvas = {{ getContext: () => ({{}}) }};
    const elements = {{}};
    const getEl = (id) => {{
      if (id === 'timelineChart') return mockCanvas;
      if (!elements[id]) {{
        elements[id] = {{ textContent: '', className: '', style: {{}}, options: [], classList: {{ remove: () => {{}}, add: () => {{}} }}, appendChild: () => {{}}, addEventListener: () => {{}} }};
      }}
      return elements[id];
    }};
    const mockDocument = {{
      getElementById: getEl,
      querySelectorAll: () => [],
      createElement: () => ({{ value: '', textContent: '' }}),
      addEventListener: () => {{}}
    }};
    const mockChart = {{
      defaults: {{ font: {{}}, elements: {{}}, plugins: {{}} }},
      register: () => {{}}
    }};

    let capturedConfig = null;
    const modCode = scriptCode.replace(
      'function upsertChart(existingChart, canvas, config) {{',
      'function upsertChart(existingChart, canvas, config) {{ capturedConfig = config; return {{ update: () => {{}} }};'
    );

    const fn = new Function('window', 'document', 'Chart', 'lucide', 'fetch', 'STATIC_DATA', 'IS_STATIC_EXPORT', `
      ${{modCode}}
      return {{
        setTimelineRange,
        getCycleTimelineData: () => cycleTimelineData,
        getConfig: () => capturedConfig
      }};
    `);

    const api = fn(window, mockDocument, mockChart, {{ createIcons: () => {{}} }}, window.fetch, STATIC_DATA, IS_STATIC_EXPORT);
    if (!api.getCycleTimelineData() || api.getCycleTimelineData().length !== 7) {{
      throw new Error('Expected 7-day fallback timeline_cycle, got: ' + (api.getCycleTimelineData()?.length));
    }}

    api.setTimelineRange('cycle');
    if (fetchCalls.length !== 0) {{
      throw new Error('Expected 0 fetch calls, got: ' + fetchCalls.length);
    }}
    console.log(JSON.stringify({{ status: 'ok', fallbackLen: api.getCycleTimelineData().length }}));
    """

    res = subprocess.run(
        ["node", "-e", node_script], capture_output=True, text=True, cwd=Path.cwd()
    )
    assert res.returncode == 0, f"Node script failed: {res.stderr}"
    data = json.loads(res.stdout.strip().splitlines()[-1])
    assert data["status"] == "ok"
    assert data["fallbackLen"] == 7


def test_dashboard_velocity_chart_quota_execution():
    """Deeply verifies velocity chart quota capacity, yCost dual axis ticks, and tooltips via Node execution."""
    node_script = """
    const fs = require('fs');
    const code = fs.readFileSync('src/context_monitor/dashboard/static/script.js', 'utf8');

    let capturedConfig = null;
    let chartUpdated = false;
    let updateMode = null;
    const mockCanvas = { getContext: () => ({}) };
    const mockDocument = {
      getElementById: (id) => {
        if (id === 'timelineChart') return mockCanvas;
        return { textContent: '', className: '', style: {}, addEventListener: () => {} };
      },
      querySelectorAll: () => [],
      addEventListener: () => {}
    };

    const mockWindow = {
      location: { search: '' },
      addEventListener: () => {},
      history: { pushState: () => {} }
    };

    const mockChart = {
      defaults: { font: {}, elements: {}, plugins: {} },
      register: () => {}
    };

    const fn = new Function('window', 'document', 'Chart', 'lucide', `
      let capturedConfig = null;
      let chartUpdated = false;
      let updateMode = null;
      ${code.replace(
        'function upsertChart(existingChart, canvas, config) {',
        'function upsertChart(existingChart, canvas, config) { capturedConfig = config; return { update: (m) => { chartUpdated = true; updateMode = m; } };'
      )}
      return {
        updateWeeklyQuotaCapacity,
        renderTimelineChart,
        getWeeklyCapacity: () => currentWeeklyQuotaCapacity,
        getConfig: () => capturedConfig,
        isChartUpdated: () => chartUpdated,
        setStacked: () => { currentTimelineViewMode = 'stacked'; currentProject = 'all'; }
      };
    `);

    const api = fn(mockWindow, mockDocument, mockChart, { createIcons: () => {} });

    // Initial capacity default check
    const defaultCap = api.getWeeklyCapacity();

    // Render unstacked chart
    api.renderTimelineChart([
      { day: '2026-10-14', tokens: 100000, cost: 43.8, sessions: 5 }
    ]);
    const cfg = api.getConfig();
    const tickFn = cfg.options.scales.yCost.ticks.callback;
    const labelFn = cfg.options.plugins.tooltip.callbacks.label;

    const ticks = {
      zero: tickFn(0),
      thirty: tickFn(30),
      sixty: tickFn(60),
      ninety: tickFn(90),
      fractionalSmall: tickFn(2.5),
      fractionalMed: tickFn(12.5),
      nearInt: tickFn(29.999999999999996),
      kilo: tickFn(1500)
    };

    const costHover = labelFn({ dataset: { label: 'Est. API Value ($)' }, raw: 43.8, dataIndex: 0 });
    const unstackedBarHover = labelFn({ dataset: { label: 'API Tokens Consumed' }, raw: 100000, dataIndex: 0 });

    // Dynamic quota update triggers timelineChart update
    api.updateWeeklyQuotaCapacity({ buckets: { 'gemini-weekly': { calibrated_capacity: 500.0 } } });
    const updatedCap = api.getWeeklyCapacity();
    const tickThirtyAfterCapUpdate = tickFn(30);
    const wasUpdated = api.isChartUpdated();

    // Render stacked chart
    api.setStacked();
    api.renderTimelineChart([
      { day: '2026-10-14', tokens: 100000, cost: 40.0, projects: { 'projA': 50000, 'projB': 50000 } }
    ]);
    const stackedCfg = api.getConfig();
    const stackedLabelFn = stackedCfg.options.plugins.tooltip.callbacks.label;
    const stackedFooterFn = stackedCfg.options.plugins.tooltip.callbacks.footer;

    const stackedBarItemHover = stackedLabelFn({
      dataset: { label: 'projA', stack: 'tokens_stack' },
      raw: 50000,
      dataIndex: 0
    });
    const stackedFooter = stackedFooterFn([{ dataIndex: 0 }]);

    console.log(JSON.stringify({
      defaultCap,
      updatedCap,
      wasUpdated,
      axisTitle: cfg.options.scales.yCost.title.text,
      ticks,
      tickThirtyAfterCapUpdate,
      costHover,
      unstackedBarHover,
      stackedBarItemHover,
      stackedFooter
    }));
    """

    res = subprocess.run(
        ["node", "-e", node_script], capture_output=True, text=True, cwd=Path.cwd()
    )
    assert res.returncode == 0, f"Node script failed: {res.stderr}"
    data = json.loads(res.stdout)

    assert data["defaultCap"] == 672.0
    assert data["updatedCap"] == 500.0
    assert data["wasUpdated"] is True
    assert data["axisTitle"] == "Est. API Value ($ / % wk)"

    # Ticks formatting checks
    assert data["ticks"]["zero"] == "$0 (0.0%)"
    assert data["ticks"]["thirty"] == "$30 (4.5%)"
    assert data["ticks"]["sixty"] == "$60 (8.9%)"
    assert data["ticks"]["ninety"] == "$90 (13.4%)"
    assert data["ticks"]["fractionalSmall"] == "$2.50 (0.4%)"
    assert data["ticks"]["fractionalMed"] == "$12.50 (1.9%)"
    assert data["ticks"]["nearInt"] == "$30 (4.5%)"
    assert data["ticks"]["kilo"] == "$1.5k (223.2%)"
    assert data["tickThirtyAfterCapUpdate"] == "$30 (6.0%)"

    # Tooltips checks
    assert data["costHover"] == "Est. API Value: $43.80 (6.52% of weekly quota)"
    assert "of weekly quota" in data["unstackedBarHover"]
    assert "50.0% · 4.00% wk quota" in data["stackedBarItemHover"]
    assert "Total API Tokens: 100.0k (8.00% of weekly quota)" in data["stackedFooter"]


def test_dashboard_velocity_chart_cycle_mode_execution():
    """Verifies #btnCycle toggle button in index.html, setTimelineRange('cycle') button classes,
    boundary chart labels (e.g. 'Tue 21:27'), cycle-aware tooltip callbacks, defensive inputs,
    stacked footer formatting, on-demand fetch error safety, and project change cache invalidation."""
    dashboard_dir = (
        Path(__file__).resolve().parent.parent / "src" / "context_monitor" / "dashboard"
    )
    html_file = dashboard_dir / "templates" / "index.html"
    html_content = html_file.read_text(encoding="utf-8")

    # Invariant: #btnCycle exists in index.html with correct attributes and position
    assert 'id="btnCycle"' in html_content, "#btnCycle missing in index.html"
    assert "setTimelineRange('cycle')" in html_content, (
        "setTimelineRange('cycle') onclick missing in index.html"
    )
    cycle_idx = html_content.find('id="btnCycle"')
    btn7d_idx = html_content.find('id="btn7d"')
    assert cycle_idx != -1 and btn7d_idx != -1 and cycle_idx < btn7d_idx, (
        "#btnCycle must appear immediately before #btn7d in index.html"
    )

    node_script = """
    const fs = require('fs');
    const code = fs.readFileSync('src/context_monitor/dashboard/static/script.js', 'utf8');

    let capturedConfig = null;
    const mockCanvas = { getContext: () => ({}) };
    const elements = {};
    const getEl = (id) => {
      if (id === 'timelineChart') return mockCanvas;
      if (!elements[id]) {
        elements[id] = { textContent: '', className: '', style: {}, options: [], classList: { remove: () => {}, add: () => {} }, appendChild: () => {}, addEventListener: () => {} };
      }
      return elements[id];
    };
    const mockDocument = {
      getElementById: getEl,
      querySelectorAll: () => [],
      createElement: () => ({ value: '', textContent: '' }),
      addEventListener: () => {}
    };

    const mockWindow = {
      location: { search: '' },
      addEventListener: () => {},
      history: { pushState: () => {} }
    };

    const mockChart = {
      defaults: { font: {}, elements: {}, plugins: {} },
      register: () => {}
    };

    let fetchCount = 0;
    let shouldRejectFetch = false;
    const mockFetch = (url) => {
      fetchCount++;
      if (shouldRejectFetch) {
        return Promise.reject(new Error('Network error'));
      }
      return Promise.resolve({
        json: () => Promise.resolve([
          { day: '2026-10-13', label: 'Tue 21:27', is_start: true, is_reset: false, is_future: false, tokens: 50000, cost: 20.0, sessions: 2 },
          { day: '2026-10-20', label: 'Tue 21:27', is_start: false, is_reset: true, is_future: true, tokens: 0, cost: 0.0, sessions: 0 }
        ])
      });
    };

    const fn = new Function('window', 'document', 'Chart', 'lucide', 'fetch', `
      let capturedConfig = null;
      ${code.replace(
        'function upsertChart(existingChart, canvas, config) {',
        'function upsertChart(existingChart, canvas, config) { capturedConfig = config; return { update: () => {} };'
      )}
      return {
        setTimelineRange,
        renderTimelineChart,
        handleProjectChange: window.handleProjectChange,
        setTimelineViewMode: window.setTimelineViewMode,
        getConfig: () => capturedConfig,
        setCycleTimelineData: (d) => { cycleTimelineData = d; },
        getCycleTimelineData: () => cycleTimelineData,
        getCurrentTimelineDays: () => currentTimelineDays
      };
    `);

    async function runTests() {
      const api = fn(mockWindow, mockDocument, mockChart, { createIcons: () => {} }, mockFetch);

      // Defensive checks: renderTimelineChart with null or undefined does not throw
      api.renderTimelineChart(null);
      api.renderTimelineChart(undefined);
      api.renderTimelineChart([]);

      // Test 1: Button classes when toggling between cycle and 7d, and case-insensitivity
      api.setTimelineRange('cycle');
      const btnCycleClassAfterCycle = getEl('btnCycle').className;
      const btn7dClassAfterCycle = getEl('btn7d').className;
      const btn30dClassAfterCycle = getEl('btn30d').className;

      api.setTimelineRange(7);
      const btnCycleClassAfter7d = getEl('btnCycle').className;
      const btn7dClassAfter7d = getEl('btn7d').className;

      // Case-insensitivity: 'Cycle' activates button and mode
      api.setTimelineRange('Cycle');
      const btnCycleClassReactivated = getEl('btnCycle').className;

      // Test 2: Chart rendering with cycle boundary labels and tooltips
      const mockCycleData = [
        { day: '2026-10-13', label: 'Tue 21:27', is_start: true, is_reset: false, is_future: false, tokens: 120000, cost: 52.4, sessions: 6, projects: { 'proj1': 120000 } },
        { day: '2026-10-14', label: '2026-10-14', is_start: false, is_reset: false, is_future: false, tokens: 80000, cost: 35.0, sessions: 4, projects: { 'proj1': 80000 } },
        { day: '2026-10-15', label: '2026-10-15', is_start: false, is_reset: false, is_future: true, tokens: 0, cost: 0.0, sessions: 0, projects: {} },
        { day: '2026-10-20', label: 'Tue 21:27', is_start: false, is_reset: true, is_future: true, tokens: 0, cost: 0.0, sessions: 0, projects: {} }
      ];

      api.setCycleTimelineData(mockCycleData);
      api.setTimelineRange('cycle');

      const cfg = api.getConfig();
      const labels = cfg.data.labels;
      const labelFn = cfg.options.plugins.tooltip.callbacks.label;
      const titleFn = cfg.options.plugins.tooltip.callbacks.title;

      // Tooltip evaluations
      const startBarHover = labelFn({ dataset: { label: 'API Tokens Consumed' }, raw: 120000, dataIndex: 0 });
      const startCostHover = labelFn({ dataset: { label: 'Est. API Value ($)' }, raw: 52.4, dataIndex: 0 });
      const startTitle = titleFn ? titleFn([{ dataIndex: 0 }]) : null;

      const midBarHover = labelFn({ dataset: { label: 'API Tokens Consumed' }, raw: 80000, dataIndex: 1 });
      const midTitle = titleFn ? titleFn([{ dataIndex: 1 }]) : null;

      const futureBarHover = labelFn({ dataset: { label: 'API Tokens Consumed' }, raw: 0, dataIndex: 2 });
      const futureCostHover = labelFn({ dataset: { label: 'Est. API Value ($)' }, raw: 0, dataIndex: 2 });
      const futureTitle = titleFn ? titleFn([{ dataIndex: 2 }]) : null;

      const resetBarHover = labelFn({ dataset: { label: 'API Tokens Consumed' }, raw: 0, dataIndex: 3 });
      const resetCostHover = labelFn({ dataset: { label: 'Est. API Value ($)' }, raw: 0, dataIndex: 3 });
      const resetTitle = titleFn ? titleFn([{ dataIndex: 3 }]) : null;

      // Test 3: Stacked view mode with cycle data
      api.setTimelineViewMode('stacked');
      const stackedCfg = api.getConfig();
      const stackedFooterFn = stackedCfg.options.plugins.tooltip.callbacks.footer;
      const stackedFutureFooter = stackedFooterFn([{ dataIndex: 2 }]);
      const stackedResetFooter = stackedFooterFn([{ dataIndex: 3 }]);

      // Test 4: On-demand fetch when cycleTimelineData is null & catch-block safety
      api.setCycleTimelineData(null);
      shouldRejectFetch = true;
      api.setTimelineRange('cycle');
      // User quickly switches to 7d before rejection completes
      api.setTimelineRange(7);
      await new Promise(r => setTimeout(r, 20));
      const rangeAfterReject = api.getCurrentTimelineDays();

      // Test 5: Invalidate cycle data on project change
      api.setCycleTimelineData(mockCycleData);
      api.handleProjectChange('projX', false);
      const cycleDataAfterProjChange = api.getCycleTimelineData();

      console.log(JSON.stringify({
        btnCycleClassAfterCycle,
        btn7dClassAfterCycle,
        btn30dClassAfterCycle,
        btnCycleClassAfter7d,
        btn7dClassAfter7d,
        btnCycleClassReactivated,
        labels,
        startBarHover,
        startCostHover,
        startTitle,
        midBarHover,
        midTitle,
        futureBarHover,
        futureCostHover,
        futureTitle,
        resetBarHover,
        resetCostHover,
        resetTitle,
        stackedFutureFooter,
        stackedResetFooter,
        rangeAfterReject,
        cycleDataAfterProjChange
      }));
    }

    runTests();
    """

    res = subprocess.run(
        ["node", "-e", node_script], capture_output=True, text=True, cwd=Path.cwd()
    )
    assert res.returncode == 0, f"Node script failed: {res.stderr}"
    data = json.loads(res.stdout)

    # Button classes
    assert "bg-brand-600" in data["btnCycleClassAfterCycle"]
    assert "text-white" in data["btnCycleClassAfterCycle"]
    assert "text-gray-400" in data["btn7dClassAfterCycle"]
    assert "text-gray-400" in data["btn30dClassAfterCycle"]

    assert "text-gray-400" in data["btnCycleClassAfter7d"]
    assert "bg-brand-600" in data["btn7dClassAfter7d"]

    assert "bg-brand-600" in data["btnCycleClassReactivated"]

    # Chart Labels
    assert data["labels"] == ["Tue 21:27", "2026-10-14", "2026-10-15", "Tue 21:27"]

    # Tooltips: Week Start
    assert "Week Start (Tue 21:27)" in data["startBarHover"]
    assert "Week Start (Tue 21:27)" in data["startCostHover"]
    if data["startTitle"]:
        assert "Week Start (Tue 21:27)" in data["startTitle"]

    # Tooltips: Intermediate day
    assert "Week Start" not in data["midBarHover"]
    assert "Reset" not in data["midBarHover"]
    assert "Upcoming" not in data["midBarHover"]

    # Tooltips: Future day
    assert "Upcoming in cycle" in data["futureBarHover"]
    assert "0 tokens" in data["futureBarHover"]
    assert "Upcoming" in data["futureCostHover"]

    # Tooltips: Reset day
    assert "Reset (Tue 21:27)" in data["resetBarHover"]
    assert "Reset (Tue 21:27)" in data["resetCostHover"]
    if data["resetTitle"]:
        assert "Reset (Tue 21:27)" in data["resetTitle"]

    # Stacked footers
    assert "Upcoming in cycle" in data["stackedFutureFooter"]
    assert "0 tokens" in data["stackedFutureFooter"]
    assert "Reset (Tue 21:27)" in data["stackedResetFooter"]

    # On-demand fetch catch safety: active range preserved
    assert data["rangeAfterReject"] == 7

    # Project change invalidation
    assert data["cycleDataAfterProjChange"] is None


def test_model_badge_formatting():
    """Verifies formatModelBadgeHtml shortens model names, assigns tier colors, and wraps transitions."""
    node_script = """
    const fs = require('fs');
    const code = fs.readFileSync('src/context_monitor/dashboard/static/script.js', 'utf8');

    const fn = new Function('window', 'document', 'Chart', 'lucide', `
      ${code}
      return {
        formatModelBadgeHtml,
        shortenModelName,
        getModelTierClass
      };
    `);

    const mockWindow = {
      location: { search: '' },
      addEventListener: () => {},
      history: { pushState: () => {} }
    };
    const mockDocument = {
      getElementById: () => null,
      querySelectorAll: () => [],
      addEventListener: () => {}
    };

    const api = fn(mockWindow, mockDocument, { defaults: { font: {}, elements: {}, plugins: {} }, register: () => {} }, { createIcons: () => {} });

    const singleFlash = api.formatModelBadgeHtml('Gemini 3.8 Flash (High)');
    const singleArgon = api.formatModelBadgeHtml('Gemini 4 Argon (Medium)');
    const singleCarbon = api.formatModelBadgeHtml('Gemini 4 Carbon (Medium)');
    const singleHydrogen = api.formatModelBadgeHtml('Gemini 4 Hydrogen (High)');
    const singleNeon = api.formatModelBadgeHtml('Gemini 4 Neon (High)');
    const singleOrchestrator = api.formatModelBadgeHtml('Orchestrator (Carbon)');
    const singlePro = api.formatModelBadgeHtml('Gemini 3.8 Pro (High)');
    const singleClaude = api.formatModelBadgeHtml('Claude 3.7 Sonnet');
    const singleInherit = api.formatModelBadgeHtml('inherit');
    const transitionMulti = api.formatModelBadgeHtml('Gemini 3.8 Flash (High) → Gemini 4 Argon (Medium) → Gemini 3.8 Flash (High)');
    const nullModel = api.formatModelBadgeHtml(null);

    console.log(JSON.stringify({
      singleFlash,
      singleArgon,
      singleCarbon,
      singleHydrogen,
      singleNeon,
      singleOrchestrator,
      singlePro,
      singleClaude,
      singleInherit,
      transitionMulti,
      nullModel
    }));
    """

    res = subprocess.run(
        ["node", "-e", node_script], capture_output=True, text=True, cwd=Path.cwd()
    )
    assert res.returncode == 0, f"Node script failed: {res.stderr}"
    data = json.loads(res.stdout)

    # 1. Single model shortening and color checks
    assert ">3.8 Flash (High)<" in data["singleFlash"]
    assert 'title="Gemini 3.8 Flash (High)"' in data["singleFlash"]
    assert "purple" in data["singleFlash"]

    assert ">4 Argon (Med)<" in data["singleArgon"]
    assert 'title="Gemini 4 Argon (Medium)"' in data["singleArgon"]
    assert "cyan" in data["singleArgon"]

    assert ">4 Carbon (Med)<" in data["singleCarbon"]
    assert "emerald" in data["singleCarbon"]

    assert ">4 Hydrogen (High)<" in data["singleHydrogen"]
    assert "sky" in data["singleHydrogen"]

    assert ">4 Neon (High)<" in data["singleNeon"]
    assert "fuchsia" in data["singleNeon"]

    assert ">Orchestrator (Carbon)<" in data["singleOrchestrator"]
    assert "emerald" in data["singleOrchestrator"]

    assert "3.8 Pro (High)" in data["singlePro"]
    assert "indigo" in data["singlePro"]

    assert "Claude 3.7 Sonnet" in data["singleClaude"]
    assert "amber" in data["singleClaude"]

    assert "inherit" in data["singleInherit"]
    assert "zinc" in data["singleInherit"] or "gray" in data["singleInherit"]

    # 2. Multi-model transitions
    assert "flex flex-wrap items-center gap-1 max-w-[220px]" in data["transitionMulti"]
    assert "→" in data["transitionMulti"]
    assert "3.8 Flash (High)" in data["transitionMulti"]
    assert "4 Argon (Med)" in data["transitionMulti"]

    # 3. Null / empty handling
    assert data["nullModel"] != ""
    assert "Gemini" in data["nullModel"] or "Unknown" in data["nullModel"]


def test_dashboard_render_quota_section_pacing_execution():
    """Deeply verifies renderQuotaSection pacing rendering, status badges, 5h pace, and tooltips via Node execution."""
    node_script = """
    const fs = require('fs');
    const code = fs.readFileSync('src/context_monitor/dashboard/static/script.js', 'utf8');

    const elements = {};
    function getOrCreate(id) {
      if (!elements[id]) {
        elements[id] = { textContent: '', className: '', style: {}, title: '' };
      }
      return elements[id];
    }

    const mockDocument = {
      getElementById: (id) => getOrCreate(id),
      querySelectorAll: () => [],
      addEventListener: () => {}
    };

    const mockWindow = {
      location: { search: '' },
      addEventListener: () => {},
      history: { pushState: () => {} }
    };

    const mockChart = {
      defaults: { font: {}, elements: {}, plugins: {} },
      register: () => {}
    };

    const fn = new Function('window', 'document', 'Chart', 'lucide', `
      ${code}
      return {
        renderQuotaSection,
        getElements: () => elements
      };
    `);

    const api = fn(mockWindow, mockDocument, mockChart, { createIcons: () => {} });

    // 1. Nominal pacing: 96.6% projected ($478), moderate status, 30.2% 5h pace
    api.renderQuotaSection({
      weekly_pacing: {
        used_pct: 11.5,
        projected_pct: 96.6,
        projected_cost: 478.05,
        burn_rate_pct_per_hour: 0.575,
        elapsed_hours: 20.0,
        remaining_hours: 148.0,
        status: 'moderate',
        hours_until_exhaustion: null,
        is_calibrating: false
      },
      five_hour_pacing: {
        projected_pct: 30.2,
        is_calibrating: false
      },
      projected_weekly_pct: 96.6,
      projected_weekly_cost: 478.05,
      pacing_status: 'moderate',
      projected_5h_pct: 30.2
    });
    const nominal = {
      wk: elements['sessionQuotaImpactWk']?.textContent,
      badgeText: elements['pacingBadge']?.textContent,
      badgeClass: elements['pacingBadge']?.className,
      fiveH: elements['sessionQuotaImpact5h']?.textContent,
      bannerTitle: elements['sessionQuotaImpactBanner']?.title
    };

    // 2. On Track pacing
    api.renderQuotaSection({
      weekly_pacing: {
        used_pct: 5.0,
        projected_pct: 45.0,
        projected_cost: 220.0,
        burn_rate_pct_per_hour: 0.25,
        elapsed_hours: 20.0,
        remaining_hours: 148.0,
        status: 'on_track',
        is_calibrating: false
      },
      projected_weekly_pct: 45.0,
      projected_weekly_cost: 220.0,
      pacing_status: 'on_track',
      projected_5h_pct: 15.0
    });
    const onTrack = {
      wk: elements['sessionQuotaImpactWk']?.textContent,
      badgeText: elements['pacingBadge']?.textContent,
      badgeClass: elements['pacingBadge']?.className
    };

    // 3. Exceeding / Pacing Alert with exhaustion risk
    api.renderQuotaSection({
      weekly_pacing: {
        used_pct: 60.0,
        projected_pct: 140.0,
        projected_cost: 700.0,
        burn_rate_pct_per_hour: 2.5,
        elapsed_hours: 24.0,
        remaining_hours: 144.0,
        status: 'exceeding',
        hours_until_exhaustion: 16.0,
        is_calibrating: false
      },
      projected_weekly_pct: 140.0,
      projected_weekly_cost: 700.0,
      pacing_status: 'exceeding'
    });
    const alert = {
      wk: elements['sessionQuotaImpactWk']?.textContent,
      badgeText: elements['pacingBadge']?.textContent,
      badgeClass: elements['pacingBadge']?.className,
      bannerTitle: elements['sessionQuotaImpactBanner']?.title
    };

    // 4. Calibrating guard active
    api.renderQuotaSection({
      weekly_pacing: {
        used_pct: 1.0,
        projected_pct: 80.0,
        projected_cost: 400.0,
        burn_rate_pct_per_hour: 1.0,
        elapsed_hours: 1.0,
        remaining_hours: 167.0,
        status: 'calibrating',
        is_calibrating: true
      },
      pacing_status: 'calibrating'
    });
    const calibrating = {
      wk: elements['sessionQuotaImpactWk']?.textContent,
      badgeText: elements['pacingBadge']?.textContent,
      badgeClass: elements['pacingBadge']?.className,
      bannerTitle: elements['sessionQuotaImpactBanner']?.title
    };

    // 5. Fallback safely when pacing data absent
    api.renderQuotaSection({});
    const fallback = {
      wk: elements['sessionQuotaImpactWk']?.textContent,
      badgeText: elements['pacingBadge']?.textContent,
      fiveH: elements['sessionQuotaImpact5h']?.textContent
    };

    // 6. Claude / 3P pacing buckets
    api.renderQuotaSection({
      '3p-weekly': {
        pacing: {
          used_pct: 15.0,
          projected_pct: 75.0,
          projected_cost: 150.0,
          burn_rate_pct_per_hour: 0.5,
          elapsed_hours: 30.0,
          remaining_hours: 138.0,
          status: 'on_track',
          is_calibrating: false
        }
      },
      '3p-5h': {
        pacing: {
          projected_pct: 20.0,
          is_calibrating: false
        }
      }
    });
    const claude3p = {
      wk: elements['sessionQuotaImpactWk']?.textContent,
      badgeText: elements['pacingBadge']?.textContent,
      badgeClass: elements['pacingBadge']?.className,
      fiveH: elements['sessionQuotaImpact5h']?.textContent
    };

    // 7. Top-level projected pct without explicit pacing_status (inferred status)
    api.renderQuotaSection({
      projected_weekly_pct: 65.0,
      projected_weekly_cost: 320.0,
      projected_5h_pct: 18.0
    });
    const inferred = {
      wk: elements['sessionQuotaImpactWk']?.textContent,
      badgeText: elements['pacingBadge']?.textContent,
      badgeClass: elements['pacingBadge']?.className,
      fiveH: elements['sessionQuotaImpact5h']?.textContent
    };

    // 8. Large cost formatting with commas and status alias
    api.renderQuotaSection({
      projected_weekly_pct: 125.0,
      projected_weekly_cost: 12500.0,
      pacing_status: 'pacing_alert'
    });
    const largeCost = {
      wk: elements['sessionQuotaImpactWk']?.textContent,
      badgeText: elements['pacingBadge']?.textContent,
      badgeClass: elements['pacingBadge']?.className
    };

    // 9. Activity-weighted pacing
    api.renderQuotaSection({
      weekly_pacing: {
        used_pct: 10.0,
        projected_pct: 88.0,
        projected_cost: 440.0,
        burn_rate_pct_per_hour: 0.5,
        elapsed_hours: 20.0,
        remaining_hours: 148.0,
        status: 'moderate',
        hours_until_exhaustion: null,
        is_calibrating: false,
        weighting_mode: 'activity_weighted',
        elapsed_activity_pct: 18.5,
        linear_projected_pct: 320.0
      },
      projected_weekly_pct: 88.0,
      projected_weekly_cost: 440.0,
      pacing_status: 'moderate'
    });
    const activityWeighted = {
      wk: elements['sessionQuotaImpactWk']?.textContent,
      badgeText: elements['pacingBadge']?.textContent,
      badgeClass: elements['pacingBadge']?.className,
      bannerTitle: elements['sessionQuotaImpactBanner']?.title,
      wkTitle: elements['sessionQuotaImpactWk']?.title
    };

    // 10. Activity-weighted pacing without linear_projected_pct
    api.renderQuotaSection({
      weekly_pacing: {
        used_pct: 8.0,
        projected_pct: 72.0,
        projected_cost: 360.0,
        burn_rate_pct_per_hour: 0.4,
        elapsed_hours: 15.0,
        remaining_hours: 153.0,
        status: 'on_track',
        hours_until_exhaustion: null,
        is_calibrating: false,
        weighting_mode: 'activity_weighted',
        elapsed_activity_pct: 12.3,
        linear_projected_pct: null
      },
      projected_weekly_pct: 72.0,
      projected_weekly_cost: 360.0,
      pacing_status: 'on_track'
    });
    const activityWeightedNoLinear = {
      bannerTitle: elements['sessionQuotaImpactBanner']?.title,
      wkTitle: elements['sessionQuotaImpactWk']?.title
    };

    // 11. Standalone elSessWk without sessionQuotaImpactBanner
    delete elements['sessionQuotaImpactBanner'];
    api.renderQuotaSection({
      weekly_pacing: {
        used_pct: 15.0,
        projected_pct: 95.0,
        projected_cost: 450.0,
        burn_rate_pct_per_hour: 0.6,
        elapsed_hours: 25.0,
        remaining_hours: 143.0,
        status: 'moderate',
        hours_until_exhaustion: null,
        is_calibrating: false,
        weighting_mode: 'activity_weighted',
        elapsed_activity_pct: 22.0,
        linear_projected_pct: 180.0
      }
    });
    const standaloneWk = {
      wkTitle: elements['sessionQuotaImpactWk']?.title
    };

    console.log(JSON.stringify({ nominal, onTrack, alert, calibrating, fallback, claude3p, inferred, largeCost, activityWeighted, activityWeightedNoLinear, standaloneWk }));
    """

    res = subprocess.run(
        ["node", "-e", node_script], capture_output=True, text=True, cwd=Path.cwd()
    )
    assert res.returncode == 0, f"Node script failed: {res.stderr}"
    data = json.loads(res.stdout)

    # 1. Nominal check
    assert data["nominal"]["wk"] == "~96.6% projected (~$478)"
    assert data["nominal"]["badgeText"] == "Near Limit"
    assert "amber" in data["nominal"]["badgeClass"]
    assert data["nominal"]["fiveH"] == "~30.2% projected"
    assert "Weekly Pacing Calculation:" in data["nominal"]["bannerTitle"]
    assert "Burn Rate" in data["nominal"]["bannerTitle"]
    assert "• Pacing Model: Linear Wall-Clock" in data["nominal"]["bannerTitle"]

    # 2. On Track check
    assert data["onTrack"]["wk"] == "~45.0% projected (~$220)"
    assert data["onTrack"]["badgeText"] == "On Track"
    assert "emerald" in data["onTrack"]["badgeClass"]

    # 3. Alert check
    assert data["alert"]["wk"] == "~140.0% projected (~$700)"
    assert data["alert"]["badgeText"] == "Pacing Alert"
    assert "rose" in data["alert"]["badgeClass"]
    assert (
        "Exhaustion Risk: 100% quota reached in ~16.0h" in data["alert"]["bannerTitle"]
    )

    # 4. Calibrating check
    assert data["calibrating"]["wk"] == "Calibrating..."
    assert data["calibrating"]["badgeText"] == "Calibrating"
    assert "cyan" in data["calibrating"]["badgeClass"]
    assert "Early-Cycle Guard" in data["calibrating"]["bannerTitle"]

    # 5. Fallback check
    assert data["fallback"]["wk"] == "Calibrating..."
    assert data["fallback"]["badgeText"] == "Calibrating"
    assert data["fallback"]["fiveH"] == "--% projected"

    # 6. Claude / 3P check
    assert data["claude3p"]["wk"] == "~75.0% projected (~$150)"
    assert data["claude3p"]["badgeText"] == "On Track"
    assert "emerald" in data["claude3p"]["badgeClass"]
    assert data["claude3p"]["fiveH"] == "~20.0% projected"

    # 7. Inferred status check
    assert data["inferred"]["wk"] == "~65.0% projected (~$320)"
    assert data["inferred"]["badgeText"] == "On Track"
    assert "emerald" in data["inferred"]["badgeClass"]
    assert data["inferred"]["fiveH"] == "~18.0% projected"

    # 8. Large cost formatting check
    assert data["largeCost"]["wk"] == "~125.0% projected (~$12,500)"
    assert data["largeCost"]["badgeText"] == "Pacing Alert"
    assert "rose" in data["largeCost"]["badgeClass"]

    # 9. Activity-weighted check
    assert "24x7 Activity Matrix" in data["activityWeighted"]["bannerTitle"]
    assert "18.5% of weekly activity" in data["activityWeighted"]["bannerTitle"]
    assert "320.0% unweighted linear" in data["activityWeighted"]["bannerTitle"]
    assert (
        data["activityWeighted"]["bannerTitle"] == data["activityWeighted"]["wkTitle"]
    )

    # 10. Activity-weighted without linear projection check
    assert "24x7 Activity Matrix" in data["activityWeightedNoLinear"]["bannerTitle"]
    assert "12.3% of weekly activity" in data["activityWeightedNoLinear"]["bannerTitle"]
    assert "unweighted linear" not in data["activityWeightedNoLinear"]["bannerTitle"]
    assert (
        data["activityWeightedNoLinear"]["bannerTitle"]
        == data["activityWeightedNoLinear"]["wkTitle"]
    )

    # 11. Standalone elSessWk without banner
    assert "24x7 Activity Matrix" in data["standaloneWk"]["wkTitle"]
    assert "22.0% of weekly activity" in data["standaloneWk"]["wkTitle"]


def test_query_quota_data_uses_activity_profile_when_steps_exist(tmp_path: Path):
    db_file = tmp_path / "test_dash_profile.db"
    init_db(db_file)
    conn = get_db_connection(db_file)
    conn.execute(
        "INSERT INTO conversations (id, title, model_name) VALUES ('c1', 'T1', 'Gemini 3.8 Flash')"
    )
    for i in range(80):
        conn.execute(
            "INSERT INTO steps (conversation_id, step_index, created_at, step_type, billed_cost) VALUES ('c1', ?, '2026-10-14T14:00:00Z', 'USER_MESSAGE', 0.5)",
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

    q_data = api_routes.query_quota_data(conn)
    assert q_data["weekly_pacing"]["weighting_mode"] == "activity_weighted"
    assert "elapsed_activity_pct" in q_data["weekly_pacing"]
    assert "linear_projected_pct" in q_data["weekly_pacing"]

    # Verify query_summary_data delivers activity-weighted quota in quota & quota_summary
    s_data = api_routes.query_summary_data(conn)
    assert s_data["quota"]["weekly_pacing"]["weighting_mode"] == "activity_weighted"
    assert "elapsed_activity_pct" in s_data["quota"]["weekly_pacing"]
    assert (
        s_data["quota_summary"]["weekly_pacing"]["weighting_mode"]
        == "activity_weighted"
    )

    # Verify query_session_details delivers activity-weighted quota
    sess_detail = api_routes.query_session_details(conn, "c1")
    assert (
        sess_detail["quota"]["weekly_pacing"]["weighting_mode"] == "activity_weighted"
    )
    assert "elapsed_activity_pct" in sess_detail["quota"]["weekly_pacing"]
    conn.close()

    # Verify graceful linear fallback when conn is None or has 0 steps (< MIN_PROFILE_STEPS)
    q_none = api_routes.query_quota_data(None)
    assert q_none["weekly_pacing"]["weighting_mode"] == "linear"

    db_empty = tmp_path / "test_dash_empty.db"
    init_db(db_empty)
    conn_empty = get_db_connection(db_empty)
    q_empty = api_routes.query_quota_data(conn_empty)
    assert q_empty["weekly_pacing"]["weighting_mode"] == "linear"
    conn_empty.close()

    # Verify HTTP endpoints (/api/quota, /api/summary, and SSE /api/events)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("", 0))
        port = s.getsockname()[1]

    with (
        patch(
            "context_monitor.dashboard.server.get_db_connection",
            lambda *args, **kwargs: get_db_connection(db_file),
        ),
        patch(
            "context_monitor.quota.discover_language_server_credentials",
            return_value=(None, None),
        ),
    ):
        httpd = server.ThreadingHTTPServer(
            ("127.0.0.1", port), server.DashboardHTTPHandler
        )
        server_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        server_thread.start()
        base_url = f"http://127.0.0.1:{port}"

        try:
            # 1. /api/quota
            req = urllib.request.Request(f"{base_url}/api/quota")
            with urllib.request.urlopen(req, timeout=5) as resp:
                assert resp.status == 200
                quota_resp = json.loads(resp.read().decode("utf-8"))
                assert (
                    quota_resp["weekly_pacing"]["weighting_mode"] == "activity_weighted"
                )
                assert "elapsed_activity_pct" in quota_resp["weekly_pacing"]
                assert "linear_projected_pct" in quota_resp["weekly_pacing"]

            # 2. /api/summary
            req = urllib.request.Request(f"{base_url}/api/summary")
            with urllib.request.urlopen(req, timeout=5) as resp:
                assert resp.status == 200
                summary_resp = json.loads(resp.read().decode("utf-8"))
                assert (
                    summary_resp["quota"]["weekly_pacing"]["weighting_mode"]
                    == "activity_weighted"
                )
                assert "elapsed_activity_pct" in summary_resp["quota"]["weekly_pacing"]
                assert "linear_projected_pct" in summary_resp["quota"]["weekly_pacing"]

            # 3. SSE /api/events
            req = urllib.request.Request(f"{base_url}/api/events")
            with urllib.request.urlopen(req, timeout=5) as resp:
                assert resp.status == 200
                l1 = resp.readline().decode("utf-8")
                l2 = resp.readline().decode("utf-8")
                assert "event: connected" in l1
                event_data = json.loads(l2.replace("data: ", "").strip())
                assert "quota" in event_data
                assert (
                    event_data["quota"]["weekly_pacing"]["weighting_mode"]
                    == "activity_weighted"
                )
                assert "elapsed_activity_pct" in event_data["quota"]["weekly_pacing"]
                assert "linear_projected_pct" in event_data["quota"]["weekly_pacing"]
        finally:
            httpd.shutdown()
            server_thread.join(timeout=2)


def test_conversations_list_and_session_details_quota_parity(tmp_path: Path):
    """Verifies that conversation list and session detail quota percent values accurately

    match (billed_cost / calibrated_capacity) * 100.0 for Gemini and 3P models.
    """
    db_file = tmp_path / "test_parity.db"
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

        # 1. Seed Gemini conversation & subagent
        conn.execute(
            """
            INSERT INTO conversations (
                id, title, project, model_name, created_at, updated_at,
                total_steps, total_tokens, billed_cost, billed_input_tokens, billed_output_tokens,
                parent_id, root_id, depth, subagent_role, subagent_type
            ) VALUES (
                'gemini-root', 'Gemini Coordinator', 'test-proj', 'Gemini 3.8 Flash (High)',
                '2026-10-14T10:00:00Z', '2026-10-14T10:30:00Z',
                10, 50000, 7.00, 40000, 10000,
                NULL, 'gemini-root', 0, NULL, NULL
            )
            """
        )
        conn.execute(
            """
            INSERT INTO conversations (
                id, title, project, model_name, created_at, updated_at,
                total_steps, total_tokens, billed_cost, billed_input_tokens, billed_output_tokens,
                parent_id, root_id, depth, subagent_role, subagent_type, invoking_step_index
            ) VALUES (
                'gemini-sub', 'Gemini Subagent', 'test-proj', 'Gemini 3.8 Flash (High)',
                '2026-10-14T10:05:00Z', '2026-10-14T10:25:00Z',
                5, 20000, 3.50, 15000, 5000,
                'gemini-root', 'gemini-root', 1, 'worker', 'subagent', 1
            )
            """
        )
        conn.execute(
            """
            INSERT INTO steps (
                conversation_id, step_index, created_at, source, step_type,
                category, activity, tool_or_source, est_tokens, thinking_tokens,
                phase, model_name, billed_cost, billed_input_tokens, billed_output_tokens
            ) VALUES ('gemini-root', 1, '2026-10-14T10:00:00Z', 'assistant', 'PLANNER_RESPONSE',
                      'Agent Reasoning', 'Reasoning', 'Planner', 5000, 500,
                      'execution', 'Gemini 3.8 Flash (High)', 2.00, 4000, 1000)
            """
        )

        # 2. Seed 3P (Claude) conversation & subagent
        conn.execute(
            """
            INSERT INTO conversations (
                id, title, project, model_name, created_at, updated_at,
                total_steps, total_tokens, billed_cost, billed_input_tokens, billed_output_tokens,
                parent_id, root_id, depth, subagent_role, subagent_type
            ) VALUES (
                'claude-root', 'Claude Coordinator', 'test-proj', 'Claude 3.7 Sonnet',
                '2026-10-14T11:00:00Z', '2026-10-14T11:30:00Z',
                10, 50000, 4.00, 40000, 10000,
                NULL, 'claude-root', 0, NULL, NULL
            )
            """
        )
        conn.execute(
            """
            INSERT INTO conversations (
                id, title, project, model_name, created_at, updated_at,
                total_steps, total_tokens, billed_cost, billed_input_tokens, billed_output_tokens,
                parent_id, root_id, depth, subagent_role, subagent_type, invoking_step_index
            ) VALUES (
                'claude-sub', 'Claude Subagent', 'test-proj', 'Claude 3.7 Sonnet',
                '2026-10-14T11:05:00Z', '2026-10-14T11:25:00Z',
                5, 20000, 2.00, 15000, 5000,
                'claude-root', 'claude-root', 1, 'worker', 'subagent', 1
            )
            """
        )
        conn.execute(
            """
            INSERT INTO steps (
                conversation_id, step_index, created_at, source, step_type,
                category, activity, tool_or_source, est_tokens, thinking_tokens,
                phase, model_name, billed_cost, billed_input_tokens, billed_output_tokens
            ) VALUES ('claude-root', 1, '2026-10-14T11:00:00Z', 'assistant', 'PLANNER_RESPONSE',
                      'Agent Reasoning', 'Reasoning', 'Planner', 5000, 500,
                      'execution', 'Claude 3.7 Sonnet', 1.40, 4000, 1000)
            """
        )
        conn.commit()

        with patch(
            "context_monitor.quota.discover_language_server_credentials",
            return_value=(None, None),
        ):
            # A. Test query_conversations_list
            convs = api_routes.query_conversations_list(conn, view_mode="hierarchy")
            gemini_c = next(c for c in convs if c["id"] == "gemini-root")
            claude_c = next(c for c in convs if c["id"] == "claude-root")

            # Gemini root (7.00 / 700.0 = 1.0%, 7.00 / 250.0 = 2.8%)
            assert gemini_c["weekly_quota_pct"] == 1.0
            assert gemini_c["five_hour_quota_pct"] == 2.8
            # Gemini fleet (10.50 / 700.0 = 1.5%, 10.50 / 250.0 = 4.2%)
            assert gemini_c["fleet_cost"] == 10.50
            assert gemini_c["fleet_weekly_quota_pct"] == 1.5
            assert gemini_c["fleet_5h_quota_pct"] == 4.2
            # Gemini subagent (3.50 / 700.0 = 0.5%, 3.50 / 250.0 = 1.4%)
            gemini_sub = gemini_c["subagents"][0]
            assert gemini_sub["weekly_quota_pct"] == 0.5
            assert gemini_sub["five_hour_quota_pct"] == 1.4

            # 3P root (4.00 / 200.0 = 2.0%, 4.00 / 70.0 = 5.7143%)
            assert claude_c["weekly_quota_pct"] == 2.0
            assert round(claude_c["five_hour_quota_pct"], 4) == 5.7143
            # 3P fleet (6.00 / 200.0 = 3.0%, 6.00 / 70.0 = 8.5714%)
            assert claude_c["fleet_cost"] == 6.00
            assert claude_c["fleet_weekly_quota_pct"] == 3.0
            assert round(claude_c["fleet_5h_quota_pct"], 4) == 8.5714
            # 3P subagent (2.00 / 200.0 = 1.0%, 2.00 / 70.0 = 2.8571%)
            claude_sub = claude_c["subagents"][0]
            assert claude_sub["weekly_quota_pct"] == 1.0
            assert round(claude_sub["five_hour_quota_pct"], 4) == 2.8571

            # B. Test query_session_details for Gemini
            g_details = api_routes.query_session_details(conn, "gemini-root")
            assert (
                round(g_details["steps"][0]["weekly_quota_pct"], 4) == 0.2857
            )  # 2.0 / 700
            assert (
                round(g_details["steps"][0]["five_hour_quota_pct"], 4) == 0.8
            )  # 2.0 / 250
            assert g_details["children"][0]["weekly_quota_pct"] == 0.5  # 3.5 / 700
            assert g_details["children"][0]["five_hour_quota_pct"] == 1.4  # 3.5 / 250
            # Swarm fleet tree nodes
            g_tree = g_details["fleet_tree"]
            assert g_tree["weekly_quota_pct"] == 1.0
            assert g_tree["five_hour_quota_pct"] == 2.8
            assert g_tree["children"][0]["weekly_quota_pct"] == 0.5
            assert g_tree["children"][0]["five_hour_quota_pct"] == 1.4

            # C. Test query_session_details for 3P (Claude)
            c_details = api_routes.query_session_details(conn, "claude-root")
            assert c_details["steps"][0]["weekly_quota_pct"] == 0.7  # 1.40 / 200
            assert c_details["steps"][0]["five_hour_quota_pct"] == 2.0  # 1.40 / 70
            assert c_details["children"][0]["weekly_quota_pct"] == 1.0  # 2.0 / 200
            assert (
                round(c_details["children"][0]["five_hour_quota_pct"], 4) == 2.8571
            )  # 2.0 / 70
            # Swarm fleet tree nodes
            c_tree = c_details["fleet_tree"]
            assert c_tree["weekly_quota_pct"] == 2.0
            assert round(c_tree["five_hour_quota_pct"], 4) == 5.7143
            assert c_tree["children"][0]["weekly_quota_pct"] == 1.0
            assert round(c_tree["children"][0]["five_hour_quota_pct"], 4) == 2.8571

            # D. Test query_conversations_list in flat mode
            flat_convs = api_routes.query_conversations_list(conn, view_mode="flat")
            flat_gemini = next(c for c in flat_convs if c["id"] == "gemini-root")
            flat_sub = next(c for c in flat_convs if c["id"] == "gemini-sub")
            assert flat_gemini["weekly_quota_pct"] == 1.0
            assert flat_gemini["five_hour_quota_pct"] == 2.8
            assert flat_sub["weekly_quota_pct"] == 0.5
            assert flat_sub["five_hour_quota_pct"] == 1.4


def test_compute_quota_pcts_interface_and_edge_cases():
    """Verifies that compute_quota_pcts strictly adheres to the Task 2 interface:

    Consumes: billed_cost: float, model_name: str, capacities: dict[str, float]
    Produces: weekly_quota_pct: float, five_hour_quota_pct: float
    And safely handles edge cases (NaN, Inf, negative, None, zero capacities).
    """
    caps_dict = {
        "gemini-weekly": 700.0,
        "gemini-5h": 250.0,
        "3p-weekly": 200.0,
        "3p-5h": 70.0,
    }

    # 1. Interface conformance: compute_quota_pcts(billed_cost, model_name, capacities: dict)
    res_gem = api_routes.compute_quota_pcts(
        billed_cost=7.0, model_name="Gemini 3.8 Flash", capacities=caps_dict
    )
    assert res_gem.weekly_quota_pct == 1.0
    assert res_gem.five_hour_quota_pct == 2.8
    # Unpack as 2-tuple
    w, f = res_gem
    assert w == 1.0
    assert f == 2.8

    # 2. 3P Model (Claude) interface conformance
    res_3p = api_routes.compute_quota_pcts(
        billed_cost=4.0, model_name="Claude 3.7 Sonnet", capacities=caps_dict
    )
    assert res_3p.weekly_quota_pct == 2.0
    assert round(res_3p.five_hour_quota_pct, 4) == 5.7143

    # 3. Positional float capacities calling convention: (cost, model_name, gw, g5, pw, p5)
    res_pos = api_routes.compute_quota_pcts(7.0, "Gemini", 700.0, 250.0, 200.0, 70.0)
    assert res_pos.weekly_quota_pct == 1.0
    assert res_pos.five_hour_quota_pct == 2.8

    # 4. Positional 4-tuple capacities calling convention
    res_tup = api_routes.compute_quota_pcts(7.0, "Gemini", (700.0, 250.0, 200.0, 70.0))
    assert res_tup.weekly_quota_pct == 1.0
    assert res_tup.five_hour_quota_pct == 2.8

    # 5. Edge cases: None cost, zero cost, negative cost
    res_none = api_routes.compute_quota_pcts(
        billed_cost=None, model_name="Gemini", capacities=caps_dict
    )
    assert res_none == (0.0, 0.0)

    res_zero = api_routes.compute_quota_pcts(
        billed_cost=0.0, model_name="Gemini", capacities=caps_dict
    )
    assert res_zero == (0.0, 0.0)

    res_neg = api_routes.compute_quota_pcts(
        billed_cost=-7.0, model_name="Gemini", capacities=caps_dict
    )
    assert res_neg.weekly_quota_pct == -1.0
    assert res_neg.five_hour_quota_pct == -2.8

    # 6. Edge cases: NaN, Inf
    res_nan = api_routes.compute_quota_pcts(
        billed_cost=float("nan"), model_name="Gemini", capacities=caps_dict
    )
    assert res_nan == (0.0, 0.0)

    res_inf = api_routes.compute_quota_pcts(
        billed_cost=float("inf"), model_name="Gemini", capacities=caps_dict
    )
    assert res_inf == (0.0, 0.0)

    # 7. Zero and negative capacities (must safely return 0.0 instead of ZeroDivisionError)
    zero_caps = {
        "gemini-weekly": 0.0,
        "gemini-5h": -10.0,
        "3p-weekly": 0.0,
        "3p-5h": -5.0,
    }
    # Note: fallback capacity takes over if dictionary values are <= 0, keeping it safe
    res_zero_cap = api_routes.compute_quota_pcts(
        cost=10.0, model_name="Gemini", capacities=zero_caps
    )
    assert res_zero_cap.weekly_quota_pct > 0.0  # fell back to positive default capacity


def test_extract_bucket_capacities_formats():
    """Verifies that extract_bucket_capacities and _extract_bucket_capacities accept

    various structures (dict of floats, dict of dicts, list of dicts, case variations).
    """
    # 1. Plain dict of floats
    caps1 = api_routes.extract_bucket_capacities(
        {"gemini-weekly": 750.0, "gemini-5h": 260.0, "3p-weekly": 210.0, "3p-5h": 75.0}
    )
    assert caps1["gemini-weekly"] == 750.0
    assert caps1["gemini-5h"] == 260.0
    assert caps1["3p-weekly"] == 210.0
    assert caps1["3p-5h"] == 75.0

    # 2. Case variations and aliases
    caps2 = api_routes.extract_bucket_capacities(
        {"Gemini-Weekly": 800.0, "GEMINI_5H": 280.0, "3P-Weekly": 220.0, "3p_5h": 80.0}
    )
    assert caps2["gemini-weekly"] == 800.0
    assert caps2["gemini-5h"] == 280.0
    assert caps2["3p-weekly"] == 220.0
    assert caps2["3p-5h"] == 80.0

    # 3. Nested dictionary (like query_quota_data or calculate_quota_metrics)
    caps3 = api_routes.extract_bucket_capacities(
        {
            "gemini-weekly": {"calibrated_capacity": 650.0},
            "gemini-5h": {"calibrated_capacity": 220.0},
            "3p-weekly": {"calibratedCapacity": 190.0},
            "3p-5h": {"capacity": 65.0},
        }
    )
    assert caps3["gemini-weekly"] == 650.0
    assert caps3["gemini-5h"] == 220.0
    assert caps3["3p-weekly"] == 190.0
    assert caps3["3p-5h"] == 65.0

    # 4. List of dict rows (like quota_state table rows)
    caps4 = api_routes.extract_bucket_capacities(
        [
            {"bucket_id": "gemini-weekly", "calibrated_capacity": 600.0},
            {"bucket_id": "gemini-5h", "calibrated_capacity": 200.0},
            {"bucketId": "3p-weekly", "calibratedCapacity": 180.0},
            {"bucket": "3p-5h", "capacity": 60.0},
        ]
    )
    assert caps4["gemini-weekly"] == 600.0
    assert caps4["gemini-5h"] == 200.0
    assert caps4["3p-weekly"] == 180.0
    assert caps4["3p-5h"] == 60.0

    # 5. Tuple unpacker helper
    gw, g5, pw, p5 = api_routes._extract_bucket_capacities(caps4)
    assert (gw, g5, pw, p5) == (600.0, 200.0, 180.0, 60.0)

    # 6. Fallback on None
    caps_none = api_routes.extract_bucket_capacities(None)
    assert caps_none["gemini-weekly"] > 0
    assert caps_none["gemini-5h"] > 0
    assert caps_none["3p-weekly"] > 0
    assert caps_none["3p-5h"] > 0


def test_query_summary_data_quota_deduplication(tmp_path: Path):
    """Verifies that query_summary_data calls query_quota_data only ONCE and reuses

    the result for both 'quota' and 'quota_summary' keys.
    """
    db_file = tmp_path / "test_dedup.db"
    init_db(db_file)

    with get_db_connection(db_file) as conn:
        with patch(
            "context_monitor.dashboard.api_routes.query_quota_data",
            wraps=api_routes.query_quota_data,
        ) as mock_qqd:
            res = api_routes.query_summary_data(conn)
            # Must be called exactly once
            assert mock_qqd.call_count == 1
            # Both keys must point to identical results
            assert res["quota"] == res["quota_summary"]
            assert res["quota"] is res["quota_summary"]


def _seed_timeline_test_db(conn) -> None:
    """Helper to seed 45 days of multi-project steps with boundary timestamps."""
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO conversations (id, title, project, model_name, created_at, total_steps, total_tokens) VALUES 
        ('c1', 'Conv 1', 'project-alpha', 'Gemini Flash', '2026-08-01T00:00:00Z', 10, 10000),
        ('c2', 'Conv 2', 'project-beta', 'Gemini Pro', '2026-08-01T00:00:00Z', 10, 10000),
        ('c3', 'Conv 3', '', 'Gemini Flash', '2026-08-01T00:00:00Z', 10, 10000)
    """
    )
    now_utc = datetime.now(timezone.utc)
    steps = []
    step_idx = 1
    # Distribute past steps across 45 days, 3 distinct hours per day
    for d in range(45):
        for offset_hours in [1, 8, 16]:
            step_dt = now_utc - timedelta(days=d, hours=offset_hours)
            ts = step_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
            cid = "c1" if offset_hours == 1 else ("c2" if offset_hours == 8 else "c3")
            steps.append(
                (
                    cid,
                    step_idx,
                    "coding",
                    "code",
                    "edit",
                    "write_to_file",
                    "Gemini Flash",
                    100,
                    "",
                    ts,
                    0.05,
                    500,
                    100,
                )
            )
            step_idx += 1

    cur.executemany(
        """
        INSERT INTO steps (
            conversation_id, step_index, phase, category, activity,
            tool_or_source, model_name, est_tokens, detail, created_at,
            billed_cost, billed_input_tokens, billed_output_tokens
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        steps,
    )
    conn.commit()


def test_query_timeline_data_days_optimization_parity(tmp_path: Path):
    """Verifies that query_timeline_data with days=7, 14, 30 produces exact parity

    with unbounded queries for the requested window, including steps, tokens, cost,
    sessions, and project attribution breakdown.
    """
    db_file = tmp_path / "test_timeline_parity.db"
    init_db(db_file)

    with get_db_connection(db_file) as conn:
        _seed_timeline_test_db(conn)

        unbounded = api_routes.query_timeline_data(conn, days=None, tz="UTC")
        assert len(unbounded) >= 45

        for d in [7, 14, 30]:
            bounded = api_routes.query_timeline_data(conn, days=d, tz="UTC")
            expected_slice = unbounded[-d:]

            assert len(bounded) == d
            assert len(expected_slice) == d

            # Detailed element-by-element assertion
            for i in range(d):
                b_item = bounded[i]
                u_item = expected_slice[i]
                assert b_item["day"] == u_item["day"]
                assert b_item["steps"] == u_item["steps"]
                assert b_item["tokens"] == u_item["tokens"]
                assert b_item["cost"] == u_item["cost"]
                assert b_item["sessions"] == u_item["sessions"]
                assert b_item["projects"] == u_item["projects"]

            # Exact object match
            assert bounded == expected_slice

        # Project filtering parity
        proj_bounded = api_routes.query_timeline_data(
            conn, days=7, tz="UTC", project="project-alpha"
        )
        proj_unbounded = api_routes.query_timeline_data(
            conn, days=None, tz="UTC", project="project-alpha"
        )
        assert len(proj_bounded) == 7
        assert proj_bounded == proj_unbounded[-7:]
        for item in proj_bounded:
            for p in item["projects"]:
                assert p == "project-alpha"

        # Unassigned project filtering parity
        unassigned_bounded = api_routes.query_timeline_data(
            conn, days=7, tz="UTC", project="(unassigned)"
        )
        unassigned_unbounded = api_routes.query_timeline_data(
            conn, days=None, tz="UTC", project="(unassigned)"
        )
        assert len(unassigned_bounded) == 7
        assert unassigned_bounded == unassigned_unbounded[-7:]
        for item in unassigned_bounded:
            for p in item["projects"]:
                assert p == "(unassigned)"


def test_query_timeline_data_timezones(tmp_path: Path):
    """Verifies that query_timeline_data date attribution and window boundaries

    accurately respect timezones without missing records shifted near UTC day boundaries,
    including extreme timezones from UTC-11 to UTC+14.
    """
    db_file = tmp_path / "test_timeline_tz.db"
    init_db(db_file)

    with get_db_connection(db_file) as conn:
        _seed_timeline_test_db(conn)

        # Also add boundary timestamps right before and after midnight
        now_utc = datetime.now(timezone.utc)
        boundary_steps = [
            (
                "c1",
                99901,
                "coding",
                "code",
                "edit",
                "write_to_file",
                "Gemini Flash",
                100,
                "",
                (now_utc - timedelta(days=6)).strftime("%Y-%m-%dT23:59:59Z"),
                0.05,
                500,
                100,
            ),
            (
                "c2",
                99902,
                "coding",
                "code",
                "edit",
                "write_to_file",
                "Gemini Flash",
                100,
                "",
                (now_utc - timedelta(days=7)).strftime("%Y-%m-%dT00:00:01Z"),
                0.05,
                500,
                100,
            ),
        ]
        conn.executemany(
            """
            INSERT INTO steps (
                conversation_id, step_index, phase, category, activity,
                tool_or_source, model_name, est_tokens, detail, created_at,
                billed_cost, billed_input_tokens, billed_output_tokens
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            boundary_steps,
        )
        conn.commit()

        test_tzs = [
            "UTC",
            "America/New_York",
            "Asia/Tokyo",
            "Pacific/Honolulu",
            "Europe/London",
            "Pacific/Kiritimati",  # UTC+14
            "Pacific/Niue",  # UTC-11
        ]
        for tz_name in test_tzs:
            unbounded = api_routes.query_timeline_data(conn, days=None, tz=tz_name)
            for d in [7, 14, 30]:
                bounded = api_routes.query_timeline_data(conn, days=d, tz=tz_name)
                assert len(bounded) == d
                assert bounded == unbounded[-d:], (
                    f"Parity mismatch for tz={tz_name}, days={d}"
                )


def test_query_timeline_data_edge_cases(tmp_path: Path):
    """Verifies edge cases for query_timeline_data: string days ('30', '7'),

    float strings ('7.0', '30.0'), zero days (0, '0'), negative days (-5), None,
    booleans (False, True), large overflow numbers, and invalid input ('invalid', '').
    """
    db_file = tmp_path / "test_timeline_edge.db"
    init_db(db_file)

    with get_db_connection(db_file) as conn:
        _seed_timeline_test_db(conn)

        # String days representations
        t30_int = api_routes.query_timeline_data(conn, days=30, tz="UTC")
        t30_str = api_routes.query_timeline_data(conn, days="30", tz="UTC")
        assert len(t30_str) == 30
        assert t30_str == t30_int

        t7_int = api_routes.query_timeline_data(conn, days=7, tz="UTC")
        t7_str = api_routes.query_timeline_data(conn, days="7", tz="UTC")
        assert len(t7_str) == 7
        assert t7_str == t7_int

        # Float string days representations
        t7_float_str = api_routes.query_timeline_data(conn, days="7.0", tz="UTC")
        assert len(t7_float_str) == 7
        assert t7_float_str == t7_int

        t30_float_str = api_routes.query_timeline_data(conn, days="30.0", tz="UTC")
        assert len(t30_float_str) == 30
        assert t30_float_str == t30_int

        # Zero and negative days
        assert api_routes.query_timeline_data(conn, days=0, tz="UTC") == []
        assert api_routes.query_timeline_data(conn, days="0", tz="UTC") == []
        assert api_routes.query_timeline_data(conn, days=-5, tz="UTC") == []

        # None and invalid inputs (graceful full history fallback)
        unbounded = api_routes.query_timeline_data(conn, days=None, tz="UTC")
        assert len(unbounded) >= 45

        invalid_str = api_routes.query_timeline_data(conn, days="invalid", tz="UTC")
        assert invalid_str == unbounded

        empty_str = api_routes.query_timeline_data(conn, days="", tz="UTC")
        assert empty_str == unbounded

        # Booleans should not coerce to 0/1; they fall back to unbounded full scan
        assert api_routes.query_timeline_data(conn, days=False, tz="UTC") == unbounded
        assert api_routes.query_timeline_data(conn, days=True, tz="UTC") == unbounded

        # Extreme integer overflow fallback
        assert api_routes.query_timeline_data(conn, days=10**100, tz="UTC") == unbounded


def test_query_timeline_data_uses_created_at_index(tmp_path: Path):
    """Verifies that SQLite EXPLAIN QUERY PLAN uses idx_steps_created index

    when query_timeline_data executes with a bounded date range cutoff.
    """
    db_file = tmp_path / "test_timeline_index.db"
    init_db(db_file)

    with get_db_connection(db_file) as conn:
        _seed_timeline_test_db(conn)

        executed_queries: list[tuple[str, tuple]] = []

        class SpyCursor:
            def __init__(self, real):
                self._real = real

            def execute(self, sql, params=()):
                executed_queries.append((sql, params))
                return self._real.execute(sql, params)

            def __getattr__(self, name):
                return getattr(self._real, name)

        class SpyConn:
            def __init__(self, real):
                self._real = real

            def cursor(self):
                return SpyCursor(self._real.cursor())

            def __getattr__(self, name):
                return getattr(self._real, name)

        spy_conn = SpyConn(conn)
        bounded_res = api_routes.query_timeline_data(spy_conn, days=7, tz="UTC")
        assert len(bounded_res) == 7

        # Extract the actual timeline query (targeting hourly_step_rollups or fallback steps)
        rollup_queries = [
            (sql, params)
            for sql, params in executed_queries
            if "FROM hourly_step_rollups" in sql and "hour_key IS NOT NULL" in sql
        ]
        if rollup_queries:
            assert len(rollup_queries) == 1
            sql, params = rollup_queries[0]
            assert "hour_key >= ?" in sql
            cur = conn.cursor()
            plan_bounded = cur.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()
            bounded_details = [r["detail"] for r in plan_bounded]
            assert any(
                "SEARCH" in d and "hourly_step_rollups" in d for d in bounded_details
            ), f"Expected index search in query plan: {bounded_details}"
        else:
            steps_queries = [
                (sql, params) for sql, params in executed_queries if "FROM steps" in sql
            ]
            assert len(steps_queries) == 1, (
                f"Expected exactly 1 steps query, got: {steps_queries}"
            )
            sql, params = steps_queries[0]
            assert "created_at >= ?" in sql

            cur = conn.cursor()
            plan_bounded = cur.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()
            bounded_details = [r["detail"] for r in plan_bounded]
            assert any(
                "idx_steps_created" in d and "SEARCH" in d for d in bounded_details
            ), f"Expected index search in query plan: {bounded_details}"

        # Now verify unbounded query plan
        executed_queries.clear()
        unbounded_res = api_routes.query_timeline_data(spy_conn, days=None, tz="UTC")
        assert len(unbounded_res) >= 45

        unbounded_rollup_queries = [
            (sql, params)
            for sql, params in executed_queries
            if "FROM hourly_step_rollups" in sql and "hour_key IS NOT NULL" in sql
        ]
        if unbounded_rollup_queries:
            assert len(unbounded_rollup_queries) == 1
            u_sql, u_params = unbounded_rollup_queries[0]
            assert "hour_key >= ?" not in u_sql
            plan_unbounded = cur.execute(
                f"EXPLAIN QUERY PLAN {u_sql}", u_params
            ).fetchall()
            unbounded_details = [r["detail"] for r in plan_unbounded]
            assert any("SCAN hourly_step_rollups" in d for d in unbounded_details), (
                f"Expected full scan in unbounded query plan: {unbounded_details}"
            )
        else:
            unbounded_steps_queries = [
                (sql, params) for sql, params in executed_queries if "FROM steps" in sql
            ]
            assert len(unbounded_steps_queries) == 1
            u_sql, u_params = unbounded_steps_queries[0]
            assert "created_at >= ?" not in u_sql

            plan_unbounded = cur.execute(
                f"EXPLAIN QUERY PLAN {u_sql}", u_params
            ).fetchall()
            unbounded_details = [r["detail"] for r in plan_unbounded]
            assert any("SCAN steps" in d for d in unbounded_details), (
                f"Expected full table scan in unbounded query plan: {unbounded_details}"
            )


def test_query_timeline_data_malformed_timestamps_graceful(tmp_path: Path):
    """Verifies that rows with malformed or non-ISO timestamps do not crash query_timeline_data."""
    db_file = tmp_path / "test_timeline_malformed.db"
    init_db(db_file)

    with get_db_connection(db_file) as conn:
        _seed_timeline_test_db(conn)

        # Inject malformed created_at rows into steps
        malformed_rows = [
            (
                "c1",
                88801,
                "coding",
                "code",
                "edit",
                "write_to_file",
                "Gemini Flash",
                100,
                "",
                "invalid-iso-string",
                0.05,
                500,
                100,
            ),
            (
                "c2",
                88802,
                "coding",
                "code",
                "edit",
                "write_to_file",
                "Gemini Flash",
                100,
                "",
                "2026-99-99 99:99",
                0.05,
                500,
                100,
            ),
            (
                "c3",
                88803,
                "coding",
                "code",
                "edit",
                "write_to_file",
                "Gemini Flash",
                100,
                "",
                "not-a-timestamp",
                0.05,
                500,
                100,
            ),
        ]
        conn.executemany(
            """
            INSERT INTO steps (
                conversation_id, step_index, phase, category, activity,
                tool_or_source, model_name, est_tokens, detail, created_at,
                billed_cost, billed_input_tokens, billed_output_tokens
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            malformed_rows,
        )
        conn.commit()

        # Both bounded and unbounded should succeed without unhandled exceptions
        bounded = api_routes.query_timeline_data(conn, days=7, tz="UTC")
        assert len(bounded) == 7

        unbounded = api_routes.query_timeline_data(conn, days=None, tz="UTC")
        assert len(unbounded) >= 45
        assert bounded == unbounded[-7:]


def test_query_timeline_data_cycle_mode_with_quota_reset(tmp_path: Path):
    """Verifies that query_timeline_data with days='cycle' generates a static 7-day quota cycle:
    - Spans from start date to reset date (start_dt.date() to reset_dt.date()).
    - Far-left item has is_start == True and compact %a %H:%M label (e.g. Tue 21:27).
    - Far-right item has is_reset == True, %a %H:%M label, and is_future == True.
    - Intermediate days have YYYY-MM-DD label.
    - Days after today have is_future == True, 0 tokens, and 0.0 cost.
    - Only steps with created_at >= start_dt_utc are included in the week start day count.
    """
    db_file = tmp_path / "test_cycle.db"
    init_db(db_file)
    tz_str = "America/Chicago"
    target_tz = ZoneInfo(tz_str)
    now_local = datetime.now(target_tz)
    today = now_local.date()

    # Anchor reset_dt_local: exactly 5 days from today at 21:27:00
    reset_date_local = today + timedelta(days=5)
    reset_dt_local = datetime(
        reset_date_local.year,
        reset_date_local.month,
        reset_date_local.day,
        21,
        27,
        0,
        tzinfo=target_tz,
    )
    reset_dt_utc = reset_dt_local.astimezone(timezone.utc)
    start_dt_utc = reset_dt_utc - timedelta(days=7)
    start_dt_local = start_dt_utc.astimezone(target_tz)

    start_date = start_dt_local.date()
    end_date = reset_dt_local.date()

    with get_db_connection(db_file) as conn:
        upsert_quota_state(
            conn,
            [
                {
                    "bucket_id": "gemini-weekly",
                    "group_name": "Gemini Models",
                    "window": "weekly",
                    "remaining_fraction": 0.75,
                    "reset_time": reset_dt_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "calibrated_capacity": 700.0,
                    "fetched_at": datetime.now(timezone.utc).isoformat(),
                }
            ],
        )

        conn.execute(
            "INSERT INTO conversations (id, title, project, model_name, created_at) "
            "VALUES ('c1', 'Conv 1', 'project-a', 'Gemini Flash', ?)",
            (start_dt_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),),
        )

        # Seed steps:
        # 1. Step on start_date but BEFORE start_dt_utc (2 hours prior) -> must be EXCLUDED
        ts_before = (start_dt_utc - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        # 2. Step on start_date AFTER start_dt_utc (1 hour after) -> must be INCLUDED
        ts_after = (start_dt_utc + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        # 3. Step on today (middle of cycle)
        ts_today = (
            datetime(today.year, today.month, today.day, 12, 0, 0, tzinfo=target_tz)
            .astimezone(timezone.utc)
            .strftime("%Y-%m-%dT%H:%M:%SZ")
        )
        # 4. Step far in the past (10 days ago) -> must be EXCLUDED
        ts_past = (start_dt_utc - timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
        # 5. Step after reset (reset_dt + 2h) -> must be EXCLUDED
        ts_post_reset = (reset_dt_utc + timedelta(hours=2)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )

        steps_to_insert = [
            (
                "c1",
                1,
                "exec",
                "cat",
                "act",
                "t",
                "m",
                100,
                "",
                ts_before,
                1.50,
                800,
                200,
            ),
            (
                "c1",
                2,
                "exec",
                "cat",
                "act",
                "t",
                "m",
                100,
                "",
                ts_after,
                3.00,
                2000,
                500,
            ),
            (
                "c1",
                3,
                "exec",
                "cat",
                "act",
                "t",
                "m",
                100,
                "",
                ts_today,
                5.00,
                4000,
                1000,
            ),
            (
                "c1",
                4,
                "exec",
                "cat",
                "act",
                "t",
                "m",
                100,
                "",
                ts_past,
                2.00,
                1000,
                500,
            ),
            (
                "c1",
                5,
                "exec",
                "cat",
                "act",
                "t",
                "m",
                100,
                "",
                ts_post_reset,
                4.00,
                3000,
                1000,
            ),
        ]
        conn.executemany(
            """
            INSERT INTO steps (
                conversation_id, step_index, phase, category, activity,
                tool_or_source, model_name, est_tokens, detail, created_at,
                billed_cost, billed_input_tokens, billed_output_tokens
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            steps_to_insert,
        )
        conn.commit()

        # Query cycle data
        timeline = api_routes.query_timeline_data(conn, days="cycle", tz=tz_str)

        # Assertions
        assert len(timeline) >= 8  # 7-day cycle spans start_date through reset_date
        assert timeline[0]["day"] == start_date.strftime("%Y-%m-%d")
        assert timeline[-1]["day"] == end_date.strftime("%Y-%m-%d")

        # Far-left item (week start)
        first = timeline[0]
        assert first["is_start"] is True
        assert first["is_reset"] is False
        assert first["label"] == start_dt_local.strftime("%a %H:%M")
        # Verify strict boundary filtering: step_before excluded, only step_after counted
        assert first["steps"] == 1
        assert first["tokens"] == 2500  # 2000 in + 500 out
        assert first["cost"] == 3.00

        # Far-right item (reset day)
        last = timeline[-1]
        assert last["is_start"] is False
        assert last["is_reset"] is True
        assert last["label"] == reset_dt_local.strftime("%a %H:%M")
        assert last["is_future"] is True
        assert last["tokens"] == 0
        assert last["cost"] == 0.0
        assert last["steps"] == 0

        # Intermediate days and future days checks
        for item in timeline[1:-1]:
            assert item["is_start"] is False
            assert item["is_reset"] is False
            assert item["label"] == item["day"]
            item_date = datetime.strptime(item["day"], "%Y-%m-%d").date()
            if item_date > today:
                assert item["is_future"] is True
                assert item["tokens"] == 0
                assert item["cost"] == 0.0
                assert item["steps"] == 0
            elif item_date == today:
                assert item["is_future"] is False
                assert item["tokens"] == 5000
                assert item["cost"] == 5.00
                assert item["steps"] == 1
            else:
                assert item["is_future"] is False


def test_query_timeline_data_cycle_mode_fallback_without_quota(tmp_path: Path):
    """Verifies that if quota_state has no reset time, days='cycle' gracefully falls back
    to a standard 7-day window ending today.
    """
    db_file = tmp_path / "test_fallback.db"
    init_db(db_file)
    tz_str = "America/Chicago"
    target_tz = ZoneInfo(tz_str)
    today = datetime.now(target_tz).date()

    with get_db_connection(db_file) as conn:
        # Without any quota_state rows
        timeline = api_routes.query_timeline_data(conn, days="cycle", tz=tz_str)
        assert len(timeline) == 7
        assert timeline[-1]["day"] == today.strftime("%Y-%m-%d")
        assert timeline[0]["day"] == (today - timedelta(days=6)).strftime("%Y-%m-%d")
        for item in timeline:
            assert item["is_start"] is False
            assert item["is_reset"] is False
            assert item["is_future"] is False
            assert item["label"] == item["day"]

        # Also test with empty reset_time in quota_state
        upsert_quota_state(
            conn,
            [
                {
                    "bucket_id": "gemini-weekly",
                    "group_name": "Gemini Models",
                    "window": "weekly",
                    "remaining_fraction": 1.0,
                    "reset_time": "",
                    "calibrated_capacity": 700.0,
                    "fetched_at": datetime.now(timezone.utc).isoformat(),
                }
            ],
        )
        timeline_empty_reset = api_routes.query_timeline_data(
            conn, days="reset", tz=tz_str
        )
        assert len(timeline_empty_reset) == 7
        assert timeline_empty_reset[-1]["day"] == today.strftime("%Y-%m-%d")


def test_query_timeline_data_cycle_project_filtering(tmp_path: Path):
    """Verifies project filtering correctly isolates project tokens within the cycle window."""
    db_file = tmp_path / "test_project_filter.db"
    init_db(db_file)
    now_utc = datetime.now(timezone.utc).replace(microsecond=0)
    reset_dt_utc = now_utc + timedelta(days=4)

    with get_db_connection(db_file) as conn:
        upsert_quota_state(
            conn,
            [
                {
                    "bucket_id": "gemini-weekly",
                    "group_name": "Gemini Models",
                    "window": "weekly",
                    "remaining_fraction": 0.8,
                    "reset_time": reset_dt_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "calibrated_capacity": 700.0,
                    "fetched_at": now_utc.isoformat(),
                }
            ],
        )

        conn.execute(
            "INSERT INTO conversations (id, title, project) VALUES "
            "('c_alpha', 'Alpha Conv', 'project-alpha'), "
            "('c_beta', 'Beta Conv', 'project-beta')"
        )

        now_iso = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
        conn.executemany(
            """
            INSERT INTO steps (
                conversation_id, step_index, phase, category, activity,
                tool_or_source, model_name, est_tokens, detail, created_at,
                billed_cost, billed_input_tokens, billed_output_tokens
            ) VALUES (?, ?, 'exec', 'cat', 'act', 't', 'm', 100, '', ?, ?, ?, ?)
            """,
            [
                ("c_alpha", 1, now_iso, 2.00, 3000, 1000),  # 4000 tokens
                ("c_beta", 1, now_iso, 3.50, 5000, 2000),  # 7000 tokens
            ],
        )
        conn.commit()

        # Query for project-alpha
        tl_alpha = api_routes.query_timeline_data(
            conn, days="cycle", tz="UTC", project="project-alpha"
        )
        today_str = now_utc.strftime("%Y-%m-%d")
        today_alpha = next(d for d in tl_alpha if d["day"] == today_str)
        assert today_alpha["tokens"] == 4000
        assert today_alpha["cost"] == 2.00
        assert today_alpha["projects"] == {"project-alpha": 4000}

        # Query for project-beta
        tl_beta = api_routes.query_timeline_data(
            conn, days="cycle", tz="UTC", project="project-beta"
        )
        today_beta = next(d for d in tl_beta if d["day"] == today_str)
        assert today_beta["tokens"] == 7000
        assert today_beta["cost"] == 3.50
        assert today_beta["projects"] == {"project-beta": 7000}

        # Query all
        tl_all = api_routes.query_timeline_data(conn, days="cycle", tz="UTC")
        today_all = next(d for d in tl_all if d["day"] == today_str)
        assert today_all["tokens"] == 11000
        assert today_all["cost"] == 5.50
        assert today_all["projects"] == {"project-alpha": 4000, "project-beta": 7000}


def test_query_timeline_data_project_model_breakdown(tmp_path: Path):
    db_file = tmp_path / "test_tl_models.db"
    init_db(db_file)
    with get_db_connection(db_file) as conn:
        now_utc = datetime.now(timezone.utc).replace(microsecond=0)
        today_iso = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
        today_str = now_utc.strftime("%Y-%m-%d")

        conn.execute(
            "INSERT INTO conversations (id, title, project, model_name, created_at) VALUES ('c1', 'C1', 'proj-alpha', 'Gemini 4 Carbon (Medium)', ?)",
            (today_iso,),
        )
        conn.execute(
            "INSERT INTO conversations (id, title, project, model_name, created_at) VALUES ('c2', 'C2', 'proj-beta', 'Gemini 4 Neon (High)', ?)",
            (today_iso,),
        )
        conn.execute(
            """
            INSERT INTO steps (conversation_id, step_index, created_at, model_name, est_tokens, billed_cost, billed_input_tokens, billed_output_tokens)
            VALUES
            ('c1', 1, ?, 'model_placeholder_m525', 1000, 0.40, 800, 200),
            ('c1', 2, ?, 'Gemini 4 Hydrogen (Medium)', 500, 0.15, 400, 100),
            ('c1', 3, ?, NULL, 300, 0.10, 200, 100),
            ('c2', 1, ?, 'Gemini 4 Neon (High)', 2000, 1.50, 1500, 500)
            """,
            (today_iso, today_iso, today_iso, today_iso),
        )
        conn.commit()

        # Filtered to proj-alpha: models grouped by family, proj-beta excluded
        res_alpha = api_routes.query_timeline_data(conn, days=7, tz="UTC", project="proj-alpha")
        day_alpha = next(d for d in res_alpha if d["day"] == today_str)
        assert day_alpha["models"] == {
            "Gemini 4 Hydrogen": 1500,
            "Gemini 4 Carbon": 300,
        }
        assert abs(day_alpha["model_costs"]["Gemini 4 Hydrogen"] - 0.55) < 1e-4
        assert abs(day_alpha["model_costs"]["Gemini 4 Carbon"] - 0.10) < 1e-4
        assert sum(day_alpha["models"].values()) == day_alpha["tokens"]

        # Bounded vs unbounded parity holds with models & model_costs
        res_alpha_all = api_routes.query_timeline_data(conn, days=None, tz="UTC", project="proj-alpha")
        assert res_alpha == res_alpha_all[-7:]

        # All projects mode keeps models empty
        res_all = api_routes.query_timeline_data(conn, days=7, tz="UTC", project="all")
        day_all = next(d for d in res_all if d["day"] == today_str)
        assert day_all["models"] == {}
        assert day_all["model_costs"] == {}


def test_query_timeline_data_cycle_project_model_boundary_and_fallback(tmp_path: Path):
    db_file = tmp_path / "test_tl_cycle_models.db"
    init_db(db_file)
    with get_db_connection(db_file) as conn:
        now_utc = datetime.now(timezone.utc).replace(minute=30, second=0, microsecond=0)
        reset_utc = now_utc + timedelta(days=3)
        start_utc = reset_utc - timedelta(days=7)
        before_boundary = (start_utc - timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S")
        after_boundary = (start_utc + timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
        start_day_str = start_utc.strftime("%Y-%m-%d")

        conn.execute(
            """
            INSERT INTO quota_state (bucket_id, group_name, window, remaining_fraction, reset_time, calibrated_capacity, fetched_at)
            VALUES ('gemini-weekly', 'Gemini Weekly', 'weekly', 0.8, ?, 100.0, ?)
            """,
            (reset_utc.strftime("%Y-%m-%dT%H:%M:%SZ"), now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")),
        )
        conn.execute(
            "INSERT INTO conversations (id, title, project, model_name, created_at) VALUES ('cb1', 'Boundary', 'proj-b', 'Gemini 3.8 Flash (High)', ?)",
            (before_boundary,),
        )
        conn.execute(
            """
            INSERT INTO steps (conversation_id, step_index, created_at, model_name, est_tokens, billed_cost, billed_input_tokens, billed_output_tokens)
            VALUES
            ('cb1', 1, ?, 'Gemini 4 Neon (High)', 999, 0.99, 900, 99),
            ('cb1', 2, ?, 'gemini-pro-orchestrator-argon', 500, 0.25, 400, 100)
            """,
            (before_boundary, after_boundary),
        )
        conn.commit()

        tl_cycle = api_routes.query_timeline_data(conn, days="cycle", tz="UTC", project="proj-b")
        start_item = tl_cycle[0]
        assert start_item["day"] == start_day_str
        assert start_item["tokens"] == 500
        assert start_item["models"] == {"Gemini 4 Argon": 500}
        assert abs(start_item["model_costs"]["Gemini 4 Argon"] - 0.25) < 1e-4

        # Fallback to steps if hourly_model_rollups is missing
        conn.execute("DROP TABLE hourly_model_rollups")
        conn.commit()
        tl_fallback = api_routes.query_timeline_data(conn, days="cycle", tz="UTC", project="proj-b")
        assert tl_fallback[0]["models"] == {"Gemini 4 Argon": 500}


def test_get_target_tz_handles_zoneinfo_and_tzinfo_instances(monkeypatch):
    """Verifies get_target_tz directly returns ZoneInfo and tzinfo instances without
    raising TypeError or falling back to environment/system local timezone.
    """
    monkeypatch.setenv("TZ", "UTC")
    chicago_tz = ZoneInfo("America/Chicago")
    tokyo_tz = ZoneInfo("Asia/Tokyo")

    # ZoneInfo instance passed
    assert api_routes.get_target_tz(chicago_tz) == chicago_tz
    assert api_routes.get_target_tz(tokyo_tz) == tokyo_tz

    # datetime.timezone instance passed
    assert api_routes.get_target_tz(timezone.utc) == timezone.utc

    # String passed
    assert api_routes.get_target_tz("America/Chicago") == chicago_tz
    assert api_routes.get_target_tz("  America/Chicago  ") == chicago_tz


def test_query_timeline_data_cycle_edge_cases(tmp_path: Path):
    """Verifies edge cases for cycle mode:
    - Subsecond reset_time and created_at timestamps are included without dropped boundaries
    - Timestamps with spaces (e.g. 'YYYY-MM-DD HH:MM:SS') are correctly matched
    - Expired/past reset times gracefully fall back to 7 days ending today
    - Leading/trailing whitespace in days parameter (e.g. '  cycle  ')
    - Passing tz as a ZoneInfo instance
    - Fallback to 3p-weekly bucket when gemini-weekly is absent
    """
    db_file = tmp_path / "test_cycle_edge.db"
    init_db(db_file)
    tz = ZoneInfo("America/Chicago")
    today = datetime.now(tz).date()

    with get_db_connection(db_file) as conn:
        now_utc = datetime.now(timezone.utc).replace(microsecond=500000)
        reset_dt_utc = now_utc + timedelta(days=4)
        start_dt_utc = reset_dt_utc - timedelta(days=7)

        # 1. Test sub-second timestamps and space-separated timestamps
        upsert_quota_state(
            conn,
            [
                {
                    "bucket_id": "gemini-weekly",
                    "group_name": "Gemini Models",
                    "window": "weekly",
                    "remaining_fraction": 0.8,
                    "reset_time": reset_dt_utc.strftime("%Y-%m-%dT%H:%M:%S.500Z"),
                    "calibrated_capacity": 700.0,
                    "fetched_at": now_utc.isoformat(),
                }
            ],
        )

        conn.execute(
            "INSERT INTO conversations (id, title, project) VALUES ('c_edge', 'Edge Conv', 'p1')"
        )

        # Insert:
        # a) Step at exact start_dt_utc with subseconds (.500Z) -> must be INCLUDED
        # b) Step on start date with space separator ('YYYY-MM-DD HH:MM:SS') after start_dt_utc -> must be INCLUDED
        # c) Step 10 seconds before start_dt_utc -> must be EXCLUDED
        ts_exact_subsecond = start_dt_utc.strftime("%Y-%m-%dT%H:%M:%S.500Z")
        ts_space = (start_dt_utc + timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S")
        ts_before = (start_dt_utc - timedelta(seconds=10)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )

        conn.executemany(
            """
            INSERT INTO steps (
                conversation_id, step_index, phase, category, activity,
                tool_or_source, model_name, est_tokens, detail, created_at,
                billed_cost, billed_input_tokens, billed_output_tokens
            ) VALUES (?, ?, 'exec', 'cat', 'act', 't', 'm', 100, '', ?, 1.0, 500, 500)
            """,
            [
                ("c_edge", 1, ts_exact_subsecond),
                ("c_edge", 2, ts_space),
                ("c_edge", 3, ts_before),
            ],
        )
        conn.commit()

        # Query passing ZoneInfo instance and whitespace in '  cycle  '
        tl = api_routes.query_timeline_data(conn, days="  cycle  ", tz=tz)
        assert len(tl) >= 8
        first_day = tl[0]
        assert first_day["is_start"] is True
        # Both ts_exact_subsecond and ts_space are included, ts_before excluded
        assert first_day["steps"] == 2
        assert first_day["tokens"] == 2000

        # 2. Test expired reset time in the past falls back to 7 days ending today
        past_reset = datetime.now(timezone.utc) - timedelta(days=10)
        upsert_quota_state(
            conn,
            [
                {
                    "bucket_id": "gemini-weekly",
                    "group_name": "Gemini Models",
                    "window": "weekly",
                    "remaining_fraction": 0.8,
                    "reset_time": past_reset.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "calibrated_capacity": 700.0,
                    "fetched_at": past_reset.isoformat(),
                }
            ],
        )
        tl_expired = api_routes.query_timeline_data(conn, days="cycle", tz=tz)
        assert len(tl_expired) == 7
        assert tl_expired[-1]["day"] == today.strftime("%Y-%m-%d")
        assert tl_expired[0]["day"] == (today - timedelta(days=6)).strftime("%Y-%m-%d")
        assert all(item["is_start"] is False for item in tl_expired)
        assert all(item["is_reset"] is False for item in tl_expired)

        # 3. Test fallback to 3p-weekly bucket when gemini-weekly is absent
        conn.execute("DELETE FROM quota_state")
        upcoming_3p = datetime.now(timezone.utc) + timedelta(days=3)
        upsert_quota_state(
            conn,
            [
                {
                    "bucket_id": "3p-weekly",
                    "group_name": "Claude and GPT models",
                    "window": "weekly",
                    "remaining_fraction": 0.9,
                    "reset_time": upcoming_3p.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "calibrated_capacity": 200.0,
                    "fetched_at": datetime.now(timezone.utc).isoformat(),
                }
            ],
        )
        tl_3p = api_routes.query_timeline_data(conn, days="cycle", tz=tz)
        assert len(tl_3p) >= 8
        assert tl_3p[0]["is_start"] is True
        assert tl_3p[-1]["is_reset"] is True


def test_query_activity_matrix_granular_normalizations(temp_db):
    conn = get_connection(temp_db)
    now_utc = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    recent_hk = now_utc.strftime("%Y-%m-%dT%H")
    older_dt = now_utc - timedelta(days=7)
    older_hk = older_dt.strftime("%Y-%m-%dT%H")
    ancient_dt = now_utc - timedelta(days=49)
    ancient_hk = ancient_dt.strftime("%Y-%m-%dT%H")

    conn.execute("INSERT INTO conversations (id, project) VALUES ('c1', 'proj-a')")
    conn.execute(
        """
        INSERT INTO hourly_step_rollups (hour_key, conversation_id, step_count, est_tokens, billed_tokens, billed_cost)
        VALUES (?, 'c1', 300, 1500, 0, 0.0),
               (?, 'c1', 600, 3000, 0, 0.0),
               (?, 'c1', 900, 4500, 0, 0.0)
        """,
        (recent_hk, older_hk, ancient_hk),
    )
    conn.commit()

    matrix = query_activity_matrix(conn, tz="UTC")
    wd = now_utc.weekday()
    hr = now_utc.hour

    assert "hourly_aggregate_30d" in matrix
    assert "hourly_aggregate_avg" in matrix
    assert "weekday_active_counts" in matrix
    assert len(matrix["hourly_aggregate_30d"]) == 7
    assert len(matrix["hourly_aggregate_avg"]) == 7
    assert len(matrix["weekday_active_counts"]) == 7

    # Strict type verification across all dimensions
    assert all(len(row) == 24 for row in matrix["hourly_aggregate_30d"])
    assert all(len(row) == 24 for row in matrix["hourly_aggregate_avg"])
    assert all(isinstance(x, int) for row in matrix["hourly_aggregate_30d"] for x in row)
    assert all(isinstance(x, float) for row in matrix["hourly_aggregate_avg"] for x in row)
    assert all(isinstance(x, int) for x in matrix["weekday_active_counts"])

    # All-time total includes all 3 Mondays/weekdays (300 + 600 + 900 = 1800)
    assert matrix["hourly_aggregate"][wd][hr] == 1800
    # 30-day rolling window includes only recent + 7d-ago (300 + 600 = 900)
    assert matrix["hourly_aggregate_30d"][wd][hr] == 900
    # 3 distinct active dates on that weekday -> avg = 1800 / 3 = 600.0
    assert matrix["weekday_active_counts"][wd] == 3
    assert matrix["hourly_aggregate_avg"][wd][hr] == 600.0

    # Inactive hours on that weekday must be float 0.0
    inactive_hr = (hr + 1) % 24
    assert matrix["hourly_aggregate_avg"][wd][inactive_hr] == 0.0
    assert isinstance(matrix["hourly_aggregate_avg"][wd][inactive_hr], float)

    # Invariant: 30-day hourly aggregate sum matches sum of past_30_days_hourly cells
    sum_30d_agg = sum(sum(row) for row in matrix["hourly_aggregate_30d"])
    sum_30d_daily = sum(sum(hours) for hours in matrix["past_30_days_hourly"].values())
    assert sum_30d_agg == sum_30d_daily == 900

    # Invariant: All-time hourly aggregate sum matches sum of daily steps
    sum_all_agg = sum(sum(row) for row in matrix["hourly_aggregate"])
    sum_all_daily = sum(d["steps"] for d in matrix["daily"].values())
    assert sum_all_agg == sum_all_daily == 1800

    conn.close()


def test_query_activity_matrix_granular_normalizations_edge_cases(temp_db):
    conn = get_connection(temp_db)

    # 1. Empty database verification: strict types and zeros
    matrix_empty = query_activity_matrix(conn, tz="UTC")
    assert "hourly_aggregate_30d" in matrix_empty
    assert "hourly_aggregate_avg" in matrix_empty
    assert "weekday_active_counts" in matrix_empty
    assert matrix_empty["weekday_active_counts"] == [0] * 7
    assert matrix_empty["hourly_aggregate_30d"] == [[0] * 24 for _ in range(7)]
    assert matrix_empty["hourly_aggregate_avg"] == [[0.0] * 24 for _ in range(7)]
    assert all(isinstance(x, float) for row in matrix_empty["hourly_aggregate_avg"] for x in row)
    assert all(isinstance(x, int) for row in matrix_empty["hourly_aggregate_30d"] for x in row)

    # 2. Multiple conversations & hours on the same calendar day count as 1 active date
    now_utc = (datetime.now(timezone.utc) - timedelta(days=1)).replace(
        hour=12, minute=0, second=0, microsecond=0
    )
    hk1 = now_utc.strftime("%Y-%m-%dT%H")
    hr1 = now_utc.hour
    prev_hour_dt = now_utc - timedelta(hours=2)
    hk2 = prev_hour_dt.strftime("%Y-%m-%dT%H")
    hr2 = prev_hour_dt.hour
    wd = now_utc.weekday()

    conn.execute("INSERT INTO conversations (id, project) VALUES ('c1', 'proj-alpha'), ('c2', 'proj-beta'), ('c3', NULL)")
    conn.execute(
        """
        INSERT INTO hourly_step_rollups (hour_key, conversation_id, step_count, est_tokens, billed_tokens, billed_cost)
        VALUES (?, 'c1', 100, 500, 0, 0.0),
               (?, 'c2', 200, 1000, 0, 0.0),
               (?, 'c1', 50, 250, 0, 0.0),
               (?, 'c3', 75, 300, 0, 0.0)
        """,
        (hk1, hk1, hk2, hk1),
    )
    conn.commit()

    matrix = query_activity_matrix(conn, tz="UTC")
    # Same calendar day -> weekday active count should be 1
    assert matrix["weekday_active_counts"][wd] == 1
    assert matrix["hourly_aggregate"][wd][hr1] == 375
    assert matrix["hourly_aggregate_30d"][wd][hr1] == 375
    assert matrix["hourly_aggregate_avg"][wd][hr1] == 375.0
    assert matrix["hourly_aggregate"][wd][hr2] == 50
    assert matrix["hourly_aggregate_30d"][wd][hr2] == 50
    assert matrix["hourly_aggregate_avg"][wd][hr2] == 50.0

    # 3. Project filtering (including unassigned)
    matrix_alpha = query_activity_matrix(conn, tz="UTC", project="proj-alpha")
    assert matrix_alpha["weekday_active_counts"][wd] == 1
    assert matrix_alpha["hourly_aggregate"][wd][hr1] == 100
    assert matrix_alpha["hourly_aggregate_30d"][wd][hr1] == 100
    assert matrix_alpha["hourly_aggregate_avg"][wd][hr1] == 100.0

    matrix_beta = query_activity_matrix(conn, tz="UTC", project="proj-beta")
    assert matrix_beta["weekday_active_counts"][wd] == 1
    assert matrix_beta["hourly_aggregate"][wd][hr1] == 200
    assert matrix_beta["hourly_aggregate_30d"][wd][hr1] == 200
    assert matrix_beta["hourly_aggregate_avg"][wd][hr1] == 200.0

    matrix_unassigned = query_activity_matrix(conn, tz="UTC", project="(unassigned)")
    assert matrix_unassigned["weekday_active_counts"][wd] == 1
    assert matrix_unassigned["hourly_aggregate"][wd][hr1] == 75
    assert matrix_unassigned["hourly_aggregate_30d"][wd][hr1] == 75
    assert matrix_unassigned["hourly_aggregate_avg"][wd][hr1] == 75.0

    # 4. Null / zero step_count resilience
    conn.execute(
        """
        INSERT INTO hourly_step_rollups (hour_key, conversation_id, step_count, est_tokens, billed_tokens, billed_cost)
        VALUES ('2020-01-01T12', 'c1', NULL, 0, 0, 0.0),
               ('2020-01-02T12', 'c1', 0, 0, 0, 0.0)
        """
    )
    conn.commit()
    matrix_null_resilient = query_activity_matrix(conn, tz="UTC")
    assert isinstance(matrix_null_resilient["hourly_aggregate_avg"][0][0], float)

    # 5. Non-UTC timezone conversion verification
    # A step at 02:00 UTC on Wednesday is 21:00 on Tuesday in America/New_York (UTC-5 in winter, UTC-4 in daylight savings)
    tz_ny = ZoneInfo("America/New_York")
    dt_utc = datetime(2026, 4, 15, 2, 0, 0, tzinfo=timezone.utc)  # Wednesday 02:00 UTC -> Tuesday 22:00 EDT
    hk_ny = dt_utc.strftime("%Y-%m-%dT%H")
    conn.execute(
        """
        INSERT INTO hourly_step_rollups (hour_key, conversation_id, step_count, est_tokens, billed_tokens, billed_cost)
        VALUES (?, 'c1', 88, 440, 0, 0.0)
        """,
        (hk_ny,),
    )
    conn.commit()

    matrix_ny = query_activity_matrix(conn, tz="America/New_York")
    dt_local = dt_utc.astimezone(tz_ny)
    local_wd = dt_local.weekday()
    local_hr = dt_local.hour
    assert matrix_ny["hourly_aggregate"][local_wd][local_hr] >= 88
    assert matrix_ny["weekday_active_counts"][local_wd] >= 1

    # 6. Legacy fallback to steps table when hourly_step_rollups is dropped
    conn.execute("INSERT INTO steps (conversation_id, step_index, created_at, est_tokens) VALUES ('c1', 1, '2026-10-23T14:15:00', 500)")
    conn.execute("DROP TABLE hourly_step_rollups")
    conn.commit()

    matrix_fallback = query_activity_matrix(conn, tz="UTC")
    assert "hourly_aggregate_30d" in matrix_fallback
    assert "hourly_aggregate_avg" in matrix_fallback
    assert "weekday_active_counts" in matrix_fallback
    assert all(isinstance(x, float) for row in matrix_fallback["hourly_aggregate_avg"] for x in row)
    assert all(isinstance(x, int) for row in matrix_fallback["hourly_aggregate_30d"] for x in row)

    conn.close()


def test_clear_api_cache_preserves_inflight_locks():
    """Verifies clear_api_cache preserves active locked single-flight locks while pruning idle ones."""
    active_lock = threading.Lock()
    active_lock.acquire()
    idle_lock = threading.Lock()
    with server._INFLIGHT_LOCK:
        had_summary = "/api/summary" in server._INFLIGHT_KEYS
        prev_summary = server._INFLIGHT_KEYS.get("/api/summary")
        had_idle = "/api/idle" in server._INFLIGHT_KEYS
        prev_idle = server._INFLIGHT_KEYS.get("/api/idle")
        server._INFLIGHT_KEYS["/api/summary"] = active_lock
        server._INFLIGHT_KEYS["/api/idle"] = idle_lock
    with server._API_CACHE_LOCK:
        prev_cache = dict(server._API_CACHE)
        server._API_CACHE["/api/summary"] = b'{"cached": true}'
    try:
        server.clear_api_cache()
        with server._INFLIGHT_LOCK:
            assert "/api/summary" in server._INFLIGHT_KEYS
            assert server._INFLIGHT_KEYS["/api/summary"] is active_lock
            assert active_lock.locked()
            assert "/api/idle" not in server._INFLIGHT_KEYS
        with server._API_CACHE_LOCK:
            assert len(server._API_CACHE) == 0
    finally:
        if active_lock.locked():
            active_lock.release()
        with server._INFLIGHT_LOCK:
            if had_summary:
                server._INFLIGHT_KEYS["/api/summary"] = prev_summary
            else:
                server._INFLIGHT_KEYS.pop("/api/summary", None)
            if had_idle:
                server._INFLIGHT_KEYS["/api/idle"] = prev_idle
            else:
                server._INFLIGHT_KEYS.pop("/api/idle", None)
        with server._API_CACHE_LOCK:
            server._API_CACHE.clear()
            server._API_CACHE.update(prev_cache)


def test_query_activity_matrix_skips_malformed_hour_key(tmp_path: Path):
    """Verifies query_activity_matrix skips malformed hour_key rows instead of raising ValueError."""
    db_file = tmp_path / "test_malformed_hour_key.db"
    init_db(db_file)
    conn = get_db_connection(db_file)
    try:
        conn.execute("INSERT INTO conversations (id, project) VALUES ('c1', 'proj-a')")
        conn.execute(
            """
            INSERT INTO hourly_step_rollups (hour_key, conversation_id, step_count, est_tokens, billed_tokens, billed_cost)
            VALUES ('2026-11-20T12', 'c1', 42, 2100, 0, 0.0),
                   ('not-a-date', 'c1', 99, 9999, 0, 0.0)
            """
        )
        conn.commit()

        matrix = query_activity_matrix(conn, tz="UTC")
        valid_dt = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)
        assert "2026-11-20" in matrix["daily"]
        assert matrix["daily"]["2026-11-20"]["steps"] == 42
        assert matrix["daily"]["2026-11-20"]["tokens"] == 2100
        assert matrix["daily"]["2026-11-20"]["sessions"] == 1
        assert matrix["hourly_aggregate"][valid_dt.weekday()][12] == 42
        assert sum(d["steps"] for d in matrix["daily"].values()) == 42
    finally:
        conn.close()


def test_heatmap_quantile_scaling_and_8_level_palette():
    """Verifies Task 2 Activity Matrix Granularity Improvements:
    - COLOR_PALETTE defines lvl0 through lvl8 (9 stops).
    - computeQuantileThresholds computes P20, P40, P60, P75, P85, P93, P98 over non-zero values.
    - getCommitColor accepts dynamic thresholds and avoids saturation at > 1000.
    - renderYearGrid and renderQuarterGrid use formatLocalDateKey instead of toISOString.
    - #ghColorLegend and #ghScaleSummary are defined in index.html.
    - Deep verification via Node execution of script.js functions.
    """
    dashboard_dir = (
        Path(__file__).resolve().parent.parent / "src" / "context_monitor" / "dashboard"
    )
    js_file = dashboard_dir / "static" / "script.js"
    html_file = dashboard_dir / "templates" / "index.html"
    js_content = js_file.read_text(encoding="utf-8")
    html_content = html_file.read_text(encoding="utf-8")

    # 1. Static Invariants in script.js and index.html
    assert "lvl0" in js_content and "lvl8" in js_content, "COLOR_PALETTE must define lvl0 through lvl8"
    assert "computeQuantileThresholds" in js_content
    assert "formatLocalDateKey" in js_content
    assert "updateHeatmapLegend" in js_content
    assert "ghScaleSummary" in html_content
    assert "ghColorLegend" in html_content

    # In renderYearGrid and renderQuarterGrid, ensure toISOString().substring(0, 10) was replaced by formatLocalDateKey
    year_grid_body = js_content.split("function renderYearGrid(")[1].split("function renderQuarterGrid(")[0]
    quarter_grid_body = js_content.split("function renderQuarterGrid(")[1].split("function renderMonthHourlyGrid(")[0]
    assert "currentDate.toISOString().substring(0, 10)" not in year_grid_body
    assert "currentDate.toISOString().substring(0, 10)" not in quarter_grid_body
    assert "formatLocalDateKey(currentDate)" in year_grid_body
    assert "formatLocalDateKey(currentDate)" in quarter_grid_body

    # 2. Node Execution for deep mathematical and behavioral verification
    node_script = r"""
    const fs = require('fs');
    const code = fs.readFileSync('src/context_monitor/dashboard/static/script.js', 'utf8');

    const mockElements = {
      ghScaleSummary: { textContent: '' },
      ghColorLegend: {
        children: [
          { dataset: { level: 'lvl0' }, title: '' },
          { dataset: { level: 'lvl1' }, title: '' },
          { dataset: { level: 'lvl2' }, title: '' },
          { dataset: { level: 'lvl3' }, title: '' },
          { dataset: { level: 'lvl4' }, title: '' },
          { dataset: { level: 'lvl5' }, title: '' },
          { dataset: { level: 'lvl6' }, title: '' },
          { dataset: { level: 'lvl7' }, title: '' },
          { dataset: { level: 'lvl8' }, title: '' }
        ],
        querySelectorAll: function(selector) {
          return this.children;
        }
      },
      ghTooltipText: { innerHTML: '', textContent: '' }
    };

    const mockDocument = {
      getElementById: (id) => mockElements[id] || { textContent: '', className: '', style: {}, addEventListener: () => {}, classList: { add: () => {}, remove: () => {} } },
      querySelectorAll: () => [],
      addEventListener: () => {}
    };

    const mockWindow = {
      location: { search: '' },
      addEventListener: () => {},
      history: { pushState: () => {} }
    };

    const fn = new Function('window', 'document', 'Chart', 'lucide', `
      ${code}
      return {
        COLOR_PALETTE,
        computeQuantileThresholds,
        getCommitColor,
        updateHeatmapLegend,
        formatLocalDateKey
      };
    `);

    const api = fn(
      mockWindow,
      mockDocument,
      { defaults: { font: {}, elements: {}, plugins: {} }, register: () => {} },
      { createIcons: () => {} }
    );

    // Test A: COLOR_PALETTE 9 stops
    const pal = api.COLOR_PALETTE;
    const expectedKeys = ['lvl0', 'lvl1', 'lvl2', 'lvl3', 'lvl4', 'lvl5', 'lvl6', 'lvl7', 'lvl8'];
    for (const k of expectedKeys) {
      if (!pal[k]) throw new Error(`Missing ${k} in COLOR_PALETTE`);
    }
    if (Object.keys(pal).length !== 9) {
      throw new Error(`Expected exactly 9 palette stops, got ${Object.keys(pal).length}`);
    }

    // Test B: computeQuantileThresholds empty or zero
    const emptyRes = api.computeQuantileThresholds([]);
    if (emptyRes.count !== 0 || emptyRes.cutoffs.length !== 7) {
      throw new Error(`Invalid empty response: ${JSON.stringify(emptyRes)}`);
    }
    const zeroRes = api.computeQuantileThresholds([0, 0, 0]);
    if (zeroRes.count !== 0) {
      throw new Error(`Zero values should be filtered out, got count=${zeroRes.count}`);
    }
    // Edge case: Non-finite and invalid values filtered out
    const nonFiniteRes = api.computeQuantileThresholds([Infinity, -Infinity, NaN, null, 'text', -10, 100]);
    if (nonFiniteRes.count !== 1 || nonFiniteRes.min !== 100 || nonFiniteRes.max !== 100) {
      throw new Error(`Non-finite values not properly filtered: ${JSON.stringify(nonFiniteRes)}`);
    }

    // Test C: computeQuantileThresholds with distribution [10, 20, 30, ..., 100]
    const testVals = [0, 10, 20, 30, 40, 50, 60, 70, 80, 90, 100];
    const quant = api.computeQuantileThresholds(testVals);
    if (quant.count !== 10) throw new Error(`Expected 10 non-zero values, got ${quant.count}`);
    if (quant.min !== 10 || quant.max !== 100) throw new Error(`Expected min=10, max=100, got min=${quant.min}, max=${quant.max}`);
    if (quant.p50 !== 55) throw new Error(`Expected p50=55, got ${quant.p50}`);
    if (quant.cutoffs.length !== 7) throw new Error(`Expected 7 cutoffs, got ${quant.cutoffs.length}`);
    if (Math.abs(quant.cutoffs[0] - 28) > 0.1) throw new Error(`P20 expected ~28, got ${quant.cutoffs[0]}`);
    if (Math.abs(quant.cutoffs[6] - 98.2) > 0.1) throw new Error(`P98 expected ~98.2, got ${quant.cutoffs[6]}`);

    // Test D: getCommitColor with thresholds - eliminates saturation
    const highVolumeVals = [5, 15, 30, 75, 150, 300, 600, 1200, 2500, 5000, 10000, 15000];
    const hvThresholds = api.computeQuantileThresholds(highVolumeVals);

    // 0 ops -> lvl0
    if (api.getCommitColor(0, hvThresholds) !== pal.lvl0) throw new Error('0 steps must return lvl0');
    if (api.getCommitColor(null, hvThresholds) !== pal.lvl0) throw new Error('null steps must return lvl0');

    // Values that previously saturated at > 1000 (lvl4) now map to distinct levels:
    const color500 = api.getCommitColor(500, hvThresholds);
    const color1500 = api.getCommitColor(1500, hvThresholds);
    const color6000 = api.getCommitColor(6000, hvThresholds);
    const color14000 = api.getCommitColor(14000, hvThresholds);

    if (color1500 === color6000 || color6000 === color14000) {
      throw new Error(`Saturation bug: 1500, 6000, 14000 must map to distinct color stops, got ${color1500}, ${color6000}, ${color14000}`);
    }

    // Top volume (> P98) gets lvl8
    if (api.getCommitColor(16000, hvThresholds) !== pal.lvl8) {
      throw new Error(`Expected lvl8 for max volume, got ${api.getCommitColor(16000, hvThresholds)}`);
    }

    // Edge case: Empty thresholds (count 0) must fallback to static thresholds (1 step must NOT be lvl8)
    if (api.getCommitColor(1, emptyRes) !== pal.lvl1) {
      throw new Error(`Empty thresholds bug: 1 step should be lvl1, got ${api.getCommitColor(1, emptyRes)}`);
    }

    // Edge case: Uniform non-zero activity (min === max) must fallback to static thresholds (not collapse to lvl1)
    const uniformRes = api.computeQuantileThresholds([10000, 10000]);
    if (api.getCommitColor(10000, uniformRes) !== pal.lvl8) {
      throw new Error(`Uniform threshold bug: 10000 steps should be lvl8, got ${api.getCommitColor(10000, uniformRes)}`);
    }
    if (api.getCommitColor(20, uniformRes) !== pal.lvl1) {
      throw new Error(`Uniform threshold bug: 20 steps should be lvl1, got ${api.getCommitColor(20, uniformRes)}`);
    }

    // Test E: getCommitColor fallback static 8-level thresholds when thresholds is null
    if (api.getCommitColor(20) !== pal.lvl1) throw new Error('Static fallback <=25 should be lvl1');
    if (api.getCommitColor(8000) !== pal.lvl8) throw new Error('Static fallback >7500 should be lvl8');

    // Test F: formatLocalDateKey returns YYYY-MM-DD in local time and handles edge cases
    const testDate = new Date(2026, 9, 23, 0, 0, 0); // Oct 23, 2026 local
    const key = api.formatLocalDateKey(testDate);
    if (key !== '2026-10-23') {
      throw new Error(`Expected '2026-10-23', got '${key}'`);
    }
    // formatLocalDateKey robustness: timestamps, strings, null, invalid dates
    if (api.formatLocalDateKey(null) !== '') throw new Error('null date should return empty string');
    if (api.formatLocalDateKey(new Date('invalid')) !== '') throw new Error('invalid date should return empty string');
    if (api.formatLocalDateKey('2026-10-23') !== '2026-10-23') throw new Error('valid string date should return YYYY-MM-DD');
    if (!/^\d{4}-\d{2}-\d{2}$/.test(api.formatLocalDateKey(1771785600000))) {
      throw new Error('timestamp number should return valid YYYY-MM-DD string');
    }

    // Test G: updateHeatmapLegend updates #ghScaleSummary and titles
    api.updateHeatmapLegend(hvThresholds, 'ops');
    if (!mockElements.ghScaleSummary.textContent.includes('P50')) {
      throw new Error(`Expected P50 in ghScaleSummary, got: ${mockElements.ghScaleSummary.textContent}`);
    }
    if (!mockElements.ghColorLegend.children[1].title.includes('P20')) {
      throw new Error(`Expected P20 in swatch title, got: ${mockElements.ghColorLegend.children[1].title}`);
    }

    // updateHeatmapLegend on empty activity
    api.updateHeatmapLegend(emptyRes, 'ops');
    if (!mockElements.ghScaleSummary.textContent.includes('No activity')) {
      throw new Error(`Expected 'No activity' for empty thresholds, got: ${mockElements.ghScaleSummary.textContent}`);
    }
    if (!mockElements.ghColorLegend.children[1].title.includes('≤ 25 ops')) {
      throw new Error(`Expected static fallback title for empty thresholds, got: ${mockElements.ghColorLegend.children[1].title}`);
    }

    // updateHeatmapLegend on uniform activity (min === max) shows static ranges, not "10k - 10k ops"
    api.updateHeatmapLegend(uniformRes, 'ops');
    if (mockElements.ghColorLegend.children[2].title.includes('10,000 – 10,000') || mockElements.ghColorLegend.children[2].title.includes('10.0k – 10.0k')) {
      throw new Error(`Uniform swatches should use static fallback ranges, got: ${mockElements.ghColorLegend.children[2].title}`);
    }

    console.log(JSON.stringify({ status: 'ok', levels: Object.keys(pal).length }));
    """

    res = subprocess.run(
        ["node", "-e", node_script], capture_output=True, text=True, cwd=Path.cwd()
    )
    assert res.returncode == 0, f"Node script failed: {res.stderr}\n{res.stdout}"
    data = json.loads(res.stdout.strip().splitlines()[-1])
    assert data["status"] == "ok"
    assert data["levels"] == 9


def test_heatmap_24x7_normalization_toggle():
    """Verifies Task 3 Activity Matrix 24x7 Normalization Toggle:
    - index.html contains #hmAggNormGroup with #hmNormTotal, #hmNormAvg, and #hmNorm30d buttons calling setHourlyAggNormMode(...).
    - script.js defines setHourlyAggNormMode and exposes window.setHourlyAggNormMode.
    - Switching modes in setHeatmapMode('hourly') toggles #hmAggNormGroup visibility.
    - getActiveHourlyMatrix returns correct dataset for 'avg', 'rolling30d', and 'total', with fallback.
    - renderHourlyAggregateGrid and rich hover tooltip display active metric, all-time total, active weekday count, and 30-day volume.
    - Rich hover tooltip restoration on live SSE updates.
    """
    dashboard_dir = (
        Path(__file__).resolve().parent.parent / "src" / "context_monitor" / "dashboard"
    )
    js_file = dashboard_dir / "static" / "script.js"
    html_file = dashboard_dir / "templates" / "index.html"
    js_content = js_file.read_text(encoding="utf-8")
    html_content = html_file.read_text(encoding="utf-8")

    # 1. Static Invariants in index.html and script.js
    assert 'id="hmAggNormGroup"' in html_content
    assert 'id="hmNormTotal"' in html_content
    assert 'id="hmNormAvg"' in html_content
    assert 'id="hmNorm30d"' in html_content
    assert "setHourlyAggNormMode('avg')" in html_content
    assert "setHourlyAggNormMode('rolling30d')" in html_content
    assert "setHourlyAggNormMode('total')" in html_content

    assert "currentHourlyNormMode" in js_content
    assert "setHourlyAggNormMode" in js_content
    assert "window.setHourlyAggNormMode" in js_content
    assert "getActiveHourlyMatrix" in js_content
    assert "formatHourlyAggTooltip" in js_content

    # 2. Node execution for dynamic state, toggle visibility, and rich tooltip tests
    node_script = r"""
    const fs = require('fs');
    const path = require('path');
    const code = fs.readFileSync(path.resolve('src/context_monitor/dashboard/static/script.js'), 'utf8');

    function createMockElement(id) {
      let _html = '';
      const classes = new Set();
      const attrs = {};
      const listeners = {};
      return {
        id: id || '',
        textContent: '',
        value: '',
        title: '',
        style: {},
        className: '',
        children: [],
        appendChild(child) { this.children.push(child); },
        querySelector: () => null,
        querySelectorAll: function(sel) {
          if (sel === '[data-level]') {
            return this.children.filter(c => c.dataset && c.dataset.level);
          }
          return this.children;
        },
        dataset: {},
        setAttribute(k, v) { attrs[k] = String(v); },
        getAttribute(k) { return attrs[k]; },
        addEventListener(evt, fn) {
          if (!listeners[evt]) listeners[evt] = [];
          listeners[evt].push(fn);
        },
        removeEventListener(evt, fn) {
          if (listeners[evt]) listeners[evt] = listeners[evt].filter(f => f !== fn);
        },
        trigger(evt) {
          if (listeners[evt]) listeners[evt].forEach(fn => fn());
        },
        get innerHTML() { return _html; },
        set innerHTML(val) {
          _html = val;
          if (val === '') this.children = [];
        },
        classList: {
          add(...c) { c.forEach(x => classes.add(x)); },
          remove(...c) { c.forEach(x => classes.delete(x)); },
          contains(c) { return classes.has(c); }
        }
      };
    }

    const mockElements = {
      hmAggNormGroup: createMockElement('hmAggNormGroup'),
      hmNormAvg: createMockElement('hmNormAvg'),
      hmNorm30d: createMockElement('hmNorm30d'),
      hmNormTotal: createMockElement('hmNormTotal'),
      hmBtnYear: createMockElement('hmBtnYear'),
      hmBtnQuarter: createMockElement('hmBtnQuarter'),
      hmBtnMonth: createMockElement('hmBtnMonth'),
      hmBtnPast7: createMockElement('hmBtnPast7'),
      hmBtnHourly: createMockElement('hmBtnHourly'),
      ghYearView: createMockElement('ghYearView'),
      ghQuarterView: createMockElement('ghQuarterView'),
      ghMonthView: createMockElement('ghMonthView'),
      ghPast7View: createMockElement('ghPast7View'),
      ghHourlyView: createMockElement('ghHourlyView'),
      ghGrid: createMockElement('ghGrid'),
      ghMonthLabels: createMockElement('ghMonthLabels'),
      ghQuarterGrid: createMockElement('ghQuarterGrid'),
      ghQuarterMonthLabels: createMockElement('ghQuarterMonthLabels'),
      monthHourHeader: createMockElement('monthHourHeader'),
      ghMonthGrid: createMockElement('ghMonthGrid'),
      past7HourHeader: createMockElement('past7HourHeader'),
      ghPast7Grid: createMockElement('ghPast7Grid'),
      hourlyHourHeader: createMockElement('hourlyHourHeader'),
      ghHourlyGrid: createMockElement('ghHourlyGrid'),
      streakCurrent: createMockElement('streakCurrent'),
      streakLongest: createMockElement('streakLongest'),
      activeDaysCount: createMockElement('activeDaysCount'),
      heatmapOpsCount: createMockElement('heatmapOpsCount'),
      ghTooltipText: createMockElement('ghTooltipText'),
      ghScaleSummary: createMockElement('ghScaleSummary'),
      ghColorLegend: createMockElement('ghColorLegend')
    };

    // Pre-populate legend swatches
    for (let i = 0; i <= 8; i++) {
      const sw = createMockElement();
      sw.dataset = { level: `lvl${i}` };
      mockElements.ghColorLegend.appendChild(sw);
    }

    const mockDocument = {
      getElementById: (id) => mockElements[id] || createMockElement(id),
      createElement: (tag) => createMockElement(tag),
      querySelectorAll: () => [],
      addEventListener: () => {}
    };

    const mockWindow = {
      location: { search: '' },
      addEventListener: () => {},
      history: { pushState: () => {} }
    };

    const fn = new Function('window', 'document', 'Chart', 'lucide', `
      ${code}
      return {
        setHourlyAggNormMode,
        getActiveHourlyMatrix,
        formatHourlyAggTooltip,
        setHeatmapMode,
        renderHourlyAggregateGrid,
        renderActiveHeatmapGrid,
        renderHeatmapAllViews,
        getHourlyNormMode: () => currentHourlyNormMode,
        setCachedMatrix: (m) => { cachedActivityMatrix = m; },
        getCachedMatrix: () => cachedActivityMatrix
      };
    `);

    const api = fn(
      mockWindow,
      mockDocument,
      { defaults: { font: {}, elements: {}, plugins: {} }, register: () => {} },
      { createIcons: () => {} }
    );

    // Test A: Default normalization mode is 'avg'
    if (api.getHourlyNormMode() !== 'avg') {
      throw new Error(`Expected default hourly norm mode to be 'avg', got ${api.getHourlyNormMode()}`);
    }

    // Test B: setHeatmapMode toggles #hmAggNormGroup visibility
    api.setHeatmapMode('year');
    if (!mockElements.hmAggNormGroup.classList.contains('hidden') || mockElements.hmAggNormGroup.classList.contains('flex')) {
      throw new Error('Expected hmAggNormGroup to be hidden in year mode');
    }
    api.setHeatmapMode('hourly');
    if (!mockElements.hmAggNormGroup.classList.contains('flex') || mockElements.hmAggNormGroup.classList.contains('hidden')) {
      throw new Error('Expected hmAggNormGroup to be visible (flex) in hourly mode');
    }
    api.setHeatmapMode('quarter');
    if (!mockElements.hmAggNormGroup.classList.contains('hidden') || mockElements.hmAggNormGroup.classList.contains('flex')) {
      throw new Error('Expected hmAggNormGroup to be hidden in quarter mode');
    }

    // Set up mock activity matrix with distinctive numbers for testing
    // Monday (d=0), 14:00 (h=14): total=4950, avg=412.5, 30d=1280, active_days=12
    const mockHourlyTotal = Array.from({ length: 7 }, () => Array(24).fill(0));
    const mockHourlyAvg = Array.from({ length: 7 }, () => Array(24).fill(0));
    const mockHourly30d = Array.from({ length: 7 }, () => Array(24).fill(0));
    const mockActiveCounts = [12, 8, 10, 11, 9, 2, 1];

    mockHourlyTotal[0][14] = 4950;
    mockHourlyAvg[0][14] = 412.5;
    mockHourly30d[0][14] = 1280;

    const mockMatrixData = {
      daily: {},
      streak: { current: 3, longest: 5, total_active_days: 20 },
      hourly_aggregate: mockHourlyTotal,
      hourly_aggregate_avg: mockHourlyAvg,
      hourly_aggregate_30d: mockHourly30d,
      weekday_active_counts: mockActiveCounts
    };
    api.setCachedMatrix(mockMatrixData);

    // Test C: getActiveHourlyMatrix returns corresponding dataset
    api.setHourlyAggNormMode('avg');
    const matAvg = api.getActiveHourlyMatrix(mockMatrixData);
    if (matAvg[0][14] !== 412.5) {
      throw new Error(`Expected avg matrix value 412.5, got ${matAvg[0][14]}`);
    }

    api.setHourlyAggNormMode('rolling30d');
    const mat30d = api.getActiveHourlyMatrix(mockMatrixData);
    if (mat30d[0][14] !== 1280) {
      throw new Error(`Expected rolling30d matrix value 1280, got ${mat30d[0][14]}`);
    }

    api.setHourlyAggNormMode('total');
    const matTotal = api.getActiveHourlyMatrix(mockMatrixData);
    if (matTotal[0][14] !== 4950) {
      throw new Error(`Expected total matrix value 4950, got ${matTotal[0][14]}`);
    }

    // Fallback: if hourly_aggregate_avg is missing, 'avg' mode falls back to hourly_aggregate
    const sparseData = {
      hourly_aggregate: mockHourlyTotal
    };
    api.setHourlyAggNormMode('avg');
    const matFallback = api.getActiveHourlyMatrix(sparseData);
    if (matFallback[0][14] !== 4950) {
      throw new Error(`Expected fallback to hourly_aggregate 4950, got ${matFallback[0][14]}`);
    }

    // Test D: setHourlyAggNormMode updates button styles & handles invalid inputs
    api.setHourlyAggNormMode('rolling30d');
    if (!mockElements.hmNorm30d.className.includes('bg-brand-600') || !mockElements.hmNormAvg.className.includes('text-gray-400')) {
      throw new Error(`Button styles incorrect for rolling30d: 30d="${mockElements.hmNorm30d.className}", avg="${mockElements.hmNormAvg.className}"`);
    }

    api.setHourlyAggNormMode('invalid-mode');
    if (api.getHourlyNormMode() !== 'avg' || !mockElements.hmNormAvg.className.includes('bg-brand-600')) {
      throw new Error('Invalid norm mode should fall back to avg');
    }

    // Test E: renderHourlyAggregateGrid updates legend unit label
    api.setHourlyAggNormMode('avg');
    api.renderHourlyAggregateGrid(mockHourlyAvg);
    if (!mockElements.ghScaleSummary.textContent.includes('avg ops')) {
      throw new Error(`Expected legend to show 'avg ops' in avg mode, got: ${mockElements.ghScaleSummary.textContent}`);
    }

    api.setHourlyAggNormMode('total');
    api.renderHourlyAggregateGrid(mockHourlyTotal);
    if (mockElements.ghScaleSummary.textContent.includes('avg ops') || !mockElements.ghScaleSummary.textContent.includes('ops')) {
      throw new Error(`Expected legend to show 'ops' in total mode, got: ${mockElements.ghScaleSummary.textContent}`);
    }

    // Test F: Rich hover tooltip verification across all 3 modes
    // Mode 1: avg
    api.setHourlyAggNormMode('avg');
    const tipAvg = api.formatHourlyAggTooltip(0, 14, 'Mon', '14:00');
    if (!tipAvg.includes('412.5 avg ops/active Mon') || !tipAvg.includes('4,950 total across 12 Mon') || !tipAvg.includes('1,280 in 30d')) {
      throw new Error(`Avg tooltip format incorrect: ${tipAvg}`);
    }

    // Mode 2: rolling30d
    api.setHourlyAggNormMode('rolling30d');
    const tip30d = api.formatHourlyAggTooltip(0, 14, 'Mon', '14:00');
    if (!tip30d.includes('1,280 ops in 30d') || !tip30d.includes('4,950 total across 12 Mon') || !tip30d.includes('412.5 avg/active Mon')) {
      throw new Error(`30d tooltip format incorrect: ${tip30d}`);
    }

    // Mode 3: total
    api.setHourlyAggNormMode('total');
    const tipTotal = api.formatHourlyAggTooltip(0, 14, 'Mon', '14:00');
    if (!tipTotal.includes('4,950 total ops across 12 Mon') || !tipTotal.includes('412.5 avg/active Mon') || !tipTotal.includes('1,280 in 30d')) {
      throw new Error(`Total tooltip format incorrect: ${tipTotal}`);
    }

    // Test G: Hover cell event triggering & renderHeatmapAllViews tooltip restoration
    api.setHeatmapMode('hourly');
    api.setHourlyAggNormMode('avg');
    api.renderHourlyAggregateGrid(mockHourlyAvg);

    // Cell at Mon 14:00 is in row 0 (children[1] because row label is children[0]), cell 14 is children[1].children[14]
    const monRow = mockElements.ghHourlyGrid.children[0];
    const monCellContainer = monRow.children[1];
    const cell14 = monCellContainer.children[14];
    if (!cell14) {
      throw new Error('Failed to find cell at Mon 14:00 in ghHourlyGrid');
    }

    // Hover over cell
    cell14.trigger('mouseenter');
    if (!mockElements.ghTooltipText.innerHTML.includes('412.5 avg ops/active Mon')) {
      throw new Error(`Hover tooltip not populated: ${mockElements.ghTooltipText.innerHTML}`);
    }

    // Trigger renderHeatmapAllViews (simulating live SSE push while hovering)
    api.renderHeatmapAllViews(mockMatrixData);
    if (!mockElements.ghTooltipText.innerHTML.includes('412.5 avg ops/active Mon')) {
      throw new Error(`Hover restoration failed on SSE update: ${mockElements.ghTooltipText.innerHTML}`);
    }

    // Mouse leave resets tooltip
    cell14.trigger('mouseleave');
    if (!mockElements.ghTooltipText.textContent.includes('Hover over any commit square')) {
      throw new Error(`Mouse leave did not reset tooltip text: ${mockElements.ghTooltipText.textContent}`);
    }

    // Test H: Sparse dataset fallback (when only hourly_aggregate is present)
    api.setCachedMatrix(sparseData);
    api.setHourlyAggNormMode('avg');
    const tipSparse = api.formatHourlyAggTooltip(0, 14, 'Mon', '14:00');
    if (!tipSparse.includes('4,950 operations across all history') || tipSparse.includes('across 0 Mon')) {
      throw new Error(`Sparse dataset tooltip should fall back to all history operations, got: ${tipSparse}`);
    }

    // Test I: Empty array fallback in getActiveHourlyMatrix
    const emptyArrayData = {
      hourly_aggregate: mockHourlyTotal,
      hourly_aggregate_avg: [],
      hourly_aggregate_30d: []
    };
    api.setHourlyAggNormMode('avg');
    const matEmptyAvg = api.getActiveHourlyMatrix(emptyArrayData);
    if (matEmptyAvg[0][14] !== 4950) {
      throw new Error(`Expected empty array to fall back to hourly_aggregate, got ${matEmptyAvg[0][14]}`);
    }
    api.setHourlyAggNormMode('rolling30d');
    const matEmpty30d = api.getActiveHourlyMatrix(emptyArrayData);
    if (matEmpty30d[0][14] !== 4950) {
      throw new Error(`Expected empty array to fall back to hourly_aggregate, got ${matEmpty30d[0][14]}`);
    }

    // Test J: Inferred activeCount when weekday_active_counts is missing
    const dataWithoutActiveCounts = {
      hourly_aggregate: mockHourlyTotal,
      hourly_aggregate_avg: mockHourlyAvg,
      hourly_aggregate_30d: mockHourly30d
    };
    api.setCachedMatrix(dataWithoutActiveCounts);
    api.setHourlyAggNormMode('avg');
    const tipInferred = api.formatHourlyAggTooltip(0, 14, 'Mon', '14:00');
    if (!tipInferred.includes('across 12 Mon') || tipInferred.includes('across 0 Mon')) {
      throw new Error(`Expected active count to be inferred as 12 (4950 / 412.5), got: ${tipInferred}`);
    }
    api.setCachedMatrix(mockMatrixData);

    // Test K: Live mode switch updates hover tooltip immediately
    api.setHourlyAggNormMode('avg');
    cell14.trigger('mouseenter');
    if (!mockElements.ghTooltipText.innerHTML.includes('412.5 avg ops/active Mon')) {
      throw new Error(`Hover tooltip not populated: ${mockElements.ghTooltipText.innerHTML}`);
    }
    api.setHourlyAggNormMode('rolling30d');
    if (!mockElements.ghTooltipText.innerHTML.includes('1,280 ops in 30d')) {
      throw new Error(`Live norm mode change did not update active tooltip: ${mockElements.ghTooltipText.innerHTML}`);
    }
    api.setHourlyAggNormMode('total');
    if (!mockElements.ghTooltipText.innerHTML.includes('4,950 total ops across 12 Mon')) {
      throw new Error(`Live norm mode change did not update active tooltip: ${mockElements.ghTooltipText.innerHTML}`);
    }
    cell14.trigger('mouseleave');

    console.log(JSON.stringify({ status: 'ok', cases: 11 }));
    """

    res = subprocess.run(
        ["node", "-e", node_script], capture_output=True, text=True, cwd=Path.cwd()
    )
    assert res.returncode == 0, f"Node script failed: {res.stderr}\n{res.stdout}"
    data = json.loads(res.stdout.strip().splitlines()[-1])
    assert data["status"] == "ok"
    assert data["cases"] == 11


def test_frontend_debouncing_and_abort_controller():
    """Verifies Task 4 frontend optimizations in script.js:
    - Trailing debounce timer for db_update SSE events
    - AbortController with signal passing for dashboard fetch requests
    - Lazy heatmap mode rendering rather than all 5 grids concurrently
    - Scoped Lucide icon rendering on updated subtrees
    """
    dashboard_dir = (
        Path(__file__).resolve().parent.parent / "src" / "context_monitor" / "dashboard"
    )
    js_file = dashboard_dir / "static" / "script.js"
    js_content = js_file.read_text(encoding="utf-8")

    # 1. Trailing debounce timer for db_update
    assert "dbUpdateDebounceTimer" in js_content, (
        "Expected dbUpdateDebounceTimer in script.js"
    )
    assert "clearTimeout(dbUpdateDebounceTimer)" in js_content
    assert "setTimeout(" in js_content
    assert "2000" in js_content

    # 2. AbortController with signal passing
    assert "dashboardAbortController" in js_content, (
        "Expected dashboardAbortController in script.js"
    )
    assert "new AbortController()" in js_content
    assert "dashboardAbortController.abort()" in js_content
    assert (
        "fetchOpts = signal ? { signal } : {}" in js_content
        or "{ signal }" in js_content
    )
    assert "AbortError" in js_content

    # 3. Lazy heatmap mode rendering
    assert "renderActiveHeatmapGrid" in js_content
    assert "renderActiveHeatmapGrid(data)" in js_content
    heatmap_fn_body = js_content.split("function renderHeatmapAllViews(data) {")[
        1
    ].split("if (activeHeatmapHover)")[0]
    assert "renderYearGrid(daily);" not in heatmap_fn_body
    assert "renderQuarterGrid(daily);" not in heatmap_fn_body
    assert "renderMonthHourlyGrid(" not in heatmap_fn_body
    assert "renderPast7HourlyGrid(" not in heatmap_fn_body
    assert "renderHourlyAggregateGrid(" not in heatmap_fn_body

    # In setHeatmapMode, renderActiveHeatmapGrid is invoked when switching
    set_mode_body = js_content.split("function setHeatmapMode(mode) {")[1].split(
        "function setTimelineRange"
    )[0]
    assert "renderActiveHeatmapGrid" in set_mode_body
    assert "window.setHeatmapMode = setHeatmapMode" in js_content

    # 4. Scoped Lucide icon rendering and modal centering
    assert "lucide.createIcons({ root: tbody })" in js_content
    assert "lucide.createIcons({ root: modal })" in js_content
    assert "lucide.createIcons({ root: treeEl })" in js_content
    assert "lucide.createIcons({ root: container })" in js_content
    assert "modal.classList.add('flex')" in js_content


def test_frontend_lazy_heatmap_and_abort_execution():
    """Deeply verifies lazy heatmap rendering, SSE debouncing, and AbortController request cancellation via Node execution."""
    node_script = """
    const fs = require('fs');
    const code = fs.readFileSync('src/context_monitor/dashboard/static/script.js', 'utf8');

    const calls = {
      year: 0,
      quarter: 0,
      month: 0,
      past7: 0,
      hourly: 0
    };

    const mockElements = {
      streakCurrent: { textContent: '' },
      streakLongest: { textContent: '' },
      activeDaysCount: { textContent: '' },
      heatmapOpsCount: { textContent: '' },
      ghYearView: { className: '' },
      ghQuarterView: { className: '' },
      ghMonthView: { className: '' },
      ghPast7View: { className: '' },
      ghHourlyView: { className: '' },
      hmBtnYear: { className: '' },
      hmBtnQuarter: { className: '' },
      hmBtnMonth: { className: '' },
      hmBtnPast7: { className: '' },
      hmBtnHourly: { className: '' },
      ghTooltipText: { innerHTML: '', textContent: '' },
      sessionModal: { classList: { add: () => {}, remove: () => {} } }
    };

    const mockDocument = {
      getElementById: (id) => mockElements[id] || { textContent: '', className: '', style: {}, addEventListener: () => {}, classList: { add: () => {}, remove: () => {} } },
      querySelectorAll: () => [],
      addEventListener: () => {}
    };

    const mockWindow = {
      location: { search: '' },
      addEventListener: () => {},
      history: { pushState: () => {} }
    };

    let fetchCount = 0;
    let fetchSignals = [];
    let shouldRejectWithAbort = false;

    const mockFetch = (url, opts) => {
      fetchSignals.push(opts ? opts.signal : null);
      fetchCount++;
      if (shouldRejectWithAbort) {
        const err = new Error('The operation was aborted');
        err.name = 'AbortError';
        return Promise.reject(err);
      }
      return Promise.resolve({
        json: () => Promise.resolve({
          models: [],
          categories: {},
          phases: {},
          daily: {},
          streak: { current: 1, longest: 1, total_active_days: 1 }
        })
      });
    };

    const sseListeners = {};
    class MockEventSource {
      constructor(url) { this.url = url; }
      addEventListener(evt, cb) { sseListeners[evt] = cb; }
      close() {}
    }
    global.EventSource = MockEventSource;

    const fn = new Function('window', 'document', 'Chart', 'lucide', 'calls', 'fetch', `
      ${code.replace('function renderYearGrid(', 'function renderYearGrid(...args) { calls.year++; return; }; function _orig_renderYearGrid(')
            .replace('function renderQuarterGrid(', 'function renderQuarterGrid(...args) { calls.quarter++; return; }; function _orig_renderQuarterGrid(')
            .replace('function renderMonthHourlyGrid(', 'function renderMonthHourlyGrid(...args) { calls.month++; return; }; function _orig_renderMonthHourlyGrid(')
            .replace('function renderPast7HourlyGrid(', 'function renderPast7HourlyGrid(...args) { calls.past7++; return; }; function _orig_renderPast7HourlyGrid(')
            .replace('function renderHourlyAggregateGrid(', 'function renderHourlyAggregateGrid(...args) { calls.hourly++; return; }; function _orig_renderHourlyAggregateGrid(')}
      return {
        renderHeatmapAllViews,
        setHeatmapMode,
        fetchDashboardData,
        initLiveSyncSSE,
        getMode: () => currentHeatmapMode,
        getAbortController: () => dashboardAbortController
      };
    `);

    const api = fn(
      mockWindow,
      mockDocument,
      { defaults: { font: {}, elements: {}, plugins: {} }, register: () => {} },
      { createIcons: () => {} },
      calls,
      mockFetch
    );

    const dummyData = {
      daily: { '2026-10-14': { steps: 10, tokens: 500, sessions: 1 } },
      streak: { current: 5, longest: 10, total_active_days: 20 },
      past_30_days_hourly: {},
      past_7_days_hourly: {},
      hourly_aggregate: []
    };

    async function testSuite() {
      // 1. Initial refresh with default mode ('year') -> Only year grid rendered
      api.renderHeatmapAllViews(dummyData);
      if (calls.year !== 1 || calls.quarter !== 0 || calls.month !== 0 || calls.past7 !== 0 || calls.hourly !== 0) {
        throw new Error(`Expected only year grid rendered once, got ${JSON.stringify(calls)}`);
      }

      // 2. Switch to 'month' -> renders month grid on demand
      api.setHeatmapMode('month');
      if (calls.month !== 1) {
        throw new Error(`Expected month grid rendered on switch, got ${JSON.stringify(calls)}`);
      }

      // 3. Switch to 'quarter' -> renders quarter grid on demand
      api.setHeatmapMode('quarter');
      if (calls.quarter !== 1) {
        throw new Error(`Expected quarter grid rendered on switch, got ${JSON.stringify(calls)}`);
      }

      // 4. Switch to 'past7hourly' -> renders past7 grid on demand
      api.setHeatmapMode('past7hourly');
      if (calls.past7 !== 1) {
        throw new Error(`Expected past7 grid rendered on switch, got ${JSON.stringify(calls)}`);
      }

      // 5. Switch to 'hourly' -> renders hourly grid on demand
      api.setHeatmapMode('hourly');
      if (calls.hourly !== 1) {
        throw new Error(`Expected hourly grid rendered on switch, got ${JSON.stringify(calls)}`);
      }

      // 6. Data refresh while in 'hourly' mode -> only hourly grid refreshed
      api.renderHeatmapAllViews(dummyData);
      if (calls.hourly !== 2 || calls.year !== 1) {
        throw new Error(`Expected only active hourly grid refreshed, got ${JSON.stringify(calls)}`);
      }

      // 7. Test in-flight cancellation via AbortController
      api.fetchDashboardData();
      const ctrl1 = api.getAbortController();
      if (!ctrl1) throw new Error('AbortController should be initialized on fetchDashboardData');
      if (ctrl1.signal.aborted) throw new Error('Initial signal should not be aborted');

      // Trigger second request while first is in-flight
      api.fetchDashboardData();
      const ctrl2 = api.getAbortController();
      if (!ctrl1.signal.aborted) throw new Error('First controller should be aborted by second fetch');
      if (ctrl2.signal.aborted) throw new Error('Second controller should remain active');
      if (fetchSignals.length === 0 || !fetchSignals[0]) throw new Error('Signal was not passed to fetch');

      // 8. Test SSE db_update debouncing: rapid burst collapses into a single trailing fetch
      api.initLiveSyncSSE();
      if (!sseListeners['db_update']) throw new Error('db_update SSE listener was not registered');

      const beforeBurstFetches = fetchCount;
      for (let i = 0; i < 5; i++) {
        sseListeners['db_update']({ data: JSON.stringify({ quota: { buckets: {} } }) });
        await new Promise(r => setTimeout(r, 10));
      }

      // Ensure fetch has NOT fired before the 2000ms trailing timer elapses
      if (fetchCount !== beforeBurstFetches) {
        throw new Error(`Debounce failed: fetch occurred early (${fetchCount - beforeBurstFetches} calls during burst)`);
      }

      // Advance past trailing timer
      await new Promise(r => setTimeout(r, 2050));

      // Exactly 4 Tier 1 fetches for the single collapsed SSE refresh (no Tier 2 anchors intersecting)
      if (fetchCount !== beforeBurstFetches + 4) {
        throw new Error(`Expected exactly 4 Tier 1 fetches after debounce window, got ${fetchCount - beforeBurstFetches}`);
      }

      // 9. Test AbortError rejection handling: should not throw unhandled rejection
      shouldRejectWithAbort = true;
      await api.fetchDashboardData();

      console.log(JSON.stringify({
        status: 'ok',
        calls,
        signalsCaptured: fetchSignals.length,
        debounceVerified: true
      }));
    }

    testSuite().catch(err => {
      console.error(err);
      process.exit(1);
    });
    """

    res = subprocess.run(
        ["node", "-e", node_script], capture_output=True, text=True, cwd=Path.cwd()
    )
    assert res.returncode == 0, f"Node script failed: {res.stderr}"
    json_line = [
        line for line in res.stdout.strip().splitlines() if line.startswith("{")
    ][-1]
    data = json.loads(json_line)
    assert data["status"] == "ok"
    assert data["calls"]["year"] == 1
    # 2 from switch+refresh in steps 5-6, +1 from step 7's initial progressive /api/activity-matrix render;
    # step 8's SSE refresh skips Tier 2 /api/activity-matrix so it stays 3.
    assert data["calls"]["hourly"] == 3
    assert data["signalsCaptured"] > 0
    assert data.get("debounceVerified") is True


def test_frontend_swarm_view_and_campaign_cost_elements():
    """Verifies Task 4 frontend elements in index.html and script.js:
    - HTML: #btnSwarmList and #btnSwarmTree buttons with onclick handlers
    - Script: window.setSwarmLayoutMode toggle functionality
    - Script: Scaled indentation in filterConversations for nested subagents
    - Script: Project cost top cost drivers table with +subagent badge and dual tooltips
    - Script: Inspect session modal with dual Local / Fleet tokens & steps
    - Script: Swarm modal with list view (mini context bars, quota %, compactions, inspect button) and tree view
    """
    dashboard_dir = (
        Path(__file__).resolve().parent.parent / "src" / "context_monitor" / "dashboard"
    )
    html_file = dashboard_dir / "templates" / "index.html"
    js_file = dashboard_dir / "static" / "script.js"

    html_content = html_file.read_text(encoding="utf-8")
    js_content = js_file.read_text(encoding="utf-8")

    # 1. HTML assertions
    assert 'id="btnSwarmList"' in html_content
    assert 'id="btnSwarmTree"' in html_content
    assert "window.setSwarmLayoutMode('list')" in html_content
    assert "window.setSwarmLayoutMode('tree')" in html_content
    assert 'id="sessionViewSwarm"' in html_content
    assert 'id="modalSwarmSummary"' in html_content
    assert 'id="modalSwarmTree"' in html_content

    # 2. Static script.js assertions
    assert "let currentSwarmLayoutMode = 'list';" in js_content
    assert "window.setSwarmLayoutMode = setSwarmLayoutMode;" in js_content
    assert "function setSwarmLayoutMode(mode)" in js_content
    assert (
        "const padClass = depth === 1 ? 'pl-8' : depth === 2 ? 'pl-12' : 'pl-16';"
        in js_content
    )
    assert "+${s.subagent_count}" in js_content
    assert "Local: $" in js_content
    assert "Fleet: $" in js_content
    assert (
        "${formatTokens(tokVal)} / ${formatTokens(data.fleet_summary.total_tokens)} fleet"
        in js_content
    )
    assert (
        "${stepVal.toLocaleString()} / ${data.fleet_summary.total_steps.toLocaleString()} fleet"
        in js_content
    )
    assert "fleet_nodes" in js_content
    assert "context_pct" in js_content
    assert "weekly_quota_pct" in js_content
    assert "Inspect ➔" in js_content

    # 3. Dynamic Node.js DOM verification
    node_script = """
    const fs = require('fs');
    const code = fs.readFileSync('src/context_monitor/dashboard/static/script.js', 'utf8');

    // Minimal DOM stub
    function createMockElement() {
      let _html = '';
      return {
        className: '',
        textContent: '',
        get innerHTML() { return _html; },
        set innerHTML(val) {
          _html = val;
          if (val === '') this.children = [];
        },
        style: {},
        children: [],
        appendChild(child) { this.children.push(child); },
        classList: {
          add(cls) { if (!this.className.includes(cls)) this.className += ' ' + cls; },
          remove(cls) { this.className = this.className.replace(cls, '').trim(); }
        }
      };
    }

    const mockElements = {
      btnSwarmList: createMockElement(),
      btnSwarmTree: createMockElement(),
      modalSwarmSummary: createMockElement(),
      modalSwarmBadge: createMockElement(),
      modalSwarmTree: createMockElement(),
      kpiDateRange: createMockElement(),
      topCostDriversBody: createMockElement(),
      topCostDriversSub: createMockElement(),
      topCostScopeBadge: createMockElement(),
      topCostCountBadge: createMockElement(),
      modalTokens: createMockElement(),
      modalTokensSub: createMockElement(),
      modalSteps: createMockElement(),
      modalStepsSub: createMockElement()
    };

    const mockDocument = {
      getElementById: (id) => mockElements[id] || createMockElement(),
      createElement: (tag) => createMockElement(),
      querySelectorAll: () => [],
      addEventListener: () => {}
    };

    const mockWindow = {
      location: { search: '' },
      addEventListener: () => {},
      history: { pushState: () => {} }
    };

    const fn = new Function('window', 'document', 'Chart', 'lucide', `
      ${code}
      return {
        setSwarmLayoutMode,
        renderSwarmView,
        renderKPIs,
        renderProjectCostSection,
        getSwarmLayoutMode: () => currentSwarmLayoutMode,
        setSessionData: (d) => { currentSessionData = d; }
      };
    `);

    const api = fn(
      mockWindow,
      mockDocument,
      { defaults: { font: {}, elements: {}, plugins: {} }, register: () => {} },
      { createIcons: () => {} }
    );

    // Test 1: Layout mode switching
    if (api.getSwarmLayoutMode() !== 'list') throw new Error('Default mode should be list');
    api.setSwarmLayoutMode('tree');
    if (api.getSwarmLayoutMode() !== 'tree') throw new Error('Mode should be tree after setSwarmLayoutMode');
    if (!mockElements.btnSwarmTree.className.includes('bg-brand-600')) throw new Error('Tree button should have active style');
    api.setSwarmLayoutMode('list');
    if (api.getSwarmLayoutMode() !== 'list') throw new Error('Mode should be list after setSwarmLayoutMode');
    if (!mockElements.btnSwarmList.className.includes('bg-brand-600')) throw new Error('List button should have active style');

    // Test 2: Hero KPI Campaign breakdown and zero-subagents reset
    api.renderKPIs({ root_convs: 12, subagent_convs: 4, total_conversations: 16 });
    if (!mockElements.kpiDateRange.textContent.includes('12 campaigns · 4 sub-agents')) {
      throw new Error(`Expected campaign breakdown in kpiDateRange, got: ${mockElements.kpiDateRange.textContent}`);
    }
    api.renderKPIs({ root_convs: 10, subagent_convs: 0, total_conversations: 10 });
    if (mockElements.kpiDateRange.textContent.includes('sub-agents')) {
      throw new Error(`Expected kpiDateRange to reset when subagent_convs=0, got: ${mockElements.kpiDateRange.textContent}`);
    }

    // Test 3: Top Cost Drivers row rendering with +subagent badge
    api.renderProjectCostSection({
      top_sessions: [
        { id: 'c1', title: 'Main Campaign', project: 'test', model_name: 'Gemini Pro', billed_cost: 15.00, local_cost: 5.00, subagent_count: 2, total_tokens: 30000 },
        { id: 'c2', title: 'Solo Task', project: 'test', model_name: 'Flash', billed_cost: 2.00, local_cost: 2.00, subagent_count: 0, total_tokens: 5000 }
      ]
    }, 'all');

    const rows = mockElements.topCostDriversBody.children;
    if (rows.length !== 2) throw new Error(`Expected 2 rows, got ${rows.length}`);
    if (!rows[0].innerHTML.includes('+2')) throw new Error('First row should have +2 subagent badge');
    if (rows[1].innerHTML.includes('+')) throw new Error('Second row should not have subagent badge');
    if (!rows[0].innerHTML.includes('Local: $5.00 · Fleet: $15.00')) throw new Error('First row should have dual Local/Fleet tooltip');

    // Test 4: Swarm List View Rendering and NaN Resilience
    const swarmData = {
      conversation: { id: 'root', title: 'Root Coordinator', billed_cost: 5.00, total_tokens: 10000, total_steps: 10 },
      fleet_summary: { subagent_count: 1, total_cost: 15.00, total_tokens: 30000, total_steps: 25 },
      fleet_nodes: [
        { id: 'sub-1', title: 'Worker Agent', role: 'Worker', model_name: 'Gemini Flash', cost: 10.00, tokens: 20000, steps: 15, context_pct: 65, weekly_quota_pct: 1.48, is_current: false },
        { id: 'root', title: 'Root Coordinator', role: 'Root Coordinator', model_name: 'Gemini Pro', cost: 5.00, tokens: 10000, steps: 10, context_pct: NaN, weekly_quota_pct: NaN, is_current: true }
      ]
    };
    api.setSessionData(swarmData);
    api.setSwarmLayoutMode('list');
    api.renderSwarmView(swarmData);

    const swarmListCards = mockElements.modalSwarmTree.children;
    if (swarmListCards.length !== 2) throw new Error(`Expected 2 cards in swarm list view, got ${swarmListCards.length}`);
    if (!swarmListCards[0].innerHTML.includes('#1')) throw new Error('First card should have rank #1');
    if (!swarmListCards[0].innerHTML.includes('$10.00')) throw new Error('First card should show highest cost ($10.00)');
    if (!swarmListCards[0].innerHTML.includes('(1.48% wk)')) throw new Error('First card should show weekly quota pct');
    if (!swarmListCards[0].innerHTML.includes('Inspect ➔')) throw new Error('Non-current card should have Inspect button');
    if (swarmListCards[1].innerHTML.includes('Inspect ➔')) throw new Error('Current card should not have Inspect button');
    if (swarmListCards[1].innerHTML.includes('NaN')) throw new Error('Second card should not render NaN for quota or context');

    console.log(JSON.stringify({ status: 'ok', tested: ['layoutMode', 'kpiHero', 'costDrivers', 'swarmList'] }));
    """

    res = subprocess.run(
        ["node", "-e", node_script], capture_output=True, text=True, cwd=Path.cwd()
    )
    assert res.returncode == 0, f"Node script failed: {res.stderr}"
    json_line = [
        line for line in res.stdout.strip().splitlines() if line.startswith("{")
    ][-1]
    data = json.loads(json_line)
    assert data["status"] == "ok"
    assert len(data["tested"]) == 4


def test_query_conversations_list_sorting_and_updated_at(tmp_path: Path):
    """Verifies query_conversations_list sorts by COALESCE(updated_at, created_at) DESC and returns updated_at."""
    db_file = tmp_path / "test_sort.db"
    init_db(db_file)
    with get_db_connection(db_file) as conn:
        # Conv 1: older created_at, but updated recently (active session)
        conn.execute(
            """
            INSERT INTO conversations (id, title, created_at, updated_at, total_steps, total_tokens)
            VALUES ('c_older_active', 'Older Active', '2026-10-19T10:00:00Z', '2026-10-20T12:00:00Z', 10, 100)
            """
        )
        # Conv 2: newer created_at, but updated earlier
        conn.execute(
            """
            INSERT INTO conversations (id, title, created_at, updated_at, total_steps, total_tokens)
            VALUES ('c_newer_idle', 'Newer Idle', '2026-10-20T09:00:00Z', '2026-10-20T09:30:00Z', 5, 50)
            """
        )
        conn.commit()

        convs = api_routes.query_conversations_list(conn, view_mode="hierarchy")
        assert len(convs) == 2
        assert convs[0]["id"] == "c_older_active", (
            f"Expected active conversation at index 0, got {convs[0]['id']}"
        )
        assert convs[1]["id"] == "c_newer_idle"
        assert "updated_at" in convs[0]
        assert "created_at" in convs[0]


def test_query_summary_force_multiplier(tmp_path: Path):
    """Verifies Force Multiplier calculation, fallbacks, and project scoping in query_summary_data."""
    db_file = tmp_path / "test_force_multiplier.db"
    init_db(db_file)
    with get_db_connection(db_file) as conn:
        # Case 1: Standard calculation
        # active_pairing_seconds = 1800 (0.5h)
        # active_agent_seconds = 900.0 (0.25h)
        # tools: 20 view_file (20*30=600s), 40 run_command (40*45=1800s), 10 write_to_file (10*120=1200s) -> saved_seconds = 3600 (1.0h)
        # force_multiplier = (1800 + 900 + 3600) / 1800 = 6300 / 1800 = 3.5
        conn.execute(
            """
            INSERT INTO conversations (id, title, project, active_pairing_seconds, active_agent_seconds, total_steps, total_tokens)
            VALUES ('conv_proj1', 'Task 1', 'project-a', 1800.0, 900.0, 70, 5000)
            """
        )
        for i in range(20):
            conn.execute(
                "INSERT INTO tool_executions (conversation_id, step_index, tool_name) VALUES ('conv_proj1', ?, 'view_file')",
                (i,),
            )
        for i in range(40):
            conn.execute(
                "INSERT INTO tool_executions (conversation_id, step_index, tool_name) VALUES ('conv_proj1', ?, 'run_command')",
                (20 + i,),
            )
        for i in range(10):
            conn.execute(
                "INSERT INTO tool_executions (conversation_id, step_index, tool_name) VALUES ('conv_proj1', ?, 'write_to_file')",
                (60 + i,),
            )
        conn.commit()

        # Query summary without project filter
        summary = api_routes.query_summary_data(conn)
        assert summary["saved_seconds"] == 3600
        assert summary["saved_hours"] == 1
        assert summary["force_multiplier"] == 3.5
        assert summary["effective_output_hours"] == 1.8

        # Query summary for project-a
        summary_a = api_routes.query_summary_data(conn, project="project-a")
        assert summary_a["saved_seconds"] == 3600
        assert summary_a["force_multiplier"] == 3.5
        assert summary_a["effective_output_hours"] == 1.8

        # Query summary for an empty project
        summary_empty = api_routes.query_summary_data(conn, project="empty-project")
        assert summary_empty["saved_seconds"] == 0
        assert summary_empty["saved_hours"] == 0
        assert summary_empty["force_multiplier"] == 1.0
        assert summary_empty["effective_output_hours"] == 0.0

        # Case 2: Zero pairing and zero agent seconds guard
        conn.execute(
            """
            INSERT INTO conversations (id, title, project, active_pairing_seconds, active_agent_seconds, total_steps, total_tokens)
            VALUES ('conv_zero', 'Zero Seconds', 'project-zero', 0.0, 0.0, 10, 500)
            """
        )
        conn.execute(
            "INSERT INTO tool_executions (conversation_id, step_index, tool_name) VALUES ('conv_zero', 1, 'write_to_file')"
        )
        conn.commit()

        summary_zero = api_routes.query_summary_data(conn, project="project-zero")
        assert summary_zero["saved_seconds"] == 120
        # baseline is 0, so fallback must be 1.0 (no division by zero)
        assert summary_zero["force_multiplier"] == 1.0
        assert summary_zero["effective_output_hours"] == 0.0

        # Case 3: Fallback when active_pairing_seconds == 0 but active_agent_seconds > 0
        # active_agent_seconds = 1800, saved_seconds = 3600 (30 edits * 120)
        conn.execute(
            """
            INSERT INTO conversations (id, title, project, active_pairing_seconds, active_agent_seconds, total_steps, total_tokens)
            VALUES ('conv_agent_only', 'Agent Work Only', 'project-agent', 0.0, 1800.0, 30, 2000)
            """
        )
        for i in range(30):
            conn.execute(
                "INSERT INTO tool_executions (conversation_id, step_index, tool_name) VALUES ('conv_agent_only', ?, 'replace_file_content')",
                (i,),
            )
        conn.commit()

        summary_agent = api_routes.query_summary_data(conn, project="project-agent")
        assert summary_agent["saved_seconds"] == 3600
        # (1800 + 3600) / 1800 = 3.0
        assert summary_agent["force_multiplier"] == 3.0
        assert summary_agent["effective_output_hours"] == 1.5

        # Case 4: Unassigned project scoping
        conn.execute(
            """
            INSERT INTO conversations (id, title, project, active_pairing_seconds, active_agent_seconds, total_steps, total_tokens)
            VALUES ('conv_unassigned', 'Unassigned Conv', NULL, 1200.0, 600.0, 15, 1000)
            """
        )
        for i in range(10):
            conn.execute(
                "INSERT INTO tool_executions (conversation_id, step_index, tool_name) VALUES ('conv_unassigned', ?, 'run_command')",
                (i,),
            )
        conn.commit()

        summary_unassigned = api_routes.query_summary_data(conn, project="(unassigned)")
        # 10 run_command * 45s = 450s
        assert summary_unassigned["saved_seconds"] == 450
        # (1200 + 600 + 450) / 1200 = 2250 / 1200 = 1.875 -> round to 1.9
        assert summary_unassigned["force_multiplier"] == 1.9
        assert summary_unassigned["effective_output_hours"] == 0.6

        # Case 5: Negative duration values sanitized to 0
        conn.execute(
            """
            INSERT INTO conversations (id, title, project, active_pairing_seconds, active_agent_seconds, total_steps, total_tokens)
            VALUES ('conv_neg_test', 'Neg Conv', 'project-neg', -100.0, -50.0, 5, 200)
            """
        )
        conn.commit()
        summary_neg = api_routes.query_summary_data(conn, project="project-neg")
        assert summary_neg["total_pairing_work"] == 0
        assert summary_neg["total_agent_work"] == 0
        assert summary_neg["force_multiplier"] == 1.0
        assert summary_neg["effective_output_hours"] == 0.0


def test_query_summary_force_multiplier_renamed_tools(tmp_path: Path):
    """Verifies query_summary_data counts read_file, write_file, and edit_file for saved time and re_read_rate."""
    db_file = tmp_path / "test_force_multiplier_renamed.db"
    init_db(db_file)
    with get_db_connection(db_file) as conn:
        # Renamed-only project:
        # 20 read_file (600s), 40 run_command (1800s), 5 write_file (600s), 5 edit_file (600s) -> 3600s
        conn.execute(
            """
            INSERT INTO conversations (
                id, title, project, active_pairing_seconds, active_agent_seconds,
                redundant_file_reads, total_steps, total_tokens
            )
            VALUES ('conv_renamed', 'Renamed Tools', 'project-renamed', 1800.0, 900.0, 5, 70, 5000)
            """
        )
        rows = (
            [("conv_renamed", i, "read_file") for i in range(20)]
            + [("conv_renamed", 20 + i, "run_command") for i in range(40)]
            + [("conv_renamed", 60 + i, "write_file") for i in range(5)]
            + [("conv_renamed", 65 + i, "edit_file") for i in range(5)]
        )
        conn.executemany(
            "INSERT INTO tool_executions (conversation_id, step_index, tool_name) VALUES (?, ?, ?)",
            rows,
        )

        # Mixed legacy + renamed project:
        # 2 view_file + 2 read_file + 1 grep_search = 5 reads (150s)
        # 2 run_command = 2 cmds (90s)
        # 1 write_to_file + 1 write_file + 1 replace_file_content + 1 edit_file = 4 edits (480s)
        # saved_seconds = 720s, total_views = 4 (view_file + read_file), redundant_file_reads = 1 -> re_read_rate = 25.0
        conn.execute(
            """
            INSERT INTO conversations (
                id, title, project, active_pairing_seconds, active_agent_seconds,
                redundant_file_reads, total_steps, total_tokens
            )
            VALUES ('conv_mixed', 'Mixed Tools', 'project-mixed', 1800.0, 0.0, 1, 11, 2000)
            """
        )
        mixed_tools = [
            "view_file",
            "view_file",
            "read_file",
            "read_file",
            "grep_search",
            "run_command",
            "run_command",
            "write_to_file",
            "write_file",
            "replace_file_content",
            "edit_file",
        ]
        conn.executemany(
            "INSERT INTO tool_executions (conversation_id, step_index, tool_name) VALUES (?, ?, ?)",
            [("conv_mixed", i, t) for i, t in enumerate(mixed_tools)],
        )
        conn.commit()

        summary_renamed = api_routes.query_summary_data(conn, project="project-renamed")
        assert summary_renamed["saved_reads"] == 20
        assert summary_renamed["saved_cmds"] == 40
        assert summary_renamed["saved_edits"] == 10
        assert summary_renamed["saved_seconds"] == 3600
        assert summary_renamed["saved_hours"] == 1
        assert summary_renamed["force_multiplier"] == 3.5
        assert summary_renamed["effective_output_hours"] == 1.8
        assert summary_renamed["re_read_rate"] == 25.0

        summary_mixed = api_routes.query_summary_data(conn, project="project-mixed")
        assert summary_mixed["saved_reads"] == 5
        assert summary_mixed["saved_cmds"] == 2
        assert summary_mixed["saved_edits"] == 4
        assert summary_mixed["saved_seconds"] == 720
        assert summary_mixed["saved_hours"] == 0
        assert summary_mixed["force_multiplier"] == 1.4
        assert summary_mixed["effective_output_hours"] == 0.7
        assert summary_mixed["re_read_rate"] == 25.0

        summary_all = api_routes.query_summary_data(conn)
        assert summary_all["saved_reads"] == 25
        assert summary_all["saved_cmds"] == 42
        assert summary_all["saved_edits"] == 14
        assert summary_all["saved_seconds"] == 4320
        assert summary_all["saved_hours"] == 1
        assert summary_all["re_read_rate"] == 25.0


def test_query_hot_files_renamed_tools(tmp_path: Path):
    """Verifies query_hot_files_data counts read_file, write_file, and edit_file with project filtering."""
    db_file = tmp_path / "test_hot_files_renamed.db"
    init_db(db_file)
    with get_db_connection(db_file) as conn:
        conn.execute(
            "INSERT INTO conversations (id, title, project, total_steps, total_tokens) VALUES ('c1', 'A', 'project-a', 4, 1000)"
        )
        conn.execute(
            "INSERT INTO conversations (id, title, project, total_steps, total_tokens) VALUES ('c2', 'B', 'project-b', 1, 500)"
        )
        conn.executemany(
            "INSERT INTO tool_executions (conversation_id, step_index, tool_name, target_path) VALUES (?, ?, ?, ?)",
            [
                ("c1", 1, "read_file", "/repo/app.py"),
                ("c1", 2, "read_file", "/repo/app.py"),
                ("c1", 3, "edit_file", "/repo/app.py"),
                ("c1", 4, "write_file", "/repo/Makefile"),
                ("c2", 1, "read_file", "/other/readme.md"),
            ],
        )
        conn.commit()

        hot_a = api_routes.query_hot_files_data(conn, project="project-a")
        by_path_a = {h["path"]: h for h in hot_a}
        assert set(by_path_a) == {"/repo/app.py", "/repo/Makefile"}

        app_entry = by_path_a["/repo/app.py"]
        assert app_entry["views"] == 2
        assert app_entry["edits"] == 1
        assert app_entry["touches"] == 3
        assert app_entry["is_dir"] is False
        assert app_entry["type"] == ".py"

        makefile_entry = by_path_a["/repo/Makefile"]
        assert makefile_entry["views"] == 0
        assert makefile_entry["edits"] == 1
        assert makefile_entry["touches"] == 1
        assert makefile_entry["is_dir"] is False
        assert makefile_entry["type"] == "file"

        hot_all = api_routes.query_hot_files_data(conn)
        assert {h["path"] for h in hot_all} == {
            "/repo/app.py",
            "/repo/Makefile",
            "/other/readme.md",
        }


def test_dashboard_force_multiplier_frontend_rendering():
    """Verifies Force Multiplier widget DOM rendering in script.js via Node.js:
    - Standard case: updates value (e.g. 3.5x), subtext (~3.5h output / 1h 0m), and title tooltip
    - Empty/zero case: falls back to 1x, 'Effective output', and +0.0x speed-up
    - Agent-only case: falls back to agent work when pairingWork is 0
    """
    node_script = """
    const fs = require('fs');
    const code = fs.readFileSync('src/context_monitor/dashboard/static/script.js', 'utf8');

    function createMockElement() {
      let _html = '';
      return {
        className: '',
        textContent: '',
        title: '',
        style: {},
        children: [],
        appendChild(child) { this.children.push(child); },
        get innerHTML() { return _html; },
        set innerHTML(val) {
          _html = val;
          if (val === '') this.children = [];
        },
        classList: { add() {}, remove() {} }
      };
    }

    const mockElements = {
      kpiTokens: createMockElement(),
      kpiChars: createMockElement(),
      kpiConvs: createMockElement(),
      kpiDateRange: createMockElement(),
      kpiSteps: createMockElement(),
      kpiAvgSteps: createMockElement(),
      kpiTools: createMockElement(),
      kpiDuration: createMockElement(),
      kpiPairingSub: createMockElement(),
      cardActiveTime: createMockElement(),
      kpiCost: createMockElement(),
      kpiBilledTokens: createMockElement(),
      kpiAutonomy: createMockElement(),
      kpiAutonomySub: createMockElement(),
      cardAutonomy: createMockElement(),
      kpiThinking: createMockElement(),
      cardThinking: createMockElement(),
      kpiCodeLines: createMockElement(),
      kpiCodeSub: createMockElement(),
      cardCodeLines: createMockElement(),
      kpiTimeSaved: createMockElement(),
      cardTimeSaved: createMockElement(),
      kpiForceMultiplier: createMockElement(),
      kpiForceMultiplierSub: createMockElement(),
      cardForceMultiplier: createMockElement(),
      diagReReadRate: createMockElement(),
      diagReReadBar: createMockElement(),
      diagReReadCount: createMockElement(),
      diagReReadWaste: createMockElement(),
      cardDiagReRead: createMockElement(),
      diagResilienceRate: createMockElement(),
      diagResilienceBar: createMockElement(),
      diagFailedCalls: createMockElement(),
      cardDiagResilience: createMockElement(),
      convSearch: createMockElement(),
      convTableBody: createMockElement(),
      modalDuration: createMockElement(),
      modalWallSpan: createMockElement(),
      modalTitle: createMockElement(),
      modalSub: createMockElement(),
      modalModel: createMockElement(),
      modalTokens: createMockElement(),
      modalSteps: createMockElement(),
    };
    mockElements.convSearch.value = '';

    const mockDocument = {
      getElementById: (id) => mockElements[id] || createMockElement(),
      createElement: () => createMockElement(),
      querySelectorAll: () => [],
      addEventListener: () => {}
    };

    const mockFetch = async () => ({
      json: async () => ({
        conversation: { id: 'root-c', title: 'Root Session', active_agent_seconds: 300, active_pairing_seconds: 120, duration_seconds: 600 },
        steps: [{ model_name: 'Gemini 3.8 Flash' }],
        fleet_summary: { total_agent_seconds: 450, total_pairing_seconds: 120 }
      })
    });
    global.fetch = mockFetch;

    const mockWindow = {
      location: { search: '' },
      addEventListener: () => {},
      history: { pushState: () => {} },
      fetch: mockFetch
    };

    const fn = new Function('window', 'document', 'Chart', 'lucide', `
      ${code}
      return {
        renderKPIs,
        renderConversations,
        inspectSession,
        setExpandedConvs: (s) => { expandedConvs = s; },
        setConvViewMode: (m) => { currentConvViewMode = m; }
      };
    `);

    const api = fn(
      mockWindow,
      mockDocument,
      { defaults: { font: {}, elements: {}, plugins: {} }, register: () => {} },
      { createIcons: () => {} }
    );

    (async () => {
      // Case 1: Standard case
      api.renderKPIs({
        force_multiplier: 3.5,
        total_pairing_work: 3600,
        total_agent_work: 1800,
        saved_seconds: 9000,
        saved_hours: 3
      });
      if (mockElements.kpiForceMultiplier.textContent !== '3.5x') {
        throw new Error(`Expected 3.5x, got ${mockElements.kpiForceMultiplier.textContent}`);
      }
      if (mockElements.kpiForceMultiplierSub.textContent !== '~4.0h output / 1h 0m') {
        throw new Error(`Expected ~4.0h output / 1h 0m, got ${mockElements.kpiForceMultiplierSub.textContent}`);
      }
      if (!mockElements.cardForceMultiplier.title.includes('Pairing Force Multiplier: 3.5x')) {
        throw new Error(`Missing multiplier in title: ${mockElements.cardForceMultiplier.title}`);
      }
      if (!mockElements.cardForceMultiplier.title.includes('Formula: (Human Pairing + Agent Work + Dev Time Saved) / Human Pairing')) {
        throw new Error(`Missing formula in title: ${mockElements.cardForceMultiplier.title}`);
      }
      if (!mockElements.cardForceMultiplier.title.includes('+3.0x speed-up vs manual')) {
        throw new Error(`Missing speed-up ratio in title: ${mockElements.cardForceMultiplier.title}`);
      }
      if (!mockElements.cardActiveTime.title.includes('Agent Execution Time: 30m')) {
        throw new Error(`Missing agent execution time in cardActiveTime: ${mockElements.cardActiveTime.title}`);
      }
      if (!mockElements.cardActiveTime.title.includes('Inter-Turn Human Pairing Time: 1h 0m')) {
        throw new Error(`Missing pairing time in cardActiveTime: ${mockElements.cardActiveTime.title}`);
      }

      // Case 2: Empty/zero case
      api.renderKPIs({});
      if (mockElements.kpiForceMultiplier.textContent !== '1x') {
        throw new Error(`Expected 1x for empty data, got ${mockElements.kpiForceMultiplier.textContent}`);
      }
      if (mockElements.kpiForceMultiplierSub.textContent !== 'Effective output') {
        throw new Error(`Expected fallback to 'Effective output', got ${mockElements.kpiForceMultiplierSub.textContent}`);
      }
      if (!mockElements.cardForceMultiplier.title.includes('+0.0x speed-up vs manual')) {
        throw new Error(`Expected +0.0x speed-up for zero work, got ${mockElements.cardForceMultiplier.title}`);
      }

      // Case 3: Agent work fallback when pairing is 0
      api.renderKPIs({
        force_multiplier: 2.0,
        total_pairing_work: 0,
        total_agent_work: 3600,
        saved_seconds: 3600,
        saved_hours: 1
      });
      if (mockElements.kpiForceMultiplier.textContent !== '2x') {
        throw new Error(`Expected 2x for agent fallback, got ${mockElements.kpiForceMultiplier.textContent}`);
      }
      if (mockElements.kpiForceMultiplierSub.textContent !== '~2.0h output / 1h 0m') {
        throw new Error(`Expected agent fallback in subtext, got ${mockElements.kpiForceMultiplierSub.textContent}`);
      }
      if (!mockElements.cardForceMultiplier.title.includes('Agent Work Time: 1h 0m')) {
        throw new Error(`Expected agent work duration in title, got ${mockElements.cardForceMultiplier.title}`);
      }

      // Case 4: Short session where effective_output_hours rounds to 0.0 (speed-up ratio must not be negative)
      api.renderKPIs({
        force_multiplier: 1.0,
        total_pairing_work: 120,
        total_agent_work: 0,
        saved_seconds: 0,
        saved_hours: 0,
        effective_output_hours: 0.0
      });
      if (!mockElements.cardForceMultiplier.title.includes('+0.0x speed-up vs manual')) {
        throw new Error(`Expected non-negative +0.0x speed-up ratio, got: ${mockElements.cardForceMultiplier.title}`);
      }
      if (!mockElements.kpiForceMultiplierSub.textContent.includes('~0.0h output / 2m')) {
        throw new Error(`Expected subtext with pairing duration for short session, got: ${mockElements.kpiForceMultiplierSub.textContent}`);
      }

      // Case 5: Conversation table rendering with Fleet duration badge
      api.setConvViewMode('hierarchy');
      api.setExpandedConvs(new Set(['root-1']));
      api.renderConversations([
        {
          id: 'root-1',
          title: 'Root Session',
          project: 'test',
          active_agent_seconds: 300,
          fleet_agent_seconds: 450,
          active_pairing_seconds: 120,
          duration_seconds: 600,
          subagent_count: 1,
          subagents: [
            {
              id: 'sub-1',
              title: 'Child Subagent',
              subagent_role: 'Worker',
              depth: 1,
              active_agent_seconds: 100,
              fleet_agent_seconds: 150,
              active_pairing_seconds: 0,
              duration_seconds: 200,
              total_steps: 5
            }
          ]
        }
      ]);
      const rootRowHtml = mockElements.convTableBody.children[0].innerHTML;
      if (!rootRowHtml.includes('Fleet: 7m')) {
        throw new Error(`Expected Fleet: 7m in root row HTML: ${rootRowHtml}`);
      }
      const childRowHtml = mockElements.convTableBody.children[1].innerHTML;
      if (!childRowHtml.includes('Fleet: 2m')) {
        throw new Error(`Expected Fleet: 2m in child row HTML: ${childRowHtml}`);
      }

      // Case 6: Session modal inspection with fleet agent duration
      await api.inspectSession('root-c');
      if (!mockElements.modalDuration.innerHTML.includes('/ Fleet: 7m')) {
        throw new Error(`Expected / Fleet: 7m in modal duration: ${mockElements.modalDuration.innerHTML}`);
      }
      if (!mockElements.modalDuration.title.includes('Fleet: 7m')) {
        throw new Error(`Expected Fleet: 7m in modal duration title: ${mockElements.modalDuration.title}`);
      }
      if (!mockElements.modalWallSpan.textContent.includes('Pairing: 2m')) {
        throw new Error(`Expected Pairing: 2m in modal wall span: ${mockElements.modalWallSpan.textContent}`);
      }

      console.log(JSON.stringify({ status: 'ok', cases: 6 }));
    })().catch(err => {
      console.error(err);
      process.exit(1);
    });
    """

    res = subprocess.run(
        ["node", "-e", node_script], capture_output=True, text=True, cwd=Path.cwd()
    )
    assert res.returncode == 0, f"Node script failed: {res.stderr}"
    data = json.loads(res.stdout.strip().splitlines()[-1])
    assert data["status"] == "ok"
    assert data["cases"] == 6


def test_dashboard_token_velocity_api_and_frontend_rendering(test_db: Path):
    """Verifies get_analytics_data, get_conversation_details, and frontend velocity gauges/toggles."""
    data = api_routes.get_analytics_data(db_path=test_db)
    assert "token_velocity" in data["summary"]
    vel = data["summary"]["token_velocity"]
    assert "active_billed_tpm" in vel
    assert "active_context_tpm" in vel
    assert "pairing_context_tph" in vel
    assert "pairing_billed_tph" in vel
    assert "rolling_5m_context_tpm" in vel
    assert "rolling_5m_billed_tpm" in vel
    assert "rolling_60m_context_tph" in vel
    assert "rolling_60m_billed_tph" in vel
    assert "peak_billed_tpm" in vel
    assert "peak_context_tpm" in vel
    assert "peak_billed_tph" in vel
    assert "gauge_pct" in vel
    assert "context_gauge_pct" in vel
    assert "hourly_series" in data
    assert isinstance(data["hourly_series"], list)

    assert "recent_conversations" in data
    assert len(data["recent_conversations"]) > 0
    first_conv = data["recent_conversations"][0]
    assert "active_context_tpm" in first_conv
    assert "active_billed_tpm" in first_conv
    assert "pairing_billed_tph" in first_conv

    details = api_routes.get_conversation_details("root-conv-1", db_path=test_db)
    assert details is not None
    assert "active_context_tpm" in details["conversation"]
    assert "active_billed_tpm" in details["conversation"]
    assert "pairing_billed_tph" in details["conversation"]
    assert details["active_context_tpm"] > 0
    assert details["active_billed_tpm"] > 0

    # Project-scoped hourly series verification
    data_proj = api_routes.get_analytics_data(db_path=test_db, project="test-proj")
    assert len(data_proj["hourly_series"]) > 0
    data_empty = api_routes.get_analytics_data(db_path=test_db, project="non-existent-proj")
    assert len(data_empty["hourly_series"]) == 0

    # Frontend DOM invariants in index.html
    dashboard_dir = Path(__file__).resolve().parent.parent / "src" / "context_monitor" / "dashboard"
    html_content = (dashboard_dir / "templates" / "index.html").read_text(encoding="utf-8")
    js_content = (dashboard_dir / "static" / "script.js").read_text(encoding="utf-8")

    assert "cardTokenVelocity" not in html_content
    assert "dashVelocityArcFill" not in html_content
    assert "kpiBilledTpm" not in html_content
    assert "kpiBilledTph" not in html_content
    assert "kpiContextTpm" not in html_content
    assert "dashContextVelocityBar" not in html_content
    assert "btnVelocityDaily" not in html_content
    assert "btnVelocityHourly" not in html_content
    assert "velocityChartDesc" not in html_content
    assert "timelineRangeGroup" in html_content
    assert "velocityDivider" not in html_content
    assert "quotaGemini5hTph" not in html_content
    assert "dashVelocityArcFill" not in js_content
    assert "currentVelocityResolution" not in js_content
    assert "quotaGeminiWeeklyTph" not in html_content
    assert "quota3p5hTph" not in html_content
    assert "quota3pWeeklyTph" not in html_content
    assert "modalActiveTpm" not in html_content
    assert "modalBilledTph" not in html_content

    # Node simulation verifying JS execution of velocity telemetry and toggles
    node_script = """
    const fs = require('fs');
    const path = require('path');
    const code = fs.readFileSync(path.resolve('src/context_monitor/dashboard/static/script.js'), 'utf8');

    function createMockElement() {
      let _html = '';
      const classes = new Set();
      const attrs = {};
      return {
        textContent: '',
        value: '',
        title: '',
        style: {},
        className: '',
        children: [],
        appendChild(child) { this.children.push(child); },
        querySelector: () => null,
        querySelectorAll: () => [],
        getContext: () => ({}),
        setAttribute(k, v) { attrs[k] = String(v); },
        getAttribute(k) { return attrs[k]; },
        addEventListener: () => {},
        removeEventListener: () => {},
        get innerHTML() { return _html; },
        set innerHTML(val) {
          _html = val;
          if (val === '') this.children = [];
        },
        classList: {
          add(...c) { c.forEach(x => classes.add(x)); },
          remove(...c) { c.forEach(x => classes.delete(x)); },
          contains(c) { return classes.has(c); }
        }
      };
    }

    const mockElements = {
      tzLabel: createMockElement(),
      kpiTokens: createMockElement(),
      kpiChars: createMockElement(),
      kpiConvs: createMockElement(),
      kpiDateRange: createMockElement(),
      kpiSteps: createMockElement(),
      kpiAvgSteps: createMockElement(),
      kpiTools: createMockElement(),
      kpiDuration: createMockElement(),
      kpiPairingSub: createMockElement(),
      cardActiveTime: createMockElement(),
      kpiCost: createMockElement(),
      kpiBilledTokens: createMockElement(),
      kpiAutonomy: createMockElement(),
      kpiAutonomySub: createMockElement(),
      cardAutonomy: createMockElement(),
      kpiThinking: createMockElement(),
      cardThinking: createMockElement(),
      kpiCodeLines: createMockElement(),
      kpiCodeSub: createMockElement(),
      cardCodeLines: createMockElement(),
      kpiTimeSaved: createMockElement(),
      cardTimeSaved: createMockElement(),
      kpiForceMultiplier: createMockElement(),
      kpiForceMultiplierSub: createMockElement(),
      cardForceMultiplier: createMockElement(),
      diagReReadRate: createMockElement(),
      diagReReadBar: createMockElement(),
      diagReReadCount: createMockElement(),
      diagReReadWaste: createMockElement(),
      cardDiagReRead: createMockElement(),
      diagResilienceRate: createMockElement(),
      diagResilienceBar: createMockElement(),
      diagFailedCalls: createMockElement(),
      cardDiagResilience: createMockElement(),
      convSearch: createMockElement(),
      convTableBody: createMockElement(),
      modalDuration: createMockElement(),
      modalWallSpan: createMockElement(),
      modalTitle: createMockElement(),
      modalSub: createMockElement(),
      modalModel: createMockElement(),
      modalTokens: createMockElement(),
      modalSteps: createMockElement(),
      modalActiveTpm: createMockElement(),
      modalBilledTph: createMockElement(),
      modalCompactionBanner: createMockElement(),
      modalCompactionCard: createMockElement(),
      modalCompactionScore: createMockElement(),
      modalCompactionStats: createMockElement(),
      modalCompactionTitle: createMockElement(),
      modalCompactionDesc: createMockElement(),
      modalAutonomy: createMockElement(),
      modalAutonomyCard: createMockElement(),
      modalThinking: createMockElement(),
      modalThinkingCard: createMockElement(),
      modalEfficiency: createMockElement(),
      modalEfficiencyDesc: createMockElement(),
      modalCost: createMockElement(),
      modalCostBreakdown: createMockElement(),
      modalStepsList: createMockElement(),
      modalDetail: createMockElement(),
      // Velocity & Range elements
      cardTokenVelocity: createMockElement(),
      dashVelocityArcFill: createMockElement(),
      kpiBilledTpm: createMockElement(),
      kpiBilledTph: createMockElement(),
      kpiContextTpm: createMockElement(),
      dashContextVelocityBar: createMockElement(),
      btnVelocityDaily: createMockElement(),
      btnVelocityHourly: createMockElement(),
      velocityChartTitle: createMockElement(),
      velocityChartDesc: createMockElement(),
      velocityDivider: createMockElement(),
      timelineModeGroup: createMockElement(),
      timelineDivider: createMockElement(),
      timelineRangeGroup: createMockElement(),
      btnCycle: createMockElement(),
      btn7d: createMockElement(),
      btn14d: createMockElement(),
      btn30d: createMockElement(),
      btnAll: createMockElement(),
      timelineChart: createMockElement(),
      modelsChart: createMockElement(),
      toolsChart: createMockElement(),
      categoryChart: createMockElement(),
      phaseChart: createMockElement(),
      // Quota elements
      quotaSection: createMockElement(),
      quotaGeminiWeeklyRem: createMockElement(),
      quotaGeminiWeeklyBar: createMockElement(),
      quotaGeminiWeeklyCap: createMockElement(),
      quotaGeminiWeeklyTph: createMockElement(),
      quotaGemini5hRem: createMockElement(),
      quotaGemini5hBar: createMockElement(),
      quotaGemini5hCap: createMockElement(),
      quotaGemini5hTph: createMockElement(),
      quota3pWeeklyRem: createMockElement(),
      quota3pWeeklyBar: createMockElement(),
      quota3pWeeklyCap: createMockElement(),
      quota3pWeeklyTph: createMockElement(),
      quota3p5hRem: createMockElement(),
      quota3p5hBar: createMockElement(),
      quota3p5hCap: createMockElement(),
      quota3p5hTph: createMockElement(),
    };
    mockElements.convSearch.value = '';

    const mockDocument = {
      getElementById: (id) => mockElements[id] || createMockElement(),
      createElement: () => createMockElement(),
      querySelectorAll: () => [],
      addEventListener: () => {}
    };

    const mockFetch = async (url) => {
      const u = String(url || '');
      if (u.includes('/api/session/')) {
        return {
          json: async () => ({
            conversation: {
              id: 'root-vel',
              title: 'Velocity Session',
              active_agent_seconds: 120,
              active_pairing_seconds: 300,
              duration_seconds: 400,
              active_context_tpm: 15000,
              pairing_billed_tph: 45000
            },
            steps: [{ model_name: 'Gemini 3.8 Flash' }],
            fleet_summary: { total_agent_seconds: 120, total_pairing_seconds: 300 },
            top_consumers: [],
            tool_usage: [],
            timeline: []
          })
        };
      }
      if (u.includes('/api/timeline')) {
        return { json: async () => [] };
      }
      if (u.includes('/api/cost-by-project')) {
        return { json: async () => ({ total_cost: 0, projects: [] }) };
      }
      if (u.includes('/api/tools') || u.includes('/api/mcp') || u.includes('/api/hot-files') || u.includes('/api/conversations')) {
        return { json: async () => [] };
      }
      if (u.includes('/api/activity-matrix')) {
        return { json: async () => ({}) };
      }
      return {
        json: async () => ({
          status: 'ok',
          total_convs: 1,
          timezone_label: 'UTC',
          token_velocity: {
            active_billed_tpm: 1200,
            active_context_tpm: 20000,
            rolling_5m_billed_tpm: 1100,
            rolling_60m_billed_tph: 66000
          },
          hourly_series: [
            { hour_key: '2026-10-23T10', billed_tokens: 5000, est_tokens: 10000, billed_cost: 0.10, step_count: 2 }
          ],
          models: [],
          categories: [],
          phases: []
        })
      };
    };
    global.fetch = mockFetch;

    const mockWindow = {
      location: { search: '' },
      addEventListener: () => {},
      history: { pushState: () => {} },
      fetch: mockFetch
    };

    function MockChart(ctx, cfg) {
      return {
        destroy: () => {},
        update: () => {},
        data: cfg?.data || { labels: [], datasets: [] },
        config: cfg || { type: 'bar' }
      };
    }
    MockChart.defaults = { font: {}, elements: {}, plugins: {}, animation: false };
    MockChart.register = () => {};

    const fn = new Function('window', 'document', 'Chart', 'lucide', `
      ${code}
      return {
        renderKPIs,
        renderQuotaSection,
        setVelocityResolution: typeof setVelocityResolution !== 'undefined' ? setVelocityResolution : undefined,
        setTimelineRange,
        fetchDashboardData,
        renderConversations,
        inspectSession,
        setExpandedConvs: (s) => { expandedConvs = s; },
        setConvViewMode: (m) => { currentConvViewMode = m; },
        getVelocityResolution: () => (typeof currentVelocityResolution !== 'undefined' ? currentVelocityResolution : undefined),
        getVelocityChart: () => velocityChart
      };
    `);

    const api = fn(
      mockWindow,
      mockDocument,
      MockChart,
      { createIcons: () => {} }
    );

    (async () => {
      // 1. renderKPIs with token_velocity (stat modification intact, UI removed)
      api.renderKPIs({
        token_velocity: {
          active_billed_tpm: 1250,
          pairing_billed_tph: 75000,
          active_context_tpm: 24000,
          gauge_pct: 45.5,
          context_gauge_pct: 32.0,
          rolling_5m_billed_tpm: 1100,
          rolling_60m_billed_tph: 66000
        },
        hourly_series: [
          { hour_key: '2026-10-23T10', billed_tokens: 5000, cost: 0.10 }
        ]
      });

      if (mockElements.kpiBilledTpm.textContent !== '') {
        throw new Error(`Expected removed kpiBilledTpm to remain unpopulated, got: ${mockElements.kpiBilledTpm.textContent}`);
      }
      if (mockElements.dashVelocityArcFill.style.strokeDashoffset) {
        throw new Error('Expected no strokeDashoffset set on removed speedometer arc');
      }

      // 2. renderQuotaSection with burn rate (tph) (stat modification intact, badge UI removed)
      api.renderQuotaSection({
        'gemini-weekly': { remaining_budget: 500, calibrated_capacity: 700, burn_rate_tph: 12000 },
        'gemini-5h': { remaining_budget: 150, calibrated_capacity: 236.7, burn_rate_tph: 15000 },
        '3p-weekly': { remaining_budget: 180, calibrated_capacity: 200, burn_rate_tph: 4500 },
        '3p-5h': { remaining_budget: 60, calibrated_capacity: 70, burn_rate_tph: 6000 }
      });
      if (mockElements.quotaGeminiWeeklyTph.textContent !== '') {
        throw new Error(`Expected removed quotaGeminiWeeklyTph to remain unpopulated, got: ${mockElements.quotaGeminiWeeklyTph.textContent}`);
      }

      // 3. setVelocityResolution is removed from window/api
      if (typeof api.setVelocityResolution !== 'undefined') {
        throw new Error('Expected setVelocityResolution to be undefined');
      }

      // 4. setTimelineRange operates in standard daily mode
      api.setTimelineRange(7);
      if (mockElements.timelineRangeGroup.classList.contains('hidden')) {
        throw new Error('Expected timelineRangeGroup visible in daily mode');
      }

      // 5. fetchDashboardData executes cleanly
      await api.fetchDashboardData();

      // 6. Conversation table rendering with throughput badges
      api.setConvViewMode('hierarchy');
      api.setExpandedConvs(new Set(['root-vel']));
      api.renderConversations([
        {
          id: 'root-vel',
          title: 'Velocity Root Session',
          active_agent_seconds: 120,
          fleet_agent_seconds: 180,
          active_pairing_seconds: 300,
          duration_seconds: 400,
          active_context_tpm: 12500,
          pairing_billed_tph: 62000,
          subagent_count: 1,
          subagents: [
            {
              id: 'sub-vel',
              title: 'Velocity Subagent',
              subagent_role: 'Worker',
              depth: 1,
              active_agent_seconds: 60,
              fleet_agent_seconds: 60,
              active_pairing_seconds: 0,
              duration_seconds: 100,
              active_context_tpm: 8000,
              pairing_billed_tph: 40000,
              total_steps: 3
            }
          ]
        }
      ]);
      const rootHtml = mockElements.convTableBody.children[0].innerHTML;
      if (!rootHtml.includes('TPM') || !rootHtml.includes('TPH')) {
        throw new Error(`Expected TPM and TPH in root conversation row: ${rootHtml}`);
      }
      const childHtml = mockElements.convTableBody.children[1].innerHTML;
      if (!childHtml.includes('TPM') || !childHtml.includes('TPH')) {
        throw new Error(`Expected TPM and TPH in child conversation row: ${childHtml}`);
      }

      // 7. inspectSession Deep-Dive modal operates cleanly without removed modal TPM/TPH elements
      await api.inspectSession('root-vel');
      if (mockElements.modalActiveTpm.textContent !== '') {
        throw new Error(`Expected removed modalActiveTpm to remain unpopulated, got: ${mockElements.modalActiveTpm.textContent}`);
      }
      if (mockElements.modalBilledTph.textContent !== '') {
        throw new Error(`Expected removed modalBilledTph to remain unpopulated, got: ${mockElements.modalBilledTph.textContent}`);
      }

      console.log(JSON.stringify({ status: 'ok', cases: 7 }));
      process.exit(0);
    })().catch(err => {
      console.error(err);
      process.exit(1);
    });
    """

    res = subprocess.run(
        ["node", "-e", node_script], capture_output=True, text=True, cwd=Path.cwd()
    )
    assert res.returncode == 0, f"Node script failed: {res.stderr}"
    data_node = json.loads(res.stdout.strip().splitlines()[-1])
    assert data_node["status"] == "ok"
    assert data_node["cases"] == 7


def test_chart_rollup_and_color_helpers():
    """Verifies shared chart rollup, distinct palette, and JS model classification helpers."""
    node_script = """
    const fs = require('fs');
    const code = fs.readFileSync('src/context_monitor/dashboard/static/script.js', 'utf8');

    function createMockElement() {
      let _html = '';
      return {
        className: '',
        textContent: '',
        get innerHTML() { return _html; },
        set innerHTML(val) {
          _html = val;
          if (val === '') this.children = [];
        },
        style: {},
        children: [],
        appendChild(child) { this.children.push(child); },
        classList: {
          add(cls) { if (!this.className.includes(cls)) this.className += ' ' + cls; },
          remove(cls) { this.className = this.className.replace(cls, '').trim(); }
        }
      };
    }

    const mockDocument = {
      getElementById: () => createMockElement(),
      createElement: () => createMockElement(),
      querySelectorAll: () => [],
      addEventListener: () => {}
    };

    const mockWindow = {
      location: { search: '' },
      addEventListener: () => {},
      history: { pushState: () => {} }
    };

    const fn = new Function('window', 'document', 'Chart', 'lucide', `
      ${code}
      return {
        OTHER_SLATE_COLOR,
        PROJECT_PALETTE,
        getDistinctPaletteColor,
        getProjectColor,
        getModelFamilyJs,
        isLegacyModelJs,
        rollupTopNWithOther
      };
    `);

    const api = fn(
      mockWindow,
      mockDocument,
      { defaults: { font: {}, elements: {}, plugins: {} }, register: () => {} },
      { createIcons: () => {} }
    );

    const assert = (cond, msg) => {
      if (!cond) throw new Error(msg);
    };

    // 1. rollupTopNWithOther keeps >= minSharePct up to maxItems and folds remaining tail into buildOther
    const items7 = [
      { name: 'A', val: 40 },
      { name: 'B', val: 25 },
      { name: 'C', val: 15 },
      { name: 'D', val: 10 },
      { name: 'E', val: 5 },
      { name: 'F', val: 3 },
      { name: 'G', val: 2 }
    ];
    // Pass unsorted to also verify shallow copy descending sort
    const unsorted7 = [items7[4], items7[0], items7[6], items7[2], items7[1], items7[5], items7[3]];
    const r1 = api.rollupTopNWithOther(unsorted7, {
      maxItems: 5,
      minSharePct: 1.5,
      getValue: (x) => x.val,
      buildOther: (tail, otherValue) => ({ name: `Other (${tail.length})`, val: otherValue, isOther: true })
    });
    assert(r1.totalValue === 100, `Expected totalValue 100, got ${r1.totalValue}`);
    assert(r1.otherCount === 2, `Expected otherCount 2, got ${r1.otherCount}`);
    assert(r1.otherValue === 5, `Expected otherValue 5, got ${r1.otherValue}`);
    assert(r1.items.length === 6, `Expected 6 items, got ${r1.items.length}`);
    assert(r1.items[0].name === 'A' && r1.items[4].name === 'E', 'Expected top 5 sorted descending');
    assert(r1.items[5].name === 'Other (2)' && r1.items[5].isOther === true, 'Expected Other (2) item');
    assert(unsorted7[0].name === 'E', 'Input array must not be mutated');

    // Items below minSharePct within maxItems are also folded into Other
    const itemsWithTiny = [
      { name: 'A', val: 60 },
      { name: 'B', val: 38 },
      { name: 'C', val: 1 },
      { name: 'D', val: 1 }
    ];
    const rTiny = api.rollupTopNWithOther(itemsWithTiny, {
      maxItems: 5,
      minSharePct: 1.5,
      getValue: (x) => x.val,
      buildOther: (tail, otherValue) => ({ name: `Other (${tail.length})`, val: otherValue })
    });
    assert(rTiny.items.length === 3, `Expected 2 primary + 1 Other, got ${rTiny.items.length}`);
    assert(rTiny.otherCount === 2 && rTiny.otherValue === 2, 'Expected both 1% items in Other');
    assert(rTiny.items[2].isOther === true, 'Expected isOther: true defaulted when buildOther omits it');

    // 2. keepItem pins selected item outside Top N without folding into Other
    const items12 = Array.from({ length: 12 }, (_, i) => ({ name: `proj-${i + 1}`, val: 100 - i * 8 }));
    const rPinned = api.rollupTopNWithOther(items12, {
      maxItems: 8,
      minSharePct: 1.5,
      getValue: (x) => x.val,
      keepItem: (x) => x.name === 'proj-11',
      buildOther: (tail, otherValue) => ({ name: `Other (${tail.length})`, val: otherValue, isOther: true })
    });
    assert(rPinned.items.some((x) => x.name === 'proj-11'), 'Pinned proj-11 must remain visible');
    assert(rPinned.otherCount === 3, `Expected 3 tail items excluding pinned proj-11, got ${rPinned.otherCount}`);
    assert(!rPinned.items.find((x) => x.isOther && x.val === 0), 'Other must have positive value');

    // 3. Single tail item above minSharePct when total items == maxItems + 1 is kept directly (no "Other (1)")
    const items6Healthy = [
      { name: 'M1', val: 30 },
      { name: 'M2', val: 25 },
      { name: 'M3', val: 20 },
      { name: 'M4', val: 12 },
      { name: 'M5', val: 8 },
      { name: 'M6', val: 5 }
    ];
    const r6 = api.rollupTopNWithOther(items6Healthy, {
      maxItems: 5,
      minSharePct: 1.5,
      getValue: (x) => x.val,
      buildOther: (tail, otherValue) => ({ name: `Other (${tail.length})`, val: otherValue, isOther: true })
    });
    assert(r6.items.length === 6, `Expected 6 direct items (no Other (1)), got ${r6.items.length}`);
    assert(r6.otherCount === 0 && r6.otherValue === 0, 'Expected zero otherCount/otherValue for healthy #6');
    assert(!r6.items.some((x) => x.isOther), 'Expected no isOther item');

    // Single tail item BELOW minSharePct IS still folded into Other (1)
    const items6Tiny = [
      { name: 'M1', val: 40 },
      { name: 'M2', val: 25 },
      { name: 'M3', val: 20 },
      { name: 'M4', val: 10 },
      { name: 'M5', val: 4 },
      { name: 'M6', val: 1 }
    ];
    const r6Tiny = api.rollupTopNWithOther(items6Tiny, {
      maxItems: 5,
      minSharePct: 1.5,
      getValue: (x) => x.val,
      buildOther: (tail, otherValue) => ({ name: `Other (${tail.length})`, val: otherValue, isOther: true })
    });
    assert(r6Tiny.items.length === 6 && r6Tiny.otherCount === 1 && r6Tiny.items[5].isOther === true, 'Tiny 1% #6 should fold into Other (1)');

    // 4. Zero-total dataset produces 0 totalValue without NaN or Other
    const itemsZero = [{ name: 'Z1', val: 0 }, { name: 'Z2', val: 0 }, { name: 'Z3', val: 0 }];
    const rZero = api.rollupTopNWithOther(itemsZero, {
      maxItems: 2,
      minSharePct: 1.5,
      getValue: (x) => x.val,
      buildOther: (tail, otherValue) => ({ name: `Other (${tail.length})`, val: otherValue, isOther: true })
    });
    assert(rZero.totalValue === 0 && rZero.otherCount === 0 && rZero.otherValue === 0, 'Zero total must not produce NaN or Other');
    assert(rZero.items.length === 2, `Zero total must slice to maxItems=2, got ${rZero.items.length}`);

    // 5. OTHER_SLATE_COLOR and getDistinctPaletteColor / getProjectColor
    assert(api.OTHER_SLATE_COLOR === '#475569', `Expected #475569, got ${api.OTHER_SLATE_COLOR}`);
    assert(api.getDistinctPaletteColor(0) === api.PROJECT_PALETTE[0], 'Index 0 should use palette[0]');
    const c15 = api.getDistinctPaletteColor(15);
    assert(typeof c15 === 'string' && c15.startsWith('hsl('), `Expected hsl(...) for index 15, got ${c15}`);
    assert(c15 !== api.getDistinctPaletteColor(16), 'Overflow colors should be distinct');
    assert(api.getProjectColor('proj-15', 15) === c15, 'getProjectColor must delegate to getDistinctPaletteColor');
    assert(api.getProjectColor('(unassigned)', 0) === '#64748b', 'Unassigned project keeps slate gray');

    // 6. getModelFamilyJs & isLegacyModelJs match pricing.py rules and respect API overrides
    assert(api.getModelFamilyJs('Gemini 4 Hydrogen (High)') === 'Gemini 4 Hydrogen', 'Hydrogen High -> Gemini 4 Hydrogen');
    assert(api.getModelFamilyJs('Gemini Helium (High)') === 'Gemini Helium', 'Helium High -> Gemini Helium');
    assert(api.getModelFamilyJs('Gemini Helium (XHigh)') === 'Gemini Helium', 'Helium XHigh -> Gemini Helium');
    assert(api.getModelFamilyJs('Gemini 4 Hydrogen (Medium)') === 'Gemini 4 Hydrogen', 'Hydrogen Medium -> Gemini 4 Hydrogen');
    assert(api.getModelFamilyJs('Gemini 3.8 Flash (Tiered)') === 'Gemini 3.8 Flash', '3.8 Flash Tiered -> Gemini 3.8 Flash');
    assert(api.getModelFamilyJs('Gemini 4 Argon (Reasoning)') === 'Gemini 4 Argon', 'Argon Reasoning -> Gemini 4 Argon');
    assert(api.getModelFamilyJs('Gemini 4 Carbon (Thinking)') === 'Gemini 4 Carbon', 'Carbon Thinking -> Gemini 4 Carbon');
    assert(api.getModelFamilyJs('Orchestrator (Carbon)') === 'Gemini 4 Carbon', 'Orchestrator (Carbon) -> Gemini 4 Carbon');
    assert(api.getModelFamilyJs('  Gemini   3.1   Pro  (High) ') === 'Gemini 3.1 Pro', 'Collapses whitespace');
    assert(api.getModelFamilyJs('Gemini 4 Hydrogen (High)', 'Override Family') === 'Override Family', 'Prefers non-empty apiFamily');
    assert(api.getModelFamilyJs('Orchestrator (Carbon)', '') === 'Gemini 4 Carbon', 'Empty apiFamily falls back');

    assert(api.isLegacyModelJs('Gemini 4 Hydrogen (High)') === false, 'Gemini 4 Hydrogen active');
    assert(api.isLegacyModelJs('Gemini Helium (High)') === false, 'Gemini Helium active');
    assert(api.isLegacyModelJs('Gemini 4 Carbon (Medium)') === false, 'Gemini 4 Carbon active');
    assert(api.isLegacyModelJs('Orchestrator (Carbon)') === false, 'Orchestrator active');
    assert(api.isLegacyModelJs('Gemini 3.8 Flash (High)') === false, 'Gemini 3.8 Flash active');
    assert(api.isLegacyModelJs('Gemini Flash') === false, 'Gemini Flash active');
    assert(api.isLegacyModelJs('Claude 3.7 Sonnet') === false, 'Claude 3P active');
    assert(api.isLegacyModelJs('Gemini 3.1 Pro (High)') === true, 'Gemini 3.1 Pro legacy');
    assert(api.isLegacyModelJs('Gemini 3.6 Flash (High)') === true, 'Gemini 3.6 Flash legacy');
    assert(api.isLegacyModelJs('Gemini 3.7 Flash') === true, 'Gemini 3.7 Flash legacy');
    assert(api.isLegacyModelJs('Gemini 2.5 Pro') === true, 'Gemini 2.5 Pro legacy');
    assert(api.isLegacyModelJs('Gemini 1.5 Pro') === true, 'Gemini 1.5 Pro legacy');
    assert(api.isLegacyModelJs('Gemini Pro') === true, 'Bare Gemini Pro legacy');
    assert(api.isLegacyModelJs('Gemini 4 Hydrogen (High)', true) === true, 'Prefers boolean apiLegacy=true');
    assert(api.isLegacyModelJs('Gemini 3.1 Pro (High)', false) === false, 'Prefers boolean apiLegacy=false');

    console.log(JSON.stringify({ status: 'ok', checks: 6 }));
    """

    res = subprocess.run(
        ["node", "-e", node_script], capture_output=True, text=True, cwd=Path.cwd()
    )
    assert res.returncode == 0, f"Node script failed: {res.stderr}"
    data = json.loads(res.stdout.strip().splitlines()[-1])
    assert data["status"] == "ok"
    assert data["checks"] == 6


def test_models_chart_top5_family_and_legacy_filter():
    """Verifies redesigned Model Utilization & Share card HTML, family/variant rollup, legacy filter, and auto-fallback."""
    dashboard_dir = (
        Path(__file__).resolve().parent.parent / "src" / "context_monitor" / "dashboard"
    )
    html_content = (dashboard_dir / "templates" / "index.html").read_text(
        encoding="utf-8"
    )

    for required_token in (
        'id="btnModelFamily"',
        'id="btnModelVariant"',
        'id="btnModelActive"',
        'id="btnModelAll"',
        "window.setModelGroupMode('family')",
        "window.setModelGroupMode('variant')",
        "window.setModelLegacyMode('active')",
        "window.setModelLegacyMode('all')",
        'id="modelsChart"',
        'id="modelsLegend"',
        'id="modelsFooterNote"',
        "w-40 h-40 shrink-0 relative",
        "flex flex-col items-center gap-4 flex-1 justify-center",
        "w-full min-w-0 space-y-1.5",
    ):
        assert required_token in html_content, (
            f"Missing expected HTML token in index.html: {required_token}"
        )
    assert "sm:flex-row" not in html_content.split('id="modelsChart"')[0].split("Model Utilization & Share")[-1], (
        "Model Utilization & Share widget must use stacked layout rather than side-by-side"
    )

    node_script = """
    const fs = require('fs');
    const code = fs.readFileSync('src/context_monitor/dashboard/static/script.js', 'utf8');

    function createMockElement(id = '') {
      let _html = '';
      return {
        id,
        className: '',
        textContent: '',
        get innerHTML() { return _html; },
        set innerHTML(val) {
          _html = String(val);
          if (_html === '') this.children = [];
        },
        style: {},
        children: [],
        getContext: () => ({}),
        addEventListener: () => {},
        appendChild(child) { this.children.push(child); },
        classList: {
          add(cls) { if (!this.className.includes(cls)) this.className += ' ' + cls; },
          remove(cls) { this.className = this.className.replace(cls, '').trim(); }
        }
      };
    }

    const elements = {
      modelsChart: createMockElement('modelsChart'),
      modelsLegend: createMockElement('modelsLegend'),
      modelsFooterNote: createMockElement('modelsFooterNote'),
      btnModelFamily: createMockElement('btnModelFamily'),
      btnModelVariant: createMockElement('btnModelVariant'),
      btnModelActive: createMockElement('btnModelActive'),
      btnModelAll: createMockElement('btnModelAll')
    };

    const mockDocument = {
      getElementById: (id) => {
        if (!elements[id]) elements[id] = createMockElement(id);
        return elements[id];
      },
      createElement: () => createMockElement(),
      querySelectorAll: () => [],
      addEventListener: () => {}
    };

    const mockWindow = {
      location: { search: '' },
      addEventListener: () => {},
      history: { pushState: () => {} }
    };

    const fetchCalls = [];
    const mockFetch = async (...args) => {
      fetchCalls.push(args[0]);
      return { json: async () => ({}) };
    };

    let lastChartConfig = null;
    const modCode = code.replace(
      'function upsertChart(existingChart, canvas, config) {',
      'function upsertChart(existingChart, canvas, config) { if (canvas && canvas.id === "modelsChart") lastChartConfig = config; return { config, data: config.data, options: config.options, update: () => {} };'
    );

    const fn = new Function('window', 'document', 'Chart', 'lucide', 'fetch', `
      ${modCode}
      return {
        renderModelsChart,
        formatModelChartLabel,
        setModelGroupMode: window.setModelGroupMode,
        setModelLegacyMode: window.setModelLegacyMode,
        getLastConfig: () => lastChartConfig,
        getModes: () => ({ group: currentModelGroupMode, legacy: currentModelLegacyMode })
      };
    `);

    const api = fn(
      mockWindow,
      mockDocument,
      { defaults: { font: {}, elements: {}, plugins: {} }, register: () => {} },
      { createIcons: () => {} },
      mockFetch
    );

    const assert = (cond, msg) => {
      if (!cond) throw new Error(msg);
    };

    assert(typeof api.setModelGroupMode === 'function', 'window.setModelGroupMode must be defined');
    assert(typeof api.setModelLegacyMode === 'function', 'window.setModelLegacyMode must be defined');

    const dataset = [
      { model_name: 'Gemini 3.8 Flash (High)', tokens: 350000, steps: 20 },
      { model_name: 'Gemini 3.8 Flash (Medium)', tokens: 150000, steps: 10 },
      { model_name: 'Gemini 3.8 Flash (Tiered)', tokens: 50000, steps: 5 },
      { model_name: 'Gemini 4 Hydrogen (High)', tokens: 200000, steps: 12 },
      { model_name: 'Gemini 4 Hydrogen (Medium)', tokens: 100000, steps: 8 },
      { model_name: 'Gemini 4 Argon (High)', tokens: 120000, steps: 6 },
      { model_name: 'Gemini 4 Argon (Medium)', tokens: 30000, steps: 4 },
      { model_name: 'Gemini 4 Carbon (Medium)', tokens: 60000, steps: 4 },
      { model_name: 'Gemini 4 Carbon (Low)', tokens: 20000, steps: 2 },
      { model_name: 'Orchestrator (Carbon)', tokens: 40000, steps: 3 },
      { model_name: 'Claude 4 Sonnet', tokens: 50000, steps: 3 },
      { model_name: 'Claude 4 Opus', tokens: 20000, steps: 2 },
      { model_name: 'GPT-4o', tokens: 10000, steps: 1 },
      { model_name: 'Gemini 3.1 Pro (High)', tokens: 100000, steps: 5 },
      { model_name: 'Gemini 3.6 Flash (High)', tokens: 80000, steps: 4 },
      { model_name: 'Gemini 3.7 Flash', tokens: 70000, steps: 4 },
      { model_name: 'Gemini 2.5 Pro', tokens: 50000, steps: 2 }
    ];

    assert(api.formatModelChartLabel('Gemini 4 Hydrogen (High)') === '4 Hydrogen (High)', 'Strips Gemini prefix');
    assert(api.formatModelChartLabel('gemini-3.8-flash') === '3.8-flash', 'Strips hyphenated gemini prefix');
    assert(api.formatModelChartLabel('Claude 4 Sonnet') === '4 Sonnet', 'Strips Claude prefix');
    assert(api.formatModelChartLabel('claude-3-5-sonnet') === '3-5-sonnet', 'Strips hyphenated claude prefix');
    assert(api.formatModelChartLabel('Google Gemini 4 Argon') === '4 Argon', 'Strips Google + Gemini prefixes');
    assert(api.formatModelChartLabel('Anthropic Claude 4 Opus') === '4 Opus', 'Strips Anthropic + Claude prefixes');
    assert(api.formatModelChartLabel('OpenAI GPT-4o') === 'GPT-4o', 'Strips OpenAI prefix');
    assert(api.formatModelChartLabel('Gemini') === 'Gemini', 'Keeps bare Gemini intact');
    assert(api.formatModelChartLabel('Claude') === 'Claude', 'Keeps bare Claude intact');
    assert(api.formatModelChartLabel('GPT-4o') === 'GPT-4o', 'Keeps GPT-4o intact');

    // 1. Default mode: family + active
    api.renderModelsChart(dataset);
    let cfg = api.getLastConfig();
    assert(cfg && cfg.type === 'doughnut', 'Expected doughnut chart config');
    assert(cfg.options.animation === false && cfg.options.animations === false, 'Static chart animations must be false');
    assert(cfg.options.cutout === '65%', `Expected cutout 65%, got ${cfg.options.cutout}`);
    assert(cfg.options.plugins.legend.display === false, 'Built-in Chart.js legend must be hidden');

    let labels = cfg.data.labels;
    let values = cfg.data.datasets[0].data;
    let colors = cfg.data.datasets[0].backgroundColor;
    assert(labels.length <= 6, `Expected <= 6 slices (Top 5 + Other), got ${labels.length}: ${labels}`);
    assert(labels[0] === '3.8 Flash' && values[0] === 550000, `Expected merged 3.8 Flash = 550000, got ${labels[0]}=${values[0]}`);
    assert(labels[1] === '4 Hydrogen' && values[1] === 300000, `Expected merged 4 Hydrogen = 300000, got ${labels[1]}=${values[1]}`);
    assert(labels.includes('4 Carbon'), 'Expected Orchestrator (Carbon) merged into 4 Carbon');
    const carbonIdx = labels.indexOf('4 Carbon');
    assert(values[carbonIdx] === 120000, `Expected 4 Carbon = 120000, got ${values[carbonIdx]}`);
    assert(labels[labels.length - 1] === 'Other (2)' && values[values.length - 1] === 30000, `Expected Other (2) = 30000, got ${labels}`);
    assert(!labels.some((l) => l.includes('3.1') || l.includes('3.6') || l.includes('3.7') || l.includes('2.5')), 'Legacy models must be excluded in active mode');
    assert(colors.length === labels.length && colors.every((c) => typeof c === 'string' && c.length > 0), 'Every slice must have a defined color');
    assert(colors[colors.length - 1] === '#475569', `Expected Other slice color #475569, got ${colors[colors.length - 1]}`);
    assert(new Set(colors).size === colors.length, 'Slice colors must not repeat');

    // Tooltip formats % share + formatTokens
    const tipStr = cfg.options.plugins.tooltip.callbacks.label({ label: labels[0], raw: values[0] });
    assert(tipStr.includes('3.8 Flash: 45.8%') && tipStr.includes('550.0k'), `Unexpected tooltip string: ${tipStr}`);

    // Legend & Footer populated (shortened label in text, canonical full name in title)
    assert(elements.modelsLegend.innerHTML.includes('>3.8 Flash<') && elements.modelsLegend.innerHTML.includes('45.8%'), 'Legend must show stripped family label and % share');
    assert(elements.modelsLegend.innerHTML.includes('title="Gemini 3.8 Flash"'), 'Legend must preserve canonical full name in title attribute');
    assert(elements.modelsLegend.innerHTML.includes('title="4 Opus, GPT-4o"'), 'Other legend row title must list rolled-up labels');
    assert(elements.modelsFooterNote.innerHTML.includes('Hiding 4 legacy models') && elements.modelsFooterNote.innerHTML.includes('20.0%'), `Unexpected footer note: ${elements.modelsFooterNote.innerHTML}`);
    assert(elements.modelsFooterNote.innerHTML.includes("window.setModelLegacyMode('all')"), 'Footer note must include clickable Show all button');

    // 2. Switch to variant mode (instantaneous, 0 fetch calls)
    api.setModelGroupMode('variant');
    assert(fetchCalls.length === 0, 'Toggle must not trigger network fetch');
    assert(elements.btnModelVariant.className.includes('bg-brand-600'), 'btnModelVariant must be highlighted active');
    assert(!elements.btnModelFamily.className.includes('bg-brand-600'), 'btnModelFamily must be inactive');
    cfg = api.getLastConfig();
    labels = cfg.data.labels;
    values = cfg.data.datasets[0].data;
    assert(labels.length === 6, `Expected 6 slices in variant mode, got ${labels.length}`);
    assert(labels[0] === '3.8 Flash (High)' && values[0] === 350000, 'Variant mode must separate variants');
    assert(labels[2] === '3.8 Flash (Medium)' && values[2] === 150000, 'Variant mode must include Medium separately');
    assert(labels[5] === 'Other (8)' && values[5] === 280000, `Expected Other (8) = 280000, got ${labels[5]}=${values[5]}`);

    // 3. Switch to all models (includes legacy)
    api.setModelLegacyMode('all');
    assert(fetchCalls.length === 0, 'Legacy toggle must not trigger network fetch');
    assert(elements.btnModelAll.className.includes('bg-brand-600'), 'btnModelAll must be highlighted active');
    cfg = api.getLastConfig();
    const totalAllVariant = cfg.data.datasets[0].data.reduce((a, b) => a + b, 0);
    assert(totalAllVariant === 1500000, `Expected total 1500000 with legacy models, got ${totalAllVariant}`);
    assert(!elements.modelsFooterNote.innerHTML.includes('Hiding'), 'Footer must not say Hiding when all models are shown');

    // Switch back to family while keeping 'all'
    api.setModelGroupMode('family');
    cfg = api.getLastConfig();
    const totalAllFamily = cfg.data.datasets[0].data.reduce((a, b) => a + b, 0);
    assert(totalAllFamily === 1500000, `Expected total 1500000 in family+all mode, got ${totalAllFamily}`);

    // SSE refresh preserves toggle selections
    api.setModelGroupMode('variant');
    api.renderModelsChart(dataset);
    assert(api.getModes().group === 'variant' && api.getModes().legacy === 'all', 'Modes must persist across renderModelsChart SSE refresh');

    // 4. All-legacy dataset in 'active' mode auto-falls back
    api.setModelLegacyMode('active');
    api.renderModelsChart([
      { model_name: 'Gemini 3.1 Pro (High)', tokens: 120000, steps: 6 },
      { model_name: 'Gemini 2.5 Pro', tokens: 80000, steps: 4 }
    ]);
    cfg = api.getLastConfig();
    assert(cfg.data.labels.length === 2, `Expected 2 fallback slices, got ${cfg.data.labels.length}`);
    assert(cfg.data.datasets[0].data.reduce((a, b) => a + b, 0) === 200000, 'Fallback must render legacy token totals');
    assert(elements.modelsFooterNote.innerHTML.includes('Showing legacy models (no active models recorded)'), `Expected fallback note, got ${elements.modelsFooterNote.innerHTML}`);

    console.log(JSON.stringify({ status: 'ok', checks: 4 }));
    """

    res = subprocess.run(
        ["node", "-e", node_script], capture_output=True, text=True, cwd=Path.cwd()
    )
    assert res.returncode == 0, f"Node script failed: {res.stderr}"
    data = json.loads(res.stdout.strip().splitlines()[-1])
    assert data["status"] == "ok"
    assert data["checks"] == 4


def test_project_cost_and_mcp_chart_top_n_and_show_all():
    """Verifies Top-N rollup, Show all toggles, pinned active project, and scrollable height for projectCostChart & mcpServerChart."""
    dashboard_dir = (
        Path(__file__).resolve().parent.parent / "src" / "context_monitor" / "dashboard"
    )
    html_content = (dashboard_dir / "templates" / "index.html").read_text(
        encoding="utf-8"
    )

    for required_token in (
        'id="projectCostChartWrap"',
        'id="projectCostChartInner"',
        'id="projectShowAllBtn"',
        "window.toggleProjectShowAll()",
        "max-h-[340px] overflow-y-auto",
        'id="mcpServerChartWrap"',
        'id="mcpServerChartInner"',
        'id="mcpShowAllBtn"',
        "window.toggleMcpShowAll()",
        "max-h-[280px] overflow-y-auto",
    ):
        assert required_token in html_content, (
            f"Missing expected HTML token in index.html: {required_token}"
        )

    node_script = """
    const fs = require('fs');
    const code = fs.readFileSync('src/context_monitor/dashboard/static/script.js', 'utf8');

    function createMockElement(id = '') {
      let _html = '';
      const classes = new Set(['hidden']);
      if (id !== 'projectShowAllBtn' && id !== 'mcpShowAllBtn') {
        classes.delete('hidden');
      }
      return {
        id,
        className: '',
        textContent: '',
        value: 'all',
        get innerHTML() { return _html; },
        set innerHTML(val) {
          _html = String(val);
          if (_html === '') this.children = [];
        },
        style: {},
        children: [],
        getContext: () => ({}),
        addEventListener: () => {},
        appendChild(child) { this.children.push(child); },
        classList: {
          add(cls) { classes.add(cls); },
          remove(cls) { classes.delete(cls); },
          contains(cls) { return classes.has(cls); }
        }
      };
    }

    const elements = {
      projectCostChart: createMockElement('projectCostChart'),
      projectCostChartWrap: createMockElement('projectCostChartWrap'),
      projectCostChartInner: createMockElement('projectCostChartInner'),
      projectShowAllBtn: createMockElement('projectShowAllBtn'),
      projectCountBadge: createMockElement('projectCountBadge'),
      projectCostHeaderValue: createMockElement('projectCostHeaderValue'),
      projectCostHeaderLabel: createMockElement('projectCostHeaderLabel'),
      costProjectSub: createMockElement('costProjectSub'),
      topCostDriversSub: createMockElement('topCostDriversSub'),
      topCostScopeBadge: createMockElement('topCostScopeBadge'),
      topCostDriversBody: createMockElement('topCostDriversBody'),
      mcpServerChart: createMockElement('mcpServerChart'),
      mcpServerChartWrap: createMockElement('mcpServerChartWrap'),
      mcpServerChartInner: createMockElement('mcpServerChartInner'),
      mcpShowAllBtn: createMockElement('mcpShowAllBtn'),
      mcpServerLegend: createMockElement('mcpServerLegend'),
      mcpServerSelect: createMockElement('mcpServerSelect'),
      mcpToolsTableBody: createMockElement('mcpToolsTableBody')
    };

    const mockDocument = {
      getElementById: (id) => {
        if (!elements[id]) elements[id] = createMockElement(id);
        return elements[id];
      },
      createElement: () => createMockElement(),
      querySelectorAll: () => [],
      addEventListener: () => {}
    };

    const mockWindow = {
      location: { search: '' },
      addEventListener: () => {},
      history: { pushState: () => {} }
    };

    const chartConfigs = {};
    const modCode = code.replace(
      'function upsertChart(existingChart, canvas, config) {',
      'function upsertChart(existingChart, canvas, config) { if (canvas && canvas.id) chartConfigs[canvas.id] = config; return { config, data: config.data, options: config.options, update: () => {} };'
    );

    const fn = new Function('window', 'document', 'Chart', 'lucide', 'fetch', `
      const chartConfigs = {};
      ${modCode}
      return {
        renderProjectCostSection,
        renderMcpSection,
        toggleProjectShowAll: window.toggleProjectShowAll,
        toggleMcpShowAll: window.toggleMcpShowAll,
        getChartConfig: (id) => chartConfigs[id],
        getShowAllProjects: () => showAllProjects,
        getShowAllMcpServers: () => showAllMcpServers
      };
    `);

    const api = fn(
      mockWindow,
      mockDocument,
      { defaults: { font: {}, elements: {}, plugins: {} }, register: () => {} },
      { createIcons: () => {} },
      async () => ({ json: async () => ({}) })
    );

    const assert = (cond, msg) => {
      if (!cond) throw new Error(msg);
    };

    assert(typeof api.toggleProjectShowAll === 'function', 'window.toggleProjectShowAll must be defined');
    assert(typeof api.toggleMcpShowAll === 'function', 'window.toggleMcpShowAll must be defined');

    let projectChangeCalls = [];
    mockWindow.handleProjectChange = (proj) => { projectChangeCalls.push(proj); };

    // 1. Project Cost Chart: 15 projects (Top 8 >= 1.5%, proj-09..15 < 1.5%)
    const projects15 = [];
    for (let i = 1; i <= 8; i++) {
      projects15.push({
        project: `proj-${String(i).padStart(2, '0')}`,
        cost: (17 - i) * 10,
        tokens: (17 - i) * 10000,
        sessions: i,
        percentage: 10
      });
    }
    for (let i = 9; i <= 15; i++) {
      projects15.push({
        project: `proj-${String(i).padStart(2, '0')}`,
        cost: 2.0 - (i - 9) * 0.1,
        tokens: 2000 - (i - 9) * 100,
        sessions: 1,
        percentage: 0.2
      });
    }
    const totalCost15 = projects15.reduce((a, b) => a + b.cost, 0);
    const projectPayload = { total_cost: totalCost15, projects: projects15, top_sessions: [] };

    // 1a. Default collapsed view (all)
    api.renderProjectCostSection(projectPayload, 'all');
    let pCfg = api.getChartConfig('projectCostChart');
    assert(pCfg, 'projectCostChart must be rendered');
    assert(pCfg.options.animation === false && pCfg.options.animations === false, 'Static chart animations must be false');
    let pLabels = pCfg.data.labels;
    assert(pLabels.length === 9, `Expected 9 bars (Top 8 + Other), got ${pLabels.length}: ${pLabels}`);
    assert(pLabels[8] === 'Other (7 projects)', `Expected 'Other (7 projects)', got ${pLabels[8]}`);
    assert(pCfg.data.datasets[0].borderColor[8] === '#475569', `Expected Other slate color #475569, got ${pCfg.data.datasets[0].borderColor[8]}`);
    assert(!elements.projectShowAllBtn.classList.contains('hidden'), '#projectShowAllBtn must be visible');
    assert(elements.projectShowAllBtn.textContent === 'Show all (15)', `Expected 'Show all (15)', got ${elements.projectShowAllBtn.textContent}`);
    assert(elements.projectCostChartInner.style.height === '260px', `Expected 260px height, got ${elements.projectCostChartInner.style.height}`);

    // Tooltip on Other bar uses rolled-up displayProjects entry, not raw projects[8]
    const otherRaw = pCfg.data.datasets[0].data[8];
    const tipOther = pCfg.options.plugins.tooltip.callbacks.label({ dataIndex: 8, raw: otherRaw });
    assert(tipOther.includes('7 sessions'), `Expected rolled-up 7 sessions in Other tooltip, got: ${tipOther}`);

    // 1b. Active project proj-14 is pinned in collapsed view
    api.renderProjectCostSection(projectPayload, 'proj-14');
    pCfg = api.getChartConfig('projectCostChart');
    pLabels = pCfg.data.labels;
    assert(pLabels.includes('proj-14'), 'Pinned active project proj-14 must appear in collapsed labels');
    assert(pLabels[pLabels.length - 1] === 'Other (6 projects)', `Expected 'Other (6 projects)' when proj-14 pinned, got ${pLabels[pLabels.length - 1]}`);
    const pinnedIdx = pLabels.indexOf('proj-14');
    assert(pCfg.data.datasets[0].borderColor[pinnedIdx] === '#ffffff', 'Pinned project must be highlighted');

    // 1c. Clicking Other bar calls toggleProjectShowAll(true) instead of handleProjectChange
    projectChangeCalls = [];
    pCfg.options.onClick(null, [{ index: pLabels.length - 1 }]);
    assert(projectChangeCalls.length === 0, `Clicking Other must NOT call handleProjectChange, got ${projectChangeCalls}`);
    assert(api.getShowAllProjects() === true, 'Clicking Other must set showAllProjects = true');

    // Expanded view checks (15 projects)
    pCfg = api.getChartConfig('projectCostChart');
    pLabels = pCfg.data.labels;
    assert(pLabels.length === 15, `Expected 15 projects when expanded, got ${pLabels.length}`);
    assert(elements.projectCostChartInner.style.height === '420px', `Expected 420px height for 15 projects, got ${elements.projectCostChartInner.style.height}`);
    assert(elements.projectShowAllBtn.textContent === 'Top 8 + Other', `Expected 'Top 8 + Other', got ${elements.projectShowAllBtn.textContent}`);

    // Re-render unfiltered to verify 15 distinct valid colors
    api.renderProjectCostSection(projectPayload, 'all');
    assert(api.getShowAllProjects() === true, 'SSE refresh must preserve showAllProjects = true');
    pCfg = api.getChartConfig('projectCostChart');
    const pBg = pCfg.data.datasets[0].backgroundColor;
    const pBorder = pCfg.data.datasets[0].borderColor;
    assert(pBg.length === 15 && pBorder.length === 15, 'Expected 15 colors');
    assert(pBg.every(c => typeof c === 'string' && !c.includes('undefined') && !c.endsWith(')cc')), `Invalid backgroundColor in ${JSON.stringify(pBg)}`);
    assert(new Set(pBorder).size === 15, `Expected 15 distinct borderColors, got ${new Set(pBorder).size}`);
    assert(new Set(pBg).size === 15, `Expected 15 distinct backgroundColors, got ${new Set(pBg).size}`);

    // Toggle back to collapsed
    api.toggleProjectShowAll();
    assert(api.getShowAllProjects() === false, 'toggleProjectShowAll() must collapse back to false');
    assert(api.getChartConfig('projectCostChart').data.labels.length === 9, 'Collapsed view must return to 9 bars');

    // 2. MCP Server Ecosystem: 12 servers (Top 6 >= 1.5%, server-07..12 < 1.5%)
    const mcp12 = [
      { server: 'very-long-mcp-server-ecosystem-name', calls: 300, tools: [{ tool: 't1', calls: 300, sessions: 5, error_rate: 0 }] },
      { server: 'srv-02', calls: 200, tools: [] },
      { server: 'srv-03', calls: 150, tools: [] },
      { server: 'srv-04', calls: 100, tools: [] },
      { server: 'srv-05', calls: 80, tools: [] },
      { server: 'srv-06', calls: 50, tools: [] },
      { server: 'srv-07', calls: 5, tools: [] },
      { server: 'srv-08', calls: 4, tools: [] },
      { server: 'srv-09', calls: 3, tools: [] },
      { server: 'srv-10', calls: 3, tools: [] },
      { server: 'srv-11', calls: 2, tools: [] },
      { server: 'srv-12', calls: 2, tools: [] }
    ];

    api.renderMcpSection(mcp12);
    let mCfg = api.getChartConfig('mcpServerChart');
    assert(mCfg, 'mcpServerChart must be rendered');
    assert(mCfg.options.animation === false && mCfg.options.animations === false, 'MCP chart animations must be false');
    let mLabels = mCfg.data.labels;
    assert(mLabels.length === 7, `Expected 7 bars (Top 6 + Other), got ${mLabels.length}: ${mLabels}`);
    assert(mLabels[6] === 'Other (6 servers)', `Expected 'Other (6 servers)', got ${mLabels[6]}`);
    assert(mCfg.data.datasets[0].borderColor[6] === '#475569', `Expected Other slate color #475569, got ${mCfg.data.datasets[0].borderColor[6]}`);
    assert(!elements.mcpShowAllBtn.classList.contains('hidden'), '#mcpShowAllBtn must be visible');
    assert(elements.mcpShowAllBtn.textContent === 'Show all (12)', `Expected 'Show all (12)', got ${elements.mcpShowAllBtn.textContent}`);
    assert(elements.mcpServerChartInner.style.height === '200px', `Expected 200px height, got ${elements.mcpServerChartInner.style.height}`);
    assert(!elements.mcpServerLegend.innerHTML.includes('max-w-[90px]'), '#mcpServerLegend must not clip at max-w-[90px]');
    assert(elements.mcpServerLegend.innerHTML.includes('min-w-0 flex-1 truncate'), '#mcpServerLegend must use min-w-0 flex-1 truncate');
    assert(elements.mcpServerLegend.innerHTML.includes('very-long-mcp-server-ecosystem-name'), 'Legend must contain full server name');
    assert(elements.mcpServerSelect.innerHTML.includes('srv-12'), '#mcpServerSelect must still include all 12 servers');

    // Expand MCP servers
    api.toggleMcpShowAll();
    assert(api.getShowAllMcpServers() === true, 'toggleMcpShowAll() must set showAllMcpServers = true');
    mCfg = api.getChartConfig('mcpServerChart');
    mLabels = mCfg.data.labels;
    assert(mLabels.length === 12, `Expected 12 servers when expanded, got ${mLabels.length}`);
    assert(elements.mcpServerChartInner.style.height === '336px', `Expected 336px height for 12 servers, got ${elements.mcpServerChartInner.style.height}`);
    assert(elements.mcpShowAllBtn.textContent === 'Top 6 + Other', `Expected 'Top 6 + Other', got ${elements.mcpShowAllBtn.textContent}`);

    const mBg = mCfg.data.datasets[0].backgroundColor;
    const mBorder = mCfg.data.datasets[0].borderColor;
    assert(mBg.length === 12 && mBorder.length === 12, 'Expected 12 MCP colors');
    assert(mBg.every(c => typeof c === 'string' && !c.includes('undefined') && !c.endsWith(')cc')), `Invalid MCP backgroundColor in ${JSON.stringify(mBg)}`);
    assert(mBorder.every(c => typeof c === 'string' && !c.includes('undefined')), `Invalid MCP borderColor in ${JSON.stringify(mBorder)}`);
    assert(new Set(mBorder).size === 12, `Expected 12 distinct MCP borderColors, got ${new Set(mBorder).size}`);
    assert(new Set(mBg).size === 12, `Expected 12 distinct MCP backgroundColors, got ${new Set(mBg).size}`);

    // SSE refresh preserves showAllMcpServers = true
    api.renderMcpSection(mcp12);
    assert(api.getShowAllMcpServers() === true, 'SSE refresh must preserve showAllMcpServers = true');
    assert(api.getChartConfig('mcpServerChart').data.labels.length === 12, 'Expanded MCP count must persist across SSE refresh');

    console.log(JSON.stringify({ status: 'ok', checks: 2 }));
    """

    res = subprocess.run(
        ["node", "-e", node_script], capture_output=True, text=True, cwd=Path.cwd()
    )
    assert res.returncode == 0, f"Node script failed: {res.stderr}"
    data = json.loads(res.stdout.strip().splitlines()[-1])
    assert data["status"] == "ok"
    assert data["checks"] == 2


def test_orchestrator_model_badges_and_family_js():
    """Verifies JS getModelTierClass precedence, getModelFamilyJs parity with pricing.py, and formatModelBadgeHtml ellipsis/XSS escaping."""
    from context_monitor.pricing import RAW_MODEL_DISPLAY_MAP, get_model_family

    parity_samples = [
        "",
        "Orchestrator",
        "Orchestrator (Neon)",
        "Orchestrator (Argon)",
        "Orchestrator (Carbon)",
        "Orchestrator (Helium)",
        "Gemini Helium (Orchestrator)",
        "Gemini Helium (High)",
        "Gemini Helium (XHigh)",
        "Gemini 4 Hydrogen (Orchestrator)",
        "Claude 3.7 Sonnet (Thinking)",
        "Gemini 4 Argon (Reasoning)",
        "Gemini 3.8 Flash (Tiered)",
        "  Gemini   3.1   Pro  (High) ",
        *RAW_MODEL_DISPLAY_MAP.keys(),
        *RAW_MODEL_DISPLAY_MAP.values(),
    ]
    expected_families_json = json.dumps(
        {sample: get_model_family(sample) for sample in parity_samples}
    )

    node_script = """
    const fs = require('fs');
    const code = fs.readFileSync('src/context_monitor/dashboard/static/script.js', 'utf8');
    const expectedFamilies = __EXPECTED_FAMILIES__;

    const fn = new Function('window', 'document', 'Chart', 'lucide', `
      ${code}
      return {
        getModelTierClass,
        getModelFamilyJs,
        formatModelBadgeHtml
      };
    `);

    const mockWindow = {
      location: { search: '' },
      addEventListener: () => {},
      history: { pushState: () => {} }
    };
    const mockDocument = {
      getElementById: () => null,
      querySelectorAll: () => [],
      addEventListener: () => {}
    };

    const api = fn(
      mockWindow,
      mockDocument,
      { defaults: { font: {}, elements: {}, plugins: {} }, register: () => {} },
      { createIcons: () => {} }
    );

    const assert = (cond, msg) => {
      if (!cond) throw new Error(msg);
    };

    // 1. Tier class precedence
    assert(api.getModelTierClass('Orchestrator (Neon)').includes('fuchsia'), 'Orchestrator (Neon) must be fuchsia');
    assert(!api.getModelTierClass('Orchestrator (Neon)').includes('emerald'), 'Orchestrator (Neon) must not fall back to emerald');
    assert(api.getModelTierClass('Orchestrator (Argon)').includes('cyan'), 'Orchestrator (Argon) must be cyan');
    assert(!api.getModelTierClass('Orchestrator (Argon)').includes('emerald'), 'Orchestrator (Argon) must not fall back to emerald');
    assert(api.getModelTierClass('Gemini Helium (High)').includes('teal'), 'Gemini Helium (High) must be teal');
    assert(api.getModelTierClass('Gemini Helium (Orchestrator)').includes('teal'), 'Gemini Helium (Orchestrator) must be teal');
    assert(!api.getModelTierClass('Gemini Helium (Orchestrator)').includes('emerald'), 'Helium Orchestrator must not fall back to emerald');
    assert(api.getModelTierClass('Gemini 4 Hydrogen (Orchestrator)').includes('sky'), 'Gemini 4 Hydrogen (Orchestrator) must be sky');
    assert(!api.getModelTierClass('Gemini 4 Hydrogen (Orchestrator)').includes('emerald'), 'Hydrogen Orchestrator must not fall back to emerald');
    assert(api.getModelTierClass('Orchestrator (Carbon)').includes('emerald'), 'Orchestrator (Carbon) must be emerald');
    assert(api.getModelTierClass('Orchestrator').includes('emerald'), 'Bare Orchestrator must be emerald');
    assert(api.getModelTierClass('Claude 3.7 Sonnet (Thinking)').includes('amber'), 'Claude 3.7 Sonnet (Thinking) must be amber');
    assert(!api.getModelTierClass('Claude 3.7 Sonnet (Thinking)').includes('cyan'), 'Claude 3.7 Sonnet (Thinking) must not be cyan');
    assert(api.getModelTierClass('Claude 4 Opus').includes('indigo'), 'Claude 4 Opus must be indigo');
    assert(api.getModelTierClass('Claude 3.5 Haiku').includes('purple'), 'Claude 3.5 Haiku must be purple');
    assert(api.getModelTierClass('GPT-4o').includes('amber'), 'GPT-4o must be amber');
    assert(api.getModelTierClass('DeepSeek Reasoning').includes('cyan'), 'DeepSeek Reasoning must be cyan');
    assert(api.getModelTierClass('inherit').includes('zinc'), 'inherit fallback must be zinc');

    // 2. getModelFamilyJs parity with pricing.py get_model_family
    for (const [sample, expected] of Object.entries(expectedFamilies)) {
      const actual = api.getModelFamilyJs(sample);
      assert(actual === expected, `Parity mismatch for "${sample}": JS=${actual} vs Python=${expected}`);
    }
    assert(api.getModelFamilyJs('Orchestrator (Neon)') === 'Gemini 4 Neon', `Neon orch family: ${api.getModelFamilyJs('Orchestrator (Neon)')}`);
    assert(api.getModelFamilyJs('Orchestrator (Argon)') === 'Gemini 4 Argon', `Argon orch family: ${api.getModelFamilyJs('Orchestrator (Argon)')}`);
    assert(api.getModelFamilyJs('Orchestrator (Carbon)') === 'Gemini 4 Carbon', `Carbon orch family: ${api.getModelFamilyJs('Orchestrator (Carbon)')}`);
    assert(api.getModelFamilyJs('Orchestrator') === 'Gemini 4 Carbon', `Bare orch family: ${api.getModelFamilyJs('Orchestrator')}`);
    assert(api.getModelFamilyJs('Gemini Helium (Orchestrator)') === 'Gemini Helium', `Helium orch family: ${api.getModelFamilyJs('Gemini Helium (Orchestrator)')}`);
    assert(api.getModelFamilyJs('model_placeholder_m556') === 'Gemini Helium', 'Placeholder m556');
    assert(api.getModelFamilyJs('model_placeholder_m562') === 'Gemini Helium', 'Placeholder m562');
    assert(api.getModelFamilyJs('Gemini 4 Hydrogen (Orchestrator)') === 'Gemini 4 Hydrogen', `Hydrogen orch family: ${api.getModelFamilyJs('Gemini 4 Hydrogen (Orchestrator)')}`);
    assert(api.getModelFamilyJs('gemini-pro-orchestrator-neon') === 'Gemini 4 Neon', 'Raw neon orch ID');
    assert(api.getModelFamilyJs('gemini-pro-orchestrator-argon') === 'Gemini 4 Argon', 'Raw argon orch ID');
    assert(api.getModelFamilyJs('gemini-pro-orchestrator') === 'Gemini 4 Carbon', 'Raw carbon orch ID');
    assert(api.getModelFamilyJs('model_placeholder_m537') === 'Gemini 4 Neon', 'Placeholder m537');
    assert(api.getModelFamilyJs('model_placeholder_m533') === 'Gemini 4 Neon', 'Placeholder m533');

    // 3. formatModelBadgeHtml ellipsis rendering & XSS escaping
    const truncatedHtml = api.formatModelBadgeHtml(
      'Orchestrator (Neon) → ... → Gemini 4 Hydrogen (Orchestrator)',
      'Orchestrator (Neon), Gemini 4 Argon (Medium), Gemini 4 Hydrogen (Orchestrator)'
    );
    assert(truncatedHtml.includes('fuchsia'), 'Truncated chain must style Neon badge fuchsia');
    assert(truncatedHtml.includes('sky'), 'Truncated chain must style Hydrogen badge sky');
    assert(!truncatedHtml.includes('border shrink-0" title="...">...'), 'Ellipsis must not be rendered as a bordered badge');
    assert(
      truncatedHtml.includes('<span class="text-slate-500 text-[10px] px-0.5" title="Orchestrator (Neon), Gemini 4 Argon (Medium), Gemini 4 Hydrogen (Orchestrator)">…</span>'),
      `Unexpected ellipsis markup: ${truncatedHtml}`
    );

    const xssHtml = api.formatModelBadgeHtml(
      '<script>alert(1)</script> → ... → <img src=x onerror=alert(1)>',
      '<script>evil()</script>'
    );
    assert(!xssHtml.includes('<script>'), 'Must HTML-escape <script> in model badge');
    assert(!xssHtml.includes('<img '), 'Must HTML-escape <img in model badge');
    assert(xssHtml.includes('&lt;script&gt;alert(1)&lt;/script&gt;'), 'Escaped model payload missing');
    assert(xssHtml.includes('title="&lt;script&gt;evil()&lt;/script&gt;"'), 'Escaped modelsUsed title missing');

    console.log(JSON.stringify({ status: 'ok', checks: 3 }));
    """.replace("__EXPECTED_FAMILIES__", expected_families_json)

    res = subprocess.run(
        ["node", "-e", node_script], capture_output=True, text=True, cwd=Path.cwd()
    )
    assert res.returncode == 0, f"Node script failed: {res.stderr}"
    data = json.loads(res.stdout.strip().splitlines()[-1])
    assert data["status"] == "ok"
    assert data["checks"] == 3


def test_conversation_explorer_model_search_filter_and_subagent_tracking():
    """Verifies Conversation Explorer #convModelFilter, subagent-aware search/auto-expand, parent-aware subagent tooltips, Top Cost Drivers badges, and Session Inspector transitions."""
    dashboard_dir = (
        Path(__file__).resolve().parent.parent / "src" / "context_monitor" / "dashboard"
    )
    html_content = (dashboard_dir / "templates" / "index.html").read_text(
        encoding="utf-8"
    )
    for required_token in (
        'id="convModelFilter"',
        'onchange="filterConversations()"',
        '<option value="">All Models</option>',
        'id="convFilterCount"',
    ):
        assert required_token in html_content, (
            f"Missing expected HTML token in index.html: {required_token}"
        )

    node_script = """
    const fs = require('fs');
    const code = fs.readFileSync('src/context_monitor/dashboard/static/script.js', 'utf8');

    function createMockElement(id = '') {
      let _html = '';
      const classes = new Set();
      if (id === 'convFilterCount') classes.add('hidden');
      return {
        id,
        className: '',
        textContent: '',
        title: '',
        value: '',
        style: {},
        children: [],
        get innerHTML() { return _html; },
        set innerHTML(val) {
          _html = String(val);
          if (_html === '') this.children = [];
        },
        appendChild(child) { this.children.push(child); },
        addEventListener: () => {},
        classList: {
          add(cls) { classes.add(cls); },
          remove(cls) { classes.delete(cls); },
          contains(cls) { return classes.has(cls); },
          toggle(cls, force) {
            if (force === undefined) {
              if (classes.has(cls)) classes.delete(cls); else classes.add(cls);
            } else if (force) {
              classes.add(cls);
            } else {
              classes.delete(cls);
            }
          }
        }
      };
    }

    const elements = {
      convSearch: createMockElement('convSearch'),
      convModelFilter: createMockElement('convModelFilter'),
      convFilterCount: createMockElement('convFilterCount'),
      convTableBody: createMockElement('convTableBody'),
      topCostDriversBody: createMockElement('topCostDriversBody'),
      topCostDriversSub: createMockElement('topCostDriversSub'),
      topCostScopeBadge: createMockElement('topCostScopeBadge'),
      topCostCountBadge: createMockElement('topCostCountBadge'),
      modalTitle: createMockElement('modalTitle'),
      modalSub: createMockElement('modalSub'),
      modalModel: createMockElement('modalModel'),
      modalTopConsumers: createMockElement('modalTopConsumers'),
      modalStepList: createMockElement('modalStepList')
    };

    const mockDocument = {
      getElementById: (id) => elements[id] || null,
      createElement: () => createMockElement(),
      querySelectorAll: () => [],
      addEventListener: () => {}
    };

    let sessionPayloads = {
      'sess-multi': {
        conversation: {
          id: 'sess-multi',
          title: 'Multi-switch Session',
          created_at: '2026-11-18 10:00',
          model_name: 'Orchestrator (Neon) → ... → Orchestrator (Neon)',
          models_used: 'Orchestrator (Neon), Gemini 4 Hydrogen (Orchestrator)'
        },
        steps: [
          { step_index: 1, activity: 'User Input', tool_or_source: 'Human', est_tokens: 100, model_name: null },
          { step_index: 2, activity: 'Planner', tool_or_source: 'Planner', est_tokens: 500, model_name: 'Orchestrator (Neon)' },
          { step_index: 3, activity: 'Planner', tool_or_source: 'Planner', est_tokens: 600, model_name: 'Gemini 4 Hydrogen (Orchestrator)' },
          { step_index: 4, activity: 'Planner', tool_or_source: 'Planner', est_tokens: 700, model_name: 'Orchestrator (Neon)' }
        ],
        top_consumers: []
      },
      'sess-single': {
        conversation: {
          id: 'sess-single',
          title: 'Single Step Model Session',
          created_at: '2026-11-18 11:00',
          model_name: 'Gemini Flash',
          models_used: 'Orchestrator (Neon)'
        },
        steps: [
          { step_index: 1, activity: 'Planner', tool_or_source: 'Planner', est_tokens: 300, model_name: 'Orchestrator (Neon)' }
        ],
        top_consumers: []
      }
    };

    const mockFetch = async (url) => {
      const id = String(url).split('/api/session/')[1].split('?')[0];
      return { json: async () => sessionPayloads[id] };
    };
    global.fetch = mockFetch;

    const mockWindow = {
      location: { search: '' },
      addEventListener: () => {},
      history: { pushState: () => {} },
      fetch: mockFetch
    };

    const fn = new Function('window', 'document', 'Chart', 'lucide', 'fetch', `
      ${code}
      return {
        renderConversations,
        populateConvModelFilter,
        filterConversations,
        toggleSubagents: window.toggleSubagents,
        renderProjectCostSection,
        inspectSession,
        getExpandedConvs: () => Array.from(expandedConvs)
      };
    `);

    const api = fn(
      mockWindow,
      mockDocument,
      { defaults: { font: {}, elements: {}, plugins: {} }, register: () => {} },
      { createIcons: () => {} },
      mockFetch
    );

    const assert = (cond, msg) => {
      if (!cond) throw new Error(msg);
    };

    (async () => {
      const sampleConversations = [
        {
          id: 'root-a',
          title: 'Execute Implementation Plan File',
          created_at: '2026-11-18 10:00',
          updated_at: '2026-11-18 10:30',
          model_name: 'Orchestrator (Neon) → Gemini 4 Hydrogen (Orchestrator)',
          models_used: 'Orchestrator (Neon), Gemini 4 Hydrogen (Orchestrator)',
          model_families: ['Gemini 4 Neon', 'Gemini 4 Hydrogen'],
          total_steps: 20,
          fleet_steps: 30,
          tokens: 50000,
          fleet_tokens: 75000,
          billed_cost: 1.25,
          fleet_cost: 2.00,
          subagent_count: 1,
          subagents: [
            {
              id: 'sub-1',
              title: 'DTO Migrator',
              subagent_role: 'Worker',
              depth: 1,
              model_name: 'Gemini 4 Hydrogen (Orchestrator)',
              models_used: 'Gemini 4 Hydrogen (Orchestrator)',
              model_families: ['Gemini 4 Hydrogen'],
              total_steps: 10,
              tokens: 25000,
              billed_cost: 0.75
            }
          ]
        },
        {
          id: 'root-b',
          title: 'Carbon Standalone',
          created_at: '2026-11-18 09:00',
          updated_at: '2026-11-18 09:15',
          model_name: 'Gemini 4 Carbon (Medium)',
          models_used: 'Gemini 4 Carbon (Medium)',
          model_families: ['Gemini 4 Carbon'],
          total_steps: 5,
          tokens: 10000,
          billed_cost: 0.25,
          subagent_count: 0,
          subagents: []
        },
        {
          id: 'root-c',
          title: 'Argon Campaign',
          created_at: '2026-11-18 08:00',
          updated_at: '2026-11-18 08:30',
          model_name: 'Orchestrator (Argon)',
          models_used: 'Orchestrator (Argon)',
          model_families: ['Gemini 4 Argon'],
          total_steps: 8,
          fleet_steps: 12,
          tokens: 12000,
          fleet_tokens: 18000,
          billed_cost: 0.40,
          fleet_cost: 0.60,
          subagent_count: 1,
          subagents: [
            {
              id: 'sub-2',
              title: 'Inherited Worker',
              subagent_role: 'Research',
              depth: 1,
              model_name: null,
              models_used: '',
              total_steps: 4,
              tokens: 6000,
              billed_cost: 0.20
            }
          ]
        }
      ];

      api.renderConversations(sampleConversations);

      // 1. #convModelFilter populated with unique models across roots + subagents
      const optHtml = elements.convModelFilter.innerHTML;
      assert(optHtml.includes('value="Orchestrator (Neon)"'), `Missing Orchestrator (Neon) option: ${optHtml}`);
      assert(optHtml.includes('value="Gemini 4 Hydrogen (Orchestrator)"'), `Missing Hydrogen option: ${optHtml}`);
      assert(optHtml.includes('value="Gemini 4 Carbon (Medium)"'), `Missing Carbon option: ${optHtml}`);
      assert(optHtml.includes('value="Orchestrator (Argon)"'), `Missing Argon option: ${optHtml}`);
      assert(!optHtml.includes('value="inherit"'), 'Must not include inherit in model filter options');
      assert(elements.convTableBody.children.length === 3, `Expected 3 root rows unfiltered, got ${elements.convTableBody.children.length}`);
      assert(elements.convFilterCount.classList.contains('hidden'), 'Filter count should be hidden when unfiltered <= 50');

      // 2. Selecting Gemini 4 Hydrogen (Orchestrator) matches Root A and renders fuchsia + sky badges and auto-expands sub-1
      elements.convModelFilter.value = 'Gemini 4 Hydrogen (Orchestrator)';
      api.filterConversations();
      assert(elements.convTableBody.children.length === 2, `Expected Root A + auto-expanded sub-1, got ${elements.convTableBody.children.length}`);
      const rootAHtml = elements.convTableBody.children[0].innerHTML;
      assert(rootAHtml.includes('Execute Implementation Plan File'), 'Matched row must be Root A');
      assert(rootAHtml.includes('fuchsia') && rootAHtml.includes('Orchestrator (Neon)'), 'Root A must render fuchsia Orchestrator (Neon) badge');
      assert(rootAHtml.includes('sky') && rootAHtml.includes('4 Hydrogen (Orchestrator)'), 'Root A must render sky 4 Hydrogen (Orchestrator) badge');
      assert(elements.convTableBody.children[1].innerHTML.includes('DTO Migrator'), 'Auto-expanded child row must show sub-1');
      assert(elements.convFilterCount.textContent.includes('Showing 1 of 3'), `Unexpected filter count: ${elements.convFilterCount.textContent}`);
      assert(!elements.convFilterCount.classList.contains('hidden'), 'Filter count must be visible when filter active');

      // Clearing filter restores collapsed state (expandedConvs not permanently mutated)
      elements.convModelFilter.value = '';
      api.filterConversations();
      assert(api.getExpandedConvs().length === 0, 'Auto-expand must not permanently mutate expandedConvs');
      assert(elements.convTableBody.children.length === 3, 'Clearing filter must collapse back to 3 root rows');

      // 3. Searching 'Hydrogen' matches Root A and auto-expands sub-1
      elements.convSearch.value = 'Hydrogen';
      api.filterConversations();
      assert(elements.convTableBody.children.length === 2, `Expected 2 rows on Hydrogen search, got ${elements.convTableBody.children.length}`);
      assert(elements.convTableBody.children[1].innerHTML.includes('DTO Migrator'), 'Sub-1 must be visible when searching Hydrogen');

      // 4. Searching 'DTO Migrator' matches Root A via its child subagent
      elements.convSearch.value = 'DTO Migrator';
      api.filterConversations();
      assert(elements.convTableBody.children.length === 2, `Expected 2 rows on DTO Migrator search, got ${elements.convTableBody.children.length}`);
      assert(elements.convTableBody.children[0].innerHTML.includes('Execute Implementation Plan File'), 'Parent Root A must match child title search');
      elements.convSearch.value = '';

      // 5. Missing/inherit subagent model resolves against parent with parent-aware tooltip
      api.toggleSubagents('root-c');
      const rootCRowIdx = elements.convTableBody.children.findIndex(tr => tr.innerHTML.includes('Argon Campaign'));
      assert(rootCRowIdx >= 0, 'Root C must be rendered');
      const inheritedSubHtml = elements.convTableBody.children[rootCRowIdx + 1].innerHTML;
      assert(inheritedSubHtml.includes('Inherited from Orchestrator (Argon)'), `Expected parent-aware tooltip on inherited subagent: ${inheritedSubHtml}`);
      assert(inheritedSubHtml.includes('cyan') && inheritedSubHtml.includes('Orchestrator (Argon)'), `Expected resolved parent badge on inherited subagent: ${inheritedSubHtml}`);

      // 6. Top Cost Drivers renders formatModelBadgeHtml instead of raw model_name
      api.renderProjectCostSection({
        total_cost: 5.0,
        projects: [],
        top_sessions: [
          {
            id: 'root-a',
            title: 'Plan Session',
            project: 'agy',
            model_name: 'Orchestrator (Neon) → ... → Gemini 4 Hydrogen (Orchestrator)',
            models_used: 'Orchestrator (Neon), Gemini 4 Argon (Medium), Gemini 4 Hydrogen (Orchestrator)',
            billed_cost: 5.0,
            local_cost: 5.0,
            subagent_count: 0,
            total_tokens: 10000
          }
        ]
      }, 'all');
      const driverHtml = elements.topCostDriversBody.children[0].innerHTML;
      assert(driverHtml.includes('fuchsia') && driverHtml.includes('sky'), `Top Cost Drivers must render tier-colored badges: ${driverHtml}`);
      assert(driverHtml.includes('title="Orchestrator (Neon), Gemini 4 Argon (Medium), Gemini 4 Hydrogen (Orchestrator)"'), `Top Cost Drivers ellipsis tooltip missing: ${driverHtml}`);

      // 7. inspectSession preserves sequential non-consecutive transitions & renders initial + switch banners
      await api.inspectSession('sess-multi');
      const modalModelHtml = elements.modalModel.innerHTML;
      assert((modalModelHtml.match(/Orchestrator \\(Neon\\)/g) || []).length >= 2, `Expected sequential Neon -> Hydrogen -> Neon in modalModel: ${modalModelHtml}`);
      assert((modalModelHtml.match(/→/g) || []).length === 2, `Expected 2 transition arrows in modalModel: ${modalModelHtml}`);
      const stepHtmls = elements.modalStepList.children.map(tr => tr.innerHTML);
      assert(stepHtmls.some(h => h.includes('Initial Model:') && h.includes('fuchsia')), `Expected initial model banner on first model-bearing step: ${JSON.stringify(stepHtmls)}`);
      assert(stepHtmls.some(h => h.includes('Model Switched to:') && h.includes('sky') && h.includes('4 Hydrogen (Orchestrator)')), `Expected badge-formatted switch banner to Hydrogen: ${JSON.stringify(stepHtmls)}`);

      // Single step model overrides stale conv.model_name
      await api.inspectSession('sess-single');
      assert(elements.modalModel.innerHTML.includes('Orchestrator (Neon)'), `Expected step model Orchestrator (Neon) in modalModel: ${elements.modalModel.innerHTML}`);
      assert(!elements.modalModel.innerHTML.includes('Gemini Flash'), `Stale conv.model_name must not override step model: ${elements.modalModel.innerHTML}`);

      console.log(JSON.stringify({ status: 'ok', checks: 7 }));
    })().catch(err => {
      console.error(err);
      process.exit(1);
    });
    """

    res = subprocess.run(
        ["node", "-e", node_script], capture_output=True, text=True, cwd=Path.cwd()
    )
    assert res.returncode == 0, f"Node script failed: {res.stderr}"
    data = json.loads(res.stdout.strip().splitlines()[-1])
    assert data["status"] == "ok"
    assert data["checks"] == 7


def test_dashboard_frontend_sse_coalescing_and_resilient_fetch():
    """Verifies SSE coalescing, Promise.allSettled partial rendering, fetchJson ok checks, Chart CDN guard, and DOMContentLoaded SSE sequencing."""
    dashboard_dir = (
        Path(__file__).resolve().parent.parent / "src" / "context_monitor" / "dashboard"
    )
    js_file = dashboard_dir / "static" / "script.js"
    js_content = js_file.read_text(encoding="utf-8")

    # Static invariants
    assert "setInterval" not in js_content, "Zero polling invariant: setInterval must not be used in script.js"
    assert "function fetchJson(" in js_content, "Expected fetchJson helper in script.js"
    assert "res.ok === false" in js_content, "Expected explicit res.ok === false guard in fetchJson"

    upsert_body = js_content.split("function upsertChart(existingChart, canvas, config) {")[1].split(
        "let allHotFiles"
    )[0]
    assert "typeof Chart === 'undefined'" in upsert_body, "upsertChart must guard missing Chart global"

    fetch_body = js_content.split("async function fetchDashboardData(")[1].split(
        "function renderQuotaSection("
    )[0]
    assert "Promise.allSettled(" in fetch_body, "fetchDashboardData must use Promise.allSettled"
    assert "Promise.all(" not in fetch_body, "fetchDashboardData must not use all-or-nothing Promise.all"
    assert "source === 'sse'" in fetch_body, "fetchDashboardData must distinguish SSE refreshes"
    assert "isDashboardFetchInFlight" in js_content
    assert "pendingSseRefresh" in js_content

    sse_body = js_content.split("function initLiveSyncSSE()")[1].split(
        "document.addEventListener('DOMContentLoaded'"
    )[0]
    assert "fetchDashboardData({ source: 'sse' })" in sse_body, (
        "SSE db_update handler must invoke fetchDashboardData({ source: 'sse' })"
    )

    dom_body = js_content.split("document.addEventListener('DOMContentLoaded'")[1]
    assert "fetchDashboardData().finally(" in dom_body, (
        "DOMContentLoaded must start initLiveSyncSSE() inside fetchDashboardData().finally(...)"
    )

    # Node simulated-DOM execution test (with Chart === undefined to verify CDN guard)
    node_script = """
    const fs = require('fs');
    const code = fs.readFileSync('src/context_monitor/dashboard/static/script.js', 'utf8');

    function createMockElement() {
      let _html = '';
      const classes = new Set();
      const attrs = {};
      return {
        textContent: '',
        value: '',
        title: '',
        style: {},
        className: '',
        options: [],
        children: [],
        appendChild(child) { this.children.push(child); },
        querySelector: () => null,
        querySelectorAll: () => [],
        getContext: () => ({}),
        setAttribute(k, v) { attrs[k] = String(v); },
        getAttribute(k) { return attrs[k]; },
        addEventListener: () => {},
        removeEventListener: () => {},
        get innerHTML() { return _html; },
        set innerHTML(val) {
          _html = val;
          if (val === '') this.children = [];
        },
        classList: {
          add(...c) { c.forEach(x => classes.add(x)); },
          remove(...c) { c.forEach(x => classes.delete(x)); },
          contains(c) { return classes.has(c); }
        }
      };
    }

    const mockElements = {
      tzLabel: createMockElement(),
      syncText: createMockElement(),
      liveSyncBadge: createMockElement(),
      kpiTokens: createMockElement(),
      kpiChars: createMockElement(),
      kpiConvs: createMockElement(),
      kpiDateRange: createMockElement(),
      kpiSteps: createMockElement(),
      kpiAvgSteps: createMockElement(),
      kpiTools: createMockElement(),
      kpiDuration: createMockElement(),
      kpiPairingSub: createMockElement(),
      kpiCost: createMockElement(),
      kpiBilledTokens: createMockElement(),
      streakCurrent: createMockElement(),
      streakLongest: createMockElement(),
      activeDaysCount: createMockElement(),
      heatmapOpsCount: createMockElement(),
      ghGrid: createMockElement(),
      ghMonthLabels: createMockElement(),
      convSearch: createMockElement(),
      convModelFilter: createMockElement(),
      convFilterCount: createMockElement(),
      convTableBody: createMockElement(),
      projectFilter: createMockElement(),
      hotFilesTableBody: createMockElement(),
      projectCostChart: createMockElement(),
      toolsChart: createMockElement(),
      mcpServerChart: createMockElement(),
    };
    mockElements.syncText.textContent = 'Live Sync: SSE Active';

    let omitSyncText = false;
    const docListeners = {};
    const mockDocument = {
      getElementById: (id) => {
        if (id === 'syncText' && omitSyncText) return null;
        return mockElements[id] || createMockElement();
      },
      createElement: () => createMockElement(),
      querySelectorAll: () => [],
      addEventListener: (evt, cb) => { docListeners[evt] = cb; }
    };

    const mockWindow = {
      location: { search: '', href: 'http://localhost:8765/', pathname: '/', hash: '' },
      addEventListener: () => {},
      history: { pushState: () => {} }
    };

    let ioCallback = null;
    const ioObserved = [];
    class MockIntersectionObserver {
      constructor(cb) {
        ioCallback = cb;
      }
      observe(el) {
        ioObserved.push(el);
      }
      disconnect() {}
    }
    global.IntersectionObserver = MockIntersectionObserver;

    let eventSourceCount = 0;
    const sseListeners = {};
    class MockEventSource {
      constructor(url) {
        this.url = url;
        eventSourceCount++;
      }
      addEventListener(evt, cb) { sseListeners[evt] = cb; }
      close() {}
    }
    global.EventSource = MockEventSource;

    const capturedErrors = [];
    const origConsoleError = console.error;
    console.error = (...args) => {
      capturedErrors.push(args.map(a => (a && a.message) ? a.message : String(a)).join(' '));
    };

    let deferNextFetch = false;
    let deferProjects = false;
    let pendingProjectsResolvers = [];
    let pendingByUrl = {};
    let pendingResolvers = [];
    let failTools500 = false;
    let failSummary500 = false;
    let streakVal = 2;
    let hotFilesName = 'alpha.py';
    const fetchUrls = [];

    function makeResponseForUrl(u) {
      if (u.includes('/api/projects')) {
        return { json: async () => ['proj-a'] };
      }
      if (u.includes('/api/summary')) {
        if (failSummary500) {
          return {
            ok: false,
            status: 500,
            json: async () => { throw new Error('Unexpected token < in HTML'); }
          };
        }
        return {
          ok: true,
          status: 200,
          json: async () => ({
            total_tokens: 42000,
            total_chars: 120000,
            total_convs: 3,
            total_steps: 10,
            avg_steps: 3.3,
            total_tools: 15,
            total_billed_cost: 1.25,
            total_billed_input_tokens: 30000,
            total_billed_output_tokens: 12000,
            timezone_label: 'UTC',
            models: [{ model_name: 'Gemini Pro', tokens: 42000 }],
            categories: [{ category: 'Execution', tokens: 42000 }],
            phases: [{ phase: 'execution', tokens: 42000 }]
          })
        };
      }
      if (u.includes('/api/tools')) {
        if (failTools500) {
          return {
            ok: false,
            status: 500,
            json: async () => { throw new Error('Unexpected token < in HTML'); }
          };
        }
        return { json: async () => [{ tool_name: 'read_file', total_calls: 5, is_mcp: false }] };
      }
      if (u.includes('/api/activity-matrix')) {
        return {
          json: async () => ({
            daily: { '2026-11-20': { steps: 7, tokens: 500, sessions: 1 } },
            streak: { current: streakVal, longest: streakVal, total_active_days: 5 },
            timezone_abbr: 'UTC'
          })
        };
      }
      if (u.includes('/api/conversations')) {
        return {
          json: async () => ([
            { id: 'c1', title: 'Healthy Conv', total_steps: 5, tokens: 1000, billed_cost: 0.1, subagent_count: 0, subagents: [] }
          ])
        };
      }
      if (u.includes('/api/cost-by-project')) {
        return { json: async () => ({ total_cost: 1.25, projects: [] }) };
      }
      if (u.includes('/api/hot-files')) {
        return {
          json: async () => ([
            { name: hotFilesName, path: `/repo/${hotFilesName}`, type: '.py', touches: 5, views: 3, edits: 2, sessions: 1, is_dir: false }
          ])
        };
      }
      if (u.includes('/api/workflow-roi')) {
        return {
          json: async () => ({
            bucket: 'medium',
            days: 30,
            project: 'all',
            has_backfilled_metrics: true,
            has_git_correlations: false,
            cohorts: [],
            goldfish_summary: {
              trees: 0, total_runs: 0, runs_per_tree: 0,
              cost_share_pct: 0, time_share_pct: 0,
              pass_count: 0, minor_only_count: 0, major_count: 0, blocked_count: 0, aborted_count: 0,
              round1_pass_rate: null, catch_rate: null, total_blockers: 0, total_majors: 0
            },
            work_mix_weekly: []
          })
        };
      }
      if (u.includes('/api/timeline') || u.includes('/api/mcp') || u.includes('/api/quota-resets')) {
        return { json: async () => [] };
      }
      return { json: async () => ({}) };
    }

    let customFetchHandler = null;
    const mockFetch = (url, opts) => {
      const u = String(url || '');
      fetchUrls.push(u);
      if (customFetchHandler) {
        const customRes = customFetchHandler(u, opts);
        if (customRes !== undefined) return customRes;
      }
      if (deferProjects && u.includes('/api/projects')) {
        return new Promise((resolve) => {
          pendingProjectsResolvers.push(() => resolve(makeResponseForUrl(u)));
        });
      }
      if (deferNextFetch && !u.includes('/api/projects')) {
        return new Promise((resolve) => {
          const resolver = () => resolve(makeResponseForUrl(u));
          pendingResolvers.push(resolver);
          const key = u.split('?')[0];
          if (!pendingByUrl[key]) pendingByUrl[key] = [];
          pendingByUrl[key].push(resolver);
        });
      }
      return Promise.resolve(makeResponseForUrl(u));
    };

    const fn = new Function('window', 'document', 'Chart', 'lucide', 'fetch', `
      ${code}
      return {
        upsertChart,
        fetchJson,
        fetchDashboardData,
        initLiveSyncSSE,
        handleProjectChange: window.handleProjectChange,
        refreshTier2Endpoint: typeof refreshTier2Endpoint === 'function' ? refreshTier2Endpoint : null,
        initTier2VisibilityObserver: typeof initTier2VisibilityObserver === 'function' ? initTier2VisibilityObserver : null,
        getVisibleTier2Keys: () => (typeof visibleTier2Keys !== 'undefined' ? Array.from(visibleTier2Keys) : []),
        getStaleTier2Keys: () => (typeof staleTier2Keys !== 'undefined' ? Array.from(staleTier2Keys) : []),
        getAbortController: () => dashboardAbortController,
        getIsInFlight: () => isDashboardFetchInFlight,
        getPendingSse: () => pendingSseRefresh
      };
    `);

    const api = fn(mockWindow, mockDocument, undefined, { createIcons: () => {} }, mockFetch);

    async function flush() {
      for (let i = 0; i < 6; i++) {
        await Promise.resolve();
      }
      await new Promise(r => setTimeout(r, 15));
    }

    async function runTests() {
      // 1. Guarded upsertChart when Chart is undefined
      const chartRes = api.upsertChart(null, createMockElement(), { type: 'bar', data: { labels: [], datasets: [] } });
      if (chartRes !== null) {
        throw new Error(`Expected upsertChart to return null when Chart is undefined, got ${chartRes}`);
      }

      // 2. SSE coalescing + progressive render + tiered SSE refresh (10 initial + 4 Tier 1 = 14)
      deferNextFetch = true;
      pendingByUrl = {};
      fetchUrls.length = 0;
      const pInitial = api.fetchDashboardData();
      const ctrl1 = api.getAbortController();
      if (!ctrl1 || ctrl1.signal.aborted) throw new Error('Expected active AbortController for initial fetch');
      if (!api.getIsInFlight()) throw new Error('Expected isDashboardFetchInFlight === true while pending');
      if (fetchUrls.length !== 10) throw new Error(`Expected 10 initial fetches, got ${fetchUrls.length}`);
      const initConvUrl = fetchUrls.find(u => u.includes('/api/conversations'));
      if (!initConvUrl || !initConvUrl.includes('include_subagents=0')) {
        throw new Error(`Expected initial /api/conversations to include include_subagents=0, got ${initConvUrl}`);
      }

      // Progressive render: resolve conversations and activity-matrix while /api/summary stays pending
      streakVal = 5;
      (pendingByUrl['/api/conversations'] || []).splice(0).forEach(r => r());
      (pendingByUrl['/api/activity-matrix'] || []).splice(0).forEach(r => r());
      await flush();
      if (mockElements.convTableBody.children.length !== 1) {
        throw new Error(`Expected #convTableBody painted before /api/summary resolved, got ${mockElements.convTableBody.children.length}`);
      }
      if (mockElements.streakCurrent.textContent !== '5 days') {
        throw new Error(`Expected #streakCurrent painted before /api/summary resolved, got ${mockElements.streakCurrent.textContent}`);
      }
      if (mockElements.kpiConvs.textContent === '3') {
        throw new Error('Expected /api/summary KPIs still unpainted while /api/summary is pending');
      }

      await api.fetchDashboardData({ source: 'sse' });
      await api.fetchDashboardData({ source: 'sse' });
      if (ctrl1.signal.aborted) throw new Error('SSE refresh must NOT abort in-flight fetchDashboardData()');
      if (fetchUrls.length !== 10) throw new Error(`Coalesced SSE must not start concurrent fetches while in-flight, got ${fetchUrls.length}`);
      if (!api.getPendingSse()) throw new Error('Expected pendingSseRefresh === true');

      // Resolve remaining initial fetches -> triggers exactly one coalesced Tier 1 follow-up refresh (4 more fetches -> 14 total)
      deferNextFetch = false;
      streakVal = 2;
      pendingResolvers.splice(0, pendingResolvers.length).forEach(r => r());
      await pInitial;
      await flush();

      if (fetchUrls.length !== 14) {
        throw new Error(`Expected exactly 14 total fetches (10 initial + 4 Tier 1 SSE follow-up), got ${fetchUrls.length}: ${JSON.stringify(fetchUrls)}`);
      }
      if (api.getIsInFlight() || api.getPendingSse()) {
        throw new Error('Expected in-flight and pending SSE flags cleared after coalesced follow-up settled');
      }

      // 2b. IntersectionObserver reveals stale Tier 2 anchor -> triggers 1 targeted fetch, hiding removes it
      if (!api.initTier2VisibilityObserver) {
        throw new Error('Expected initTier2VisibilityObserver to be defined');
      }
      api.initTier2VisibilityObserver();
      if (typeof ioCallback !== 'function') {
        throw new Error('Expected IntersectionObserver callback to be registered');
      }
      const beforeIoFetches = fetchUrls.length;
      hotFilesName = 'revealed.py';
      ioCallback([{ target: mockElements.hotFilesTableBody, isIntersecting: true }]);
      await flush();
      if (fetchUrls.length !== beforeIoFetches + 1 || !fetchUrls[fetchUrls.length - 1].includes('/api/hot-files')) {
        throw new Error(`Expected 1 targeted /api/hot-files fetch on reveal, got ${JSON.stringify(fetchUrls.slice(beforeIoFetches))}`);
      }
      if (!api.getVisibleTier2Keys().includes('hotFiles')) {
        throw new Error(`Expected hotFiles in visibleTier2Keys, got ${JSON.stringify(api.getVisibleTier2Keys())}`);
      }
      ioCallback([{ target: mockElements.hotFilesTableBody, isIntersecting: false }]);
      if (api.getVisibleTier2Keys().includes('hotFiles')) {
        throw new Error(`Expected hotFiles removed from visibleTier2Keys when not intersecting, got ${JSON.stringify(api.getVisibleTier2Keys())}`);
      }
      const beforeHiddenSseFetches = fetchUrls.length;
      await api.fetchDashboardData({ source: 'sse' });
      await flush();
      if (fetchUrls.length !== beforeHiddenSseFetches + 4) {
        throw new Error(`Expected subsequent SSE refresh to skip hidden Tier 2 anchor (4 fetches), got ${fetchUrls.length - beforeHiddenSseFetches}`);
      }

      // 2c. Stale refreshTier2Endpoint response from prior project is discarded after handleProjectChange()
      if (!api.refreshTier2Endpoint) {
        throw new Error('Expected refreshTier2Endpoint to be defined');
      }
      let resolveStaleHotFiles = null;
      const beforeStaleTest = mockElements.hotFilesTableBody.children.length;
      customFetchHandler = (u) => {
        if (u.includes('/api/hot-files') && !u.includes('project=proj-b')) {
          return new Promise((resolve) => {
            resolveStaleHotFiles = () => resolve({
              ok: true,
              status: 200,
              json: async () => ([{ name: 'STALE_OLD_PROJECT.py', path: '/old/STALE_OLD_PROJECT.py', type: '.py', touches: 99, views: 1, edits: 1, sessions: 1, is_dir: false }])
            });
          });
        }
        return undefined;
      };
      const stalePromise = api.refreshTier2Endpoint('hotFiles');
      hotFilesName = 'new_project.py';
      api.handleProjectChange('proj-b', false);
      await flush();
      if (!resolveStaleHotFiles) {
        throw new Error('Expected stale /api/hot-files request to be captured');
      }
      resolveStaleHotFiles();
      await stalePromise;
      await flush();
      customFetchHandler = null;
      const renderedHtml = mockElements.hotFilesTableBody.children.map(c => c.innerHTML).join('');
      if (renderedHtml.includes('STALE_OLD_PROJECT.py')) {
        throw new Error('Stale refreshTier2Endpoint response from prior project must be discarded');
      }
      if (!renderedHtml.includes('new_project.py') && beforeStaleTest >= 0) {
        throw new Error(`Expected new_project.py rendered after project switch, got: ${renderedHtml}`);
      }

      // 3. User-initiated fetch DOES abort prior in-flight controller
      deferNextFetch = true;
      const pUser1 = api.fetchDashboardData();
      const ctrlA = api.getAbortController();
      const pUser2 = api.fetchDashboardData();
      const ctrlB = api.getAbortController();
      if (!ctrlA.signal.aborted) throw new Error('Expected user-initiated fetch to abort prior in-flight controller');
      if (ctrlB.signal.aborted || ctrlA === ctrlB) throw new Error('Expected new controller to remain active');
      deferNextFetch = false;
      pendingResolvers.splice(0, pendingResolvers.length).forEach(r => r());
      await Promise.all([pUser1, pUser2]);
      await flush();

      // 4. Non-summary HTTP 500 does not block healthy sections
      failTools500 = true;
      capturedErrors.length = 0;
      await api.fetchDashboardData();
      failTools500 = false;
      if (!mockElements.kpiConvs.textContent.includes('3')) {
        throw new Error(`Expected healthy KPIs rendered despite /api/tools 500, got kpiConvs=${mockElements.kpiConvs.textContent}`);
      }
      if (mockElements.streakCurrent.textContent !== '2 days') {
        throw new Error(`Expected healthy heatmap rendered despite /api/tools 500, got ${mockElements.streakCurrent.textContent}`);
      }
      if (mockElements.convTableBody.children.length !== 1) {
        throw new Error(`Expected healthy conversations rendered despite /api/tools 500, got ${mockElements.convTableBody.children.length}`);
      }
      if (!capturedErrors.some(e => e.includes('/api/tools'))) {
        throw new Error(`Expected console.error for /api/tools 500, got ${JSON.stringify(capturedErrors)}`);
      }

      // 5. /api/summary HTTP 500 sets subtle #syncText warning while rendering other endpoints, then recovers
      mockElements.syncText.textContent = 'Live Sync: SSE Active';
      failSummary500 = true;
      streakVal = 9;
      await api.fetchDashboardData();
      if (mockElements.streakCurrent.textContent !== '9 days') {
        throw new Error(`Expected heatmap to still update when /api/summary fails, got ${mockElements.streakCurrent.textContent}`);
      }
      if (mockElements.syncText.textContent === 'Live Sync: SSE Active' || !mockElements.syncText.textContent) {
        throw new Error(`Expected subtle #syncText warning on /api/summary failure, got "${mockElements.syncText.textContent}"`);
      }

      failSummary500 = false;
      await api.fetchDashboardData();
      if (mockElements.syncText.textContent !== 'Live Sync: SSE Active') {
        throw new Error(`Expected #syncText restored to 'Live Sync: SSE Active' on recovery, got "${mockElements.syncText.textContent}"`);
      }

      // Defensive DOM check when #syncText is omitted
      omitSyncText = true;
      failSummary500 = true;
      await api.fetchDashboardData();
      failSummary500 = false;
      await api.fetchDashboardData();
      omitSyncText = false;

      // 6. DOMContentLoaded runs /api/projects concurrently without blocking fetchDashboardData,
      // and starts initLiveSyncSSE() strictly after fetchDashboardData() settles
      if (typeof docListeners['DOMContentLoaded'] !== 'function') {
        throw new Error('Expected DOMContentLoaded listener registered');
      }
      eventSourceCount = 0;
      deferProjects = true;
      deferNextFetch = true;
      fetchUrls.length = 0;
      const domP = docListeners['DOMContentLoaded']();
      await flush();
      if (!fetchUrls.some(u => u.includes('/api/projects'))) {
        throw new Error('Expected DOMContentLoaded to launch /api/projects');
      }
      if (!fetchUrls.some(u => u.includes('/api/summary'))) {
        throw new Error('Expected fetchDashboardData to start concurrently without waiting for /api/projects');
      }
      if (eventSourceCount !== 0) {
        throw new Error(`Expected initLiveSyncSSE NOT started before initial fetch settles, got count=${eventSourceCount}`);
      }
      deferNextFetch = false;
      pendingResolvers.splice(0, pendingResolvers.length).forEach(r => r());
      await flush();
      if (eventSourceCount !== 1) {
        throw new Error(`Expected initLiveSyncSSE started once after initial fetch settles (even while /api/projects is pending), got count=${eventSourceCount}`);
      }
      deferProjects = false;
      pendingProjectsResolvers.splice(0, pendingProjectsResolvers.length).forEach(r => r());
      await domP;
      await flush();

      console.error = origConsoleError;
      console.log(JSON.stringify({ status: 'ok', totalFetches: fetchUrls.length, eventSourceCount }));
    }

    runTests().catch(err => {
      console.error = origConsoleError;
      console.error(err);
      process.exit(1);
    });
    """

    res = subprocess.run(
        ["node", "-e", node_script], capture_output=True, text=True, cwd=Path.cwd()
    )
    assert res.returncode == 0, f"Node script failed: {res.stderr}\nstdout: {res.stdout}"
    data = json.loads(res.stdout.strip().splitlines()[-1])
    assert data["status"] == "ok"
    assert data["eventSourceCount"] == 1


def test_dashboard_frontend_lazy_subagent_expand_and_search():
    """Verifies lazy subagent search/model filtering, single-flight expand, cache preservation, error retry guard, and deferred Chart init."""
    node_script = """
    const fs = require('fs');
    const code = fs.readFileSync('src/context_monitor/dashboard/static/script.js', 'utf8');

    function createMockElement(id = '') {
      let _html = '';
      const classes = new Set();
      return {
        id,
        className: '',
        textContent: '',
        title: '',
        value: '',
        style: {},
        children: [],
        getContext: () => ({}),
        get innerHTML() { return _html; },
        set innerHTML(val) {
          _html = String(val);
          if (_html === '') this.children = [];
        },
        appendChild(child) { this.children.push(child); },
        addEventListener: () => {},
        classList: {
          add(cls) { classes.add(cls); },
          remove(cls) { classes.delete(cls); },
          contains(cls) { return classes.has(cls); }
        }
      };
    }

    const elements = {
      convSearch: createMockElement('convSearch'),
      convModelFilter: createMockElement('convModelFilter'),
      convFilterCount: createMockElement('convFilterCount'),
      convTableBody: createMockElement('convTableBody'),
    };
    const mockDocument = {
      getElementById: (id) => elements[id] || null,
      createElement: () => createMockElement(),
      querySelectorAll: () => [],
      addEventListener: () => {}
    };
    const mockWindow = {
      location: { search: '' },
      addEventListener: () => {},
      history: { pushState: () => {} }
    };

    let subagentFetchCount = 0;
    let subagentFetchUrls = [];
    let shouldFailSubagents = false;
    let pendingSubagentResolve = null;

    const mockFetch = (url) => {
      const u = String(url || '');
      if (u.includes('/subagents')) {
        subagentFetchCount++;
        subagentFetchUrls.push(u);
        if (shouldFailSubagents) {
          return Promise.resolve({
            ok: false,
            status: 500,
            json: async () => { throw new Error('HTTP 500'); }
          });
        }
        return new Promise((resolve) => {
          pendingSubagentResolve = () => resolve({
            ok: true,
            status: 200,
            json: async () => ([
              {
                id: 'sub-a',
                title: 'Auth Migrator',
                subagent_role: 'Worker',
                depth: 1,
                model_name: 'Claude Sonnet 4',
                models_used: 'Claude Sonnet 4',
                total_steps: 4,
                tokens: 12000,
                billed_cost: 0.40
              },
              {
                id: 'sub-b',
                title: 'DTO Migrator',
                subagent_role: 'Worker',
                depth: 1,
                model_name: 'Claude Sonnet 4',
                models_used: 'Claude Sonnet 4',
                total_steps: 6,
                tokens: 18000,
                billed_cost: 0.60
              }
            ])
          });
        });
      }
      return Promise.resolve({ ok: true, status: 200, json: async () => [] });
    };

    const origConsoleError = console.error;
    console.error = () => {};

    // Evaluate with Chart === undefined to test deferred Chart initialization
    const fn = new Function('window', 'document', 'lucide', 'fetch', `
      ${code}
      return {
        renderConversations,
        filterConversations,
        toggleSubagents: window.toggleSubagents,
        retryConversationSubagents: window.retryConversationSubagents,
        ensureChartInitialized: typeof ensureChartInitialized === 'function' ? ensureChartInitialized : null,
        upsertChart,
        getAllConversations: () => allConversations,
        getLoadedCache: () => (typeof loadedSubagentsCache !== 'undefined' ? loadedSubagentsCache : null)
      };
    `);

    const api = fn(mockWindow, mockDocument, { createIcons: () => {} }, mockFetch);

    async function flush() {
      for (let i = 0; i < 6; i++) {
        await Promise.resolve();
      }
      await new Promise(r => setTimeout(r, 10));
    }

    async function runTests() {
      // 1. Subagent model filter, search auto-expand, single-flight lazy fetch, and cache preservation
      const makeSummaryRoot = () => ({
        id: 'root-lazy',
        title: 'Main Campaign',
        created_at: '2026-11-20 10:00',
        updated_at: '2026-11-20 10:30',
        model_name: 'Gemini 4 Carbon (Medium)',
        models_used: 'Gemini 4 Carbon (Medium)',
        total_steps: 10,
        fleet_steps: 20,
        tokens: 50000,
        fleet_tokens: 80000,
        billed_cost: 1.00,
        fleet_cost: 2.00,
        subagent_count: 2,
        subagents: [],
        subagents_loaded: false,
        subagent_models: ['Claude Sonnet 4'],
        subagent_search_index: 'auth migrator | dto migrator | worker | claude sonnet 4 | anthropic'
      });

      api.renderConversations([makeSummaryRoot()]);
      if (!elements.convModelFilter.innerHTML.includes('Claude Sonnet 4')) {
        throw new Error(`Expected #convModelFilter to include subagent model Claude Sonnet 4, got: ${elements.convModelFilter.innerHTML}`);
      }

      // Search matches subagent_search_index -> auto-expands and shows loading row while single-flight fetch is pending
      elements.convSearch.value = 'DTO Migrator';
      api.filterConversations();
      api.filterConversations(); // second render while in-flight must NOT fire a duplicate request
      if (subagentFetchCount !== 1) {
        throw new Error(`Expected exactly 1 single-flight subagent fetch, got ${subagentFetchCount}`);
      }
      if (!subagentFetchUrls[0].includes('/api/conversations/root-lazy/subagents')) {
        throw new Error(`Unexpected subagent URL: ${subagentFetchUrls[0]}`);
      }
      const loadingHtml = elements.convTableBody.children.map(c => c.innerHTML).join('');
      if (!loadingHtml.toLowerCase().includes('loading')) {
        throw new Error(`Expected loading row while subagents fetch is pending, got: ${loadingHtml}`);
      }

      pendingSubagentResolve();
      await flush();

      const expandedHtml = elements.convTableBody.children.map(c => c.innerHTML).join('');
      if (!expandedHtml.includes('Auth Migrator') || !expandedHtml.includes('DTO Migrator')) {
        throw new Error(`Expected loaded child subagent rows rendered, got: ${expandedHtml}`);
      }

      // SSE renderConversations with unchanged signature preserves cached subagents without re-fetching
      api.renderConversations([makeSummaryRoot()]);
      await flush();
      if (subagentFetchCount !== 1) {
        throw new Error(`Expected cache hit with 0 extra fetches on unchanged SSE update, got ${subagentFetchCount}`);
      }
      const afterSseHtml = elements.convTableBody.children.map(c => c.innerHTML).join('');
      if (!afterSseHtml.includes('DTO Migrator')) {
        throw new Error(`Expected cached subagents preserved after SSE update, got: ${afterSseHtml}`);
      }

      // 2. Error non-looping guard and window.retryConversationSubagents
      subagentFetchCount = 0;
      subagentFetchUrls = [];
      shouldFailSubagents = true;
      const errRoot = {
        id: 'root-err',
        title: 'Failing Campaign',
        total_steps: 5,
        fleet_steps: 8,
        tokens: 10000,
        fleet_tokens: 15000,
        billed_cost: 0.50,
        fleet_cost: 0.90,
        subagent_count: 1,
        subagents: [],
        subagents_loaded: false,
        subagent_models: [],
        subagent_search_index: 'broken worker'
      };
      elements.convSearch.value = '';
      api.renderConversations([errRoot]);
      api.toggleSubagents('root-err');
      await flush();
      if (subagentFetchCount !== 1) {
        throw new Error(`Expected 1 fetch on initial expand failure, got ${subagentFetchCount}`);
      }
      const errHtml = elements.convTableBody.children.map(c => c.innerHTML).join('');
      if (!errHtml.includes('retryConversationSubagents')) {
        throw new Error(`Expected retry button calling retryConversationSubagents, got: ${errHtml}`);
      }
      // Re-rendering must NOT loop fetches
      api.filterConversations();
      await flush();
      if (subagentFetchCount !== 1) {
        throw new Error(`Expected no retry loop on re-render after error, got ${subagentFetchCount}`);
      }

      // Explicit retry clears error flag and refetches cleanly
      shouldFailSubagents = false;
      if (typeof api.retryConversationSubagents !== 'function') {
        throw new Error('Expected window.retryConversationSubagents to be defined');
      }
      api.retryConversationSubagents('root-err');
      await flush();
      if (subagentFetchCount !== 2) {
        throw new Error(`Expected retryConversationSubagents to trigger refetch (count=2), got ${subagentFetchCount}`);
      }
      pendingSubagentResolve();
      await flush();

      // 3. Deferred Chart initialization: Chart was undefined at eval time; assigning now must disable animations and register plugin once
      if (typeof api.ensureChartInitialized !== 'function') {
        throw new Error('Expected ensureChartInitialized to be defined');
      }
      const registeredPlugins = [];
      function MockChart(ctx, cfg) {
        this.config = cfg;
        this.data = cfg.data;
        this.options = cfg.options;
        this.update = () => {};
        this.destroy = () => {};
      }
      MockChart.defaults = {};
      MockChart.register = (p) => { registeredPlugins.push(p && p.id); };
      global.Chart = MockChart;

      api.ensureChartInitialized();
      api.upsertChart(null, createMockElement('c'), { type: 'bar', data: { labels: [], datasets: [] } });
      if (MockChart.defaults.animation !== false || MockChart.defaults.animations !== false) {
        throw new Error(`Expected Chart.defaults animations disabled, got ${JSON.stringify(MockChart.defaults)}`);
      }
      const qCount = registeredPlugins.filter(id => id === 'quotaResetLines').length;
      if (qCount !== 1) {
        throw new Error(`Expected quotaResetLinesPlugin registered exactly once, got ${JSON.stringify(registeredPlugins)}`);
      }
      delete global.Chart;

      console.error = origConsoleError;
      console.log(JSON.stringify({ status: 'ok', registeredPlugins }));
    }

    runTests().catch(err => {
      console.error = origConsoleError;
      console.error(err);
      process.exit(1);
    });
    """

    res = subprocess.run(
        ["node", "-e", node_script], capture_output=True, text=True, cwd=Path.cwd()
    )
    assert res.returncode == 0, f"Node script failed: {res.stderr}\nstdout: {res.stdout}"
    data = json.loads(res.stdout.strip().splitlines()[-1])
    assert data["status"] == "ok"


def test_query_quota_resets_timezone_and_scope(tmp_path: Path):
    """Verifies query_quota_resets handles timezone conversion, scopes, bucket labels, and edge cases."""
    import sqlite3 as _sqlite3

    # 1. None connection and missing table return [] gracefully
    assert api_routes.query_quota_resets(None) == []
    legacy_conn = _sqlite3.connect(":memory:")
    try:
        assert api_routes.query_quota_resets(legacy_conn) == []
    finally:
        legacy_conn.close()

    # 2. Seed events across weekly and 5h buckets
    db_file = tmp_path / "resets_api.db"
    init_db(db_file)
    with get_db_connection(db_file) as conn:
        insert_quota_reset_events(
            conn,
            [
                {
                    "bucket_id": "gemini-weekly",
                    "group_name": "Gemini Models",
                    "window": "weekly",
                    "event_type": "early_reset",
                    "reset_at": "2026-11-26T02:15:00+00:00",
                    "detected_at": "2026-11-26T02:16:00+00:00",
                    "old_remaining_fraction": 0.42,
                    "new_remaining_fraction": 1.0,
                    "delta_fraction": 0.58,
                    "old_reset_time": "2026-11-30T20:00:00Z",
                    "new_reset_time": "2026-12-03T02:15:00Z",
                    "source": "python",
                },
                {
                    "bucket_id": "gemini-5h",
                    "group_name": "Gemini Models",
                    "window": "5h",
                    "event_type": "scheduled",
                    "reset_at": "2026-11-26T10:00:00+00:00",
                    "detected_at": "2026-11-26T10:05:00+00:00",
                    "old_remaining_fraction": 0.15,
                    "new_remaining_fraction": 1.0,
                    "delta_fraction": 0.85,
                    "old_reset_time": "2026-11-26T10:00:00Z",
                    "new_reset_time": "2026-11-26T15:00:00Z",
                    "source": "sidecar",
                },
                {
                    "bucket_id": "3p-5h",
                    "group_name": "Claude and GPT models",
                    "window": "5h",
                    "event_type": "top_up",
                    "reset_at": "2026-11-26T12:30:00+00:00",
                    "detected_at": "2026-11-26T12:30:00+00:00",
                    "old_remaining_fraction": 0.30,
                    "new_remaining_fraction": 0.55,
                    "delta_fraction": 0.25,
                    "old_reset_time": "2026-11-26T16:00:00Z",
                    "new_reset_time": "2026-11-26T16:00:00Z",
                    "source": "python",
                },
            ],
        )

        # Scope = all in America/Chicago (UTC-6 in late November)
        all_rows = api_routes.query_quota_resets(conn, tz="America/Chicago", scope="all")
        assert len(all_rows) == 3

        expected_keys = {
            "id",
            "bucket_id",
            "bucket_label",
            "group_name",
            "window",
            "is_weekly",
            "event_type",
            "reset_at",
            "detected_at",
            "day",
            "local_time",
            "local_datetime",
            "old_remaining_fraction",
            "new_remaining_fraction",
            "delta_fraction",
            "old_remaining_pct",
            "new_remaining_pct",
            "old_reset_time",
            "new_reset_time",
            "source",
        }
        for item in all_rows:
            assert set(item.keys()) == expected_keys

        weekly_item = all_rows[0]
        assert weekly_item["bucket_id"] == "gemini-weekly"
        assert weekly_item["bucket_label"] == "Gemini Weekly"
        assert weekly_item["is_weekly"] is True
        assert weekly_item["event_type"] == "early_reset"
        assert weekly_item["day"] == "2026-11-25"
        assert weekly_item["local_time"] == "20:15"
        assert weekly_item["local_datetime"].startswith("2026-11-25 20:15")
        assert weekly_item["old_remaining_pct"] == 42.0
        assert weekly_item["new_remaining_pct"] == 100.0

        g5_item = all_rows[1]
        assert g5_item["bucket_id"] == "gemini-5h"
        assert g5_item["bucket_label"] == "Gemini 5-Hour"
        assert g5_item["is_weekly"] is False
        assert g5_item["day"] == "2026-11-26"
        assert g5_item["local_time"] == "04:00"
        assert g5_item["old_remaining_pct"] == 15.0
        assert g5_item["new_remaining_pct"] == 100.0

        p5_item = all_rows[2]
        assert p5_item["bucket_id"] == "3p-5h"
        assert p5_item["bucket_label"] == "3P 5-Hour"
        assert p5_item["is_weekly"] is False
        assert p5_item["event_type"] == "top_up"
        assert p5_item["old_remaining_pct"] == 30.0
        assert p5_item["new_remaining_pct"] == 55.0

        # Scope = weekly returns only weekly events
        weekly_only = api_routes.query_quota_resets(conn, tz="America/Chicago", scope="weekly")
        assert [r["bucket_id"] for r in weekly_only] == ["gemini-weekly"]

        # Scope = 5h returns only 5h events
        five_h_only = api_routes.query_quota_resets(conn, tz="America/Chicago", scope="5h")
        assert [r["bucket_id"] for r in five_h_only] == ["gemini-5h", "3p-5h"]

        # Unknown/empty scope falls back to all
        assert len(api_routes.query_quota_resets(conn, tz="America/Chicago", scope="unknown")) == 3

        # bucket_id & limit filters
        assert [r["bucket_id"] for r in api_routes.query_quota_resets(conn, bucket_id="3p-5h")] == ["3p-5h"]
        assert len(api_routes.query_quota_resets(conn, limit=1)) == 1

        # Fallback to detected_at when reset_at is unparseable + fallback bucket_label
        conn.execute(
            """
            INSERT INTO quota_reset_events (
                bucket_id, group_name, window, event_type, reset_at, detected_at,
                old_remaining_fraction, new_remaining_fraction, delta_fraction, source
            ) VALUES (
                'custom-weekly', 'Custom Group', '', 'early_reset',
                'invalid-iso', '2026-11-26T02:15:00+00:00',
                0.2, 1.0, 0.8, 'python'
            )
            """
        )
        conn.commit()
        custom_rows = api_routes.query_quota_resets(
            conn, tz="America/Chicago", bucket_id="custom-weekly"
        )
        assert len(custom_rows) == 1
        assert custom_rows[0]["day"] == "2026-11-25"
        assert custom_rows[0]["local_time"] == "20:15"
        assert custom_rows[0]["bucket_label"] == "Custom Weekly"
        assert custom_rows[0]["is_weekly"] is True


def test_api_quota_resets_http_endpoint(test_db: Path):
    """Verifies GET /api/quota-resets returns HTTP 200 and supports tz, scope, and bucket_id params."""
    with get_db_connection(test_db) as conn:
        insert_quota_reset_events(
            conn,
            [
                {
                    "bucket_id": "gemini-weekly",
                    "group_name": "Gemini Models",
                    "window": "weekly",
                    "event_type": "early_reset",
                    "reset_at": "2026-11-26T02:15:00+00:00",
                    "detected_at": "2026-11-26T02:15:00+00:00",
                    "old_remaining_fraction": 0.40,
                    "new_remaining_fraction": 1.0,
                    "delta_fraction": 0.60,
                    "old_reset_time": "2026-11-30T20:00:00Z",
                    "new_reset_time": "2026-12-03T02:15:00Z",
                    "source": "python",
                },
                {
                    "bucket_id": "3p-weekly",
                    "group_name": "Claude and GPT models",
                    "window": "weekly",
                    "event_type": "scheduled",
                    "reset_at": "2026-11-27T00:00:00+00:00",
                    "detected_at": "2026-11-27T00:01:00+00:00",
                    "old_remaining_fraction": 0.10,
                    "new_remaining_fraction": 1.0,
                    "delta_fraction": 0.90,
                    "old_reset_time": "2026-11-27T00:00:00Z",
                    "new_reset_time": "2026-12-04T00:00:00Z",
                    "source": "python",
                },
                {
                    "bucket_id": "gemini-5h",
                    "group_name": "Gemini Models",
                    "window": "5h",
                    "event_type": "top_up",
                    "reset_at": "2026-11-26T15:00:00+00:00",
                    "detected_at": "2026-11-26T15:00:00+00:00",
                    "old_remaining_fraction": 0.25,
                    "new_remaining_fraction": 0.60,
                    "delta_fraction": 0.35,
                    "old_reset_time": "2026-11-26T18:00:00Z",
                    "new_reset_time": "2026-11-26T18:00:00Z",
                    "source": "sidecar",
                },
            ],
        )

    server.clear_api_cache()
    with (
        patch(
            "context_monitor.dashboard.server.get_db_connection",
            lambda *args, **kwargs: get_db_connection(test_db),
        ),
        patch(
            "context_monitor.quota.discover_language_server_credentials",
            return_value=(None, None),
        ),
    ):
        httpd = server.DashboardServer(("127.0.0.1", 0), server.DashboardHTTPHandler)
        port = httpd.server_address[1]
        server_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        server_thread.start()
        base_url = f"http://127.0.0.1:{port}"

        try:
            with urllib.request.urlopen(
                f"{base_url}/api/quota-resets?tz=America/Chicago&scope=all", timeout=5
            ) as resp:
                assert resp.status == 200
                all_data = json.loads(resp.read().decode("utf-8"))
                assert isinstance(all_data, list)
                assert len(all_data) == 3
                assert all_data[0]["bucket_id"] == "gemini-weekly"
                assert all_data[0]["day"] == "2026-11-25"
                assert all_data[0]["local_time"] == "20:15"

            with urllib.request.urlopen(
                f"{base_url}/api/quota-resets?tz=America/Chicago&scope=weekly", timeout=5
            ) as resp:
                assert resp.status == 200
                weekly_data = json.loads(resp.read().decode("utf-8"))
                assert [r["bucket_id"] for r in weekly_data] == ["gemini-weekly", "3p-weekly"]
                assert weekly_data[1]["bucket_label"] == "3P Weekly"

            with urllib.request.urlopen(
                f"{base_url}/api/quota-resets?tz=America/Chicago&bucket_id=gemini-5h", timeout=5
            ) as resp:
                assert resp.status == 200
                bucket_data = json.loads(resp.read().decode("utf-8"))
                assert len(bucket_data) == 1
                assert bucket_data[0]["event_type"] == "top_up"
                assert bucket_data[0]["new_remaining_pct"] == 60.0
        finally:
            httpd.shutdown()
            httpd.server_close()
            server_thread.join(timeout=2)


def test_static_html_export_includes_and_routes_quota_resets_before_quota(
    test_db: Path, tmp_path: Path
):
    """Verifies static bundle embeds quota_resets and window.fetch matches /api/quota-resets before /api/quota."""
    with get_db_connection(test_db) as conn:
        insert_quota_reset_events(
            conn,
            [
                {
                    "bucket_id": "gemini-weekly",
                    "group_name": "Gemini Models",
                    "window": "weekly",
                    "event_type": "early_reset",
                    "reset_at": "2026-11-26T02:15:00+00:00",
                    "detected_at": "2026-11-26T02:15:00+00:00",
                    "old_remaining_fraction": 0.42,
                    "new_remaining_fraction": 1.0,
                    "delta_fraction": 0.58,
                    "old_reset_time": "2026-11-30T20:00:00Z",
                    "new_reset_time": "2026-12-03T02:15:00Z",
                    "source": "python",
                },
                {
                    "bucket_id": "gemini-5h",
                    "group_name": "Gemini Models",
                    "window": "5h",
                    "event_type": "scheduled",
                    "reset_at": "2026-11-26T10:00:00+00:00",
                    "detected_at": "2026-11-26T10:01:00+00:00",
                    "old_remaining_fraction": 0.20,
                    "new_remaining_fraction": 1.0,
                    "delta_fraction": 0.80,
                    "old_reset_time": "2026-11-26T10:00:00Z",
                    "new_reset_time": "2026-11-26T15:00:00Z",
                    "source": "python",
                },
            ],
        )

    out_file = tmp_path / "standalone_quota_resets.html"
    with (
        patch(
            "context_monitor.dashboard.server.get_db_connection",
            lambda *args, **kwargs: get_db_connection(test_db),
        ),
        patch(
            "context_monitor.quota.discover_language_server_credentials",
            return_value=(None, None),
        ),
    ):
        server.export_standalone_html(out_file, tz="America/Chicago")

    assert out_file.exists()
    html = out_file.read_text(encoding="utf-8")
    assert '"quota_resets":' in html

    embedded_match = re.search(
        r"<script>(\s*const IS_STATIC_EXPORT = true;[\s\S]*?)</script>", html
    )
    assert embedded_match is not None
    embedded_js = embedded_match.group(1)

    resets_idx = embedded_js.find("'/api/quota-resets'")
    quota_idx = embedded_js.find("'/api/quota'")
    assert resets_idx != -1, "Expected '/api/quota-resets' interception in static fetch shim"
    assert quota_idx != -1, "Expected '/api/quota' interception in static fetch shim"
    assert resets_idx < quota_idx, (
        "'/api/quota-resets' must be intercepted BEFORE '/api/quota' in static fetch shim"
    )

    embedded_js_json = json.dumps(embedded_js)
    node_script = f"""
    const window = {{
      location: {{ search: '' }},
      addEventListener: () => {{}},
      history: {{ pushState: () => {{}} }}
    }};
    const evalEmbedded = new Function('window', {embedded_js_json} + '; return {{ STATIC_DATA, IS_STATIC_EXPORT }};');
    const {{ STATIC_DATA, IS_STATIC_EXPORT }} = evalEmbedded(window);

    (async () => {{
      if (!Array.isArray(STATIC_DATA.quota_resets) || STATIC_DATA.quota_resets.length !== 2) {{
        throw new Error('Expected 2 embedded quota_resets in STATIC_DATA');
      }}
      const resetsAll = await (await window.fetch('/api/quota-resets')).json();
      if (!Array.isArray(resetsAll) || resetsAll.length !== 2) {{
        throw new Error('Expected /api/quota-resets to return array of 2 resets, got ' + JSON.stringify(resetsAll));
      }}
      if (resetsAll[0].day !== '2026-11-25' || resetsAll[0].local_time !== '20:15') {{
        throw new Error('Expected America/Chicago localized reset date/time, got ' + JSON.stringify(resetsAll[0]));
      }}

      const resetsWeekly = await (await window.fetch('/api/quota-resets?tz=America/Chicago&scope=weekly')).json();
      if (!Array.isArray(resetsWeekly) || resetsWeekly.length !== 1 || resetsWeekly[0].bucket_id !== 'gemini-weekly') {{
        throw new Error('Expected scope=weekly filter in static shim, got ' + JSON.stringify(resetsWeekly));
      }}

      const quotaPayload = await (await window.fetch('/api/quota')).json();
      if (Array.isArray(quotaPayload) || !quotaPayload['gemini-weekly']) {{
        throw new Error('Expected /api/quota to still return STATIC_DATA.quota object');
      }}

      console.log(JSON.stringify({{ status: 'ok', countAll: resetsAll.length, countWeekly: resetsWeekly.length }}));
    }})().catch(err => {{
      console.error(err);
      process.exit(1);
    }});
    """

    res = subprocess.run(
        ["node", "-e", node_script], capture_output=True, text=True, cwd=Path.cwd()
    )
    assert res.returncode == 0, f"Node script failed: {res.stderr}\nstdout: {res.stdout}"
    data = json.loads(res.stdout.strip().splitlines()[-1])
    assert data["status"] == "ok"
    assert data["countAll"] == 2
    assert data["countWeekly"] == 1


def test_timeline_reset_toggle_controls_present_in_html():
    """Verifies #timelineResetGroup toggle controls, responsive wrapping, and default active state in index.html."""
    dashboard_dir = (
        Path(__file__).resolve().parent.parent / "src" / "context_monitor" / "dashboard"
    )
    html_content = (dashboard_dir / "templates" / "index.html").read_text(
        encoding="utf-8"
    )
    js_content = (dashboard_dir / "static" / "script.js").read_text(encoding="utf-8")

    # Zero polling invariant
    assert "setInterval" not in js_content

    # Isolate the Token Consumption Velocity card header
    velocity_section = html_content.split("Token Consumption Velocity")[1].split(
        'id="timelineChart"'
    )[0]

    for token in (
        'id="timelineResetDivider"',
        'id="timelineResetGroup"',
        'id="btnResetWeekly"',
        'id="btnResetAll"',
        'id="btnResetOff"',
        "setTimelineResetMode('weekly')",
        "setTimelineResetMode('all')",
        "setTimelineResetMode('off')",
        ">Resets: Wk<",
        ">All<",
        ">Off<",
        "flex-wrap",
    ):
        assert token in velocity_section, (
            f"Expected '{token}' in Token Consumption Velocity header of index.html"
        )

    # Order: timelineModeGroup -> timelineDivider -> timelineRangeGroup -> timelineResetDivider -> timelineResetGroup
    range_idx = velocity_section.find('id="timelineRangeGroup"')
    reset_div_idx = velocity_section.find('id="timelineResetDivider"')
    reset_grp_idx = velocity_section.find('id="timelineResetGroup"')
    assert range_idx != -1 and reset_div_idx != -1 and reset_grp_idx != -1
    assert range_idx < reset_div_idx < reset_grp_idx

    # #btnResetWeekly is active by default; #btnResetAll and #btnResetOff are inactive
    btn_wk_line = [
        line for line in velocity_section.splitlines() if 'id="btnResetWeekly"' in line
    ][0]
    btn_all_line = [
        line for line in velocity_section.splitlines() if 'id="btnResetAll"' in line
    ][0]
    btn_off_line = [
        line for line in velocity_section.splitlines() if 'id="btnResetOff"' in line
    ][0]
    assert "bg-brand-600" in btn_wk_line and "text-white" in btn_wk_line
    assert "text-gray-400" in btn_all_line and "bg-brand-600" not in btn_all_line
    assert "text-gray-400" in btn_off_line and "bg-brand-600" not in btn_off_line


def test_js_quota_reset_filtering_grouping_and_tooltips():
    """Verifies quota reset filtering, grouping, tooltip formatting, plugin drawing/collision handling, toggle state, and fetch/SSE integration."""
    node_script = r"""
    const fs = require('fs');
    const code = fs.readFileSync('src/context_monitor/dashboard/static/script.js', 'utf8');

    const elements = {};
    const makeMockEl = (id = '') => ({
      id,
      textContent: '',
      value: '',
      title: '',
      className: '',
      style: {},
      options: [],
      children: [],
      innerHTML: '',
      classList: { add: () => {}, remove: () => {}, contains: () => false },
      setAttribute: () => {},
      getAttribute: () => null,
      querySelector: () => null,
      querySelectorAll: () => [],
      appendChild(child) { this.children.push(child); },
      addEventListener: () => {},
      removeEventListener: () => {}
    });
    const getEl = (id) => {
      if (id === 'timelineChart') {
        return elements.timelineChart || (elements.timelineChart = Object.assign(makeMockEl('timelineChart'), { getContext: () => ({}) }));
      }
      if (!elements[id]) {
        elements[id] = makeMockEl(id);
      }
      return elements[id];
    };
    const mockDocument = {
      getElementById: getEl,
      querySelectorAll: () => [],
      createElement: () => makeMockEl(),
      addEventListener: () => {}
    };
    const mockWindow = {
      location: { search: '' },
      addEventListener: () => {},
      history: { pushState: () => {} }
    };
    const registeredPlugins = [];
    const mockChart = {
      defaults: { font: {}, elements: {}, plugins: {} },
      register: (p) => { registeredPlugins.push(p); }
    };

    const fetchUrls = [];
    let mockResetsPayload = [
      {
        id: 10,
        bucket_id: 'gemini-weekly',
        bucket_label: 'Gemini Weekly',
        window: 'weekly',
        is_weekly: true,
        event_type: 'early_reset',
        reset_at: '2026-11-26T02:15:00+00:00',
        day: '2026-11-25',
        local_time: '20:15',
        old_remaining_pct: 42.5,
        new_remaining_pct: 100.0
      },
      {
        id: 11,
        bucket_id: 'gemini-5h',
        bucket_label: 'Gemini 5-Hour',
        window: '5h',
        is_weekly: false,
        event_type: 'scheduled',
        reset_at: '2026-11-25T10:00:00+00:00',
        day: '2026-11-25',
        local_time: '04:00',
        old_remaining_pct: 15.0,
        new_remaining_pct: 100.0
      },
      {
        id: 12,
        bucket_id: '3p-5h',
        bucket_label: '3P 5-Hour',
        window: '5h',
        is_weekly: false,
        event_type: 'top_up',
        reset_at: '2026-11-26T16:30:00+00:00',
        day: '2026-11-26',
        local_time: '10:30',
        old_remaining_pct: 30.0,
        new_remaining_pct: 55.0
      }
    ];
    let failTimelineFetch = false;

    const mockFetch = async (url) => {
      const u = String(url || '');
      fetchUrls.push(u);
      if (u.includes('/api/quota-resets')) {
        return { ok: true, status: 200, json: async () => mockResetsPayload };
      }
      if (u.includes('/api/timeline')) {
        if (failTimelineFetch) {
          return { ok: false, status: 500, json: async () => ({}) };
        }
        return {
          ok: true,
          status: 200,
          json: async () => ([
            { day: '2026-11-24', label: '2026-11-24', tokens: 1000, cost: 1.0, sessions: 1 },
            { day: '2026-11-25', label: '2026-11-25', tokens: 2000, cost: 2.0, sessions: 2 },
            { day: '2026-11-26', label: '2026-11-26', tokens: 3000, cost: 3.0, sessions: 3 }
          ])
        };
      }
      if (u.includes('/api/summary')) {
        return { ok: true, status: 200, json: async () => ({ models: [], categories: [], phases: [], timezone_label: 'UTC' }) };
      }
      if (u.includes('/api/cost-by-project')) {
        return { ok: true, status: 200, json: async () => ({ total_cost: 0, projects: [] }) };
      }
      if (u.includes('/api/activity-matrix')) {
        return { ok: true, status: 200, json: async () => ({ daily: {}, streak: { current: 0, longest: 0, total_active_days: 0 } }) };
      }
      return { ok: true, status: 200, json: async () => [] };
    };

    const fn = new Function('window', 'document', 'Chart', 'lucide', 'fetch', 'STATIC_DATA', `
      let capturedConfig = null;
      ${code.replace(
        'function upsertChart(existingChart, canvas, config) {',
        'function upsertChart(existingChart, canvas, config) { if (canvas && canvas.id === "timelineChart") { capturedConfig = config; } return { update: () => {}, config };'
      )}
      return {
        filterQuotaResetsForMode,
        groupQuotaResetsByDay,
        formatResetTooltipLines,
        setTimelineResetMode,
        quotaResetLinesPlugin,
        renderTimelineChart,
        setTimelineRange,
        fetchDashboardData,
        handleProjectChange: window.handleProjectChange,
        getAllQuotaResets: () => allQuotaResets,
        setAllQuotaResets: (v) => { allQuotaResets = v; },
        getResetMode: () => currentTimelineResetMode,
        getConfig: () => capturedConfig,
        getRegisteredPlugins: () => registeredPlugins
      };
    `);

    async function run() {
      const staticSeed = [
        {
          id: 99,
          bucket_id: '3p-weekly',
          bucket_label: '3P Weekly',
          window: 'weekly',
          is_weekly: true,
          event_type: 'scheduled',
          reset_at: '2026-11-24T00:00:00+00:00',
          day: '2026-11-24',
          local_time: '00:00',
          old_remaining_pct: 10.0,
          new_remaining_pct: 100.0
        }
      ];
      const api = fn(mockWindow, mockDocument, mockChart, { createIcons: () => {} }, mockFetch, {
        quota_resets: staticSeed,
        timeline_cycle: [
          { day: '2026-11-24', label: 'Tue 00:00', tokens: 1000, cost: 1.0, sessions: 1 },
          { day: '2026-11-25', label: '2026-11-25', tokens: 2000, cost: 2.0, sessions: 2 },
          { day: '2026-11-26', label: 'Tue 00:00', tokens: 3000, cost: 3.0, sessions: 3 }
        ]
      });

      // 1. Registered plugin & window exports
      if (!api.getRegisteredPlugins().some(p => p && p.id === 'quotaResetLines')) {
        throw new Error('Expected quotaResetLinesPlugin registered on Chart');
      }
      for (const exp of ['setTimelineResetMode', 'filterQuotaResetsForMode', 'groupQuotaResetsByDay', 'formatResetTooltipLines', 'quotaResetLinesPlugin']) {
        if (!mockWindow[exp]) {
          throw new Error(`Expected window.${exp} to be exposed`);
        }
      }
      if (api.getAllQuotaResets().length !== 1 || api.getAllQuotaResets()[0].bucket_id !== '3p-weekly') {
        throw new Error('Expected allQuotaResets initialized from STATIC_DATA.quota_resets');
      }

      // 2. filterQuotaResetsForMode
      const sampleEvents = [
        { bucket_id: 'gemini-weekly', window: 'weekly', is_weekly: true, event_type: 'early_reset', day: '2026-11-25', local_time: '20:15', old_remaining_pct: 42.5, new_remaining_pct: 100 },
        { bucket_id: 'custom-weekly', window: '', is_weekly: false, event_type: 'scheduled', day: '2026-11-24', local_time: '06:00', old_remaining_pct: 0, new_remaining_pct: 100 },
        { bucket_id: 'gemini-5h', window: '5h', is_weekly: false, event_type: 'scheduled', day: '2026-11-25', local_time: '04:00', old_remaining_pct: 15, new_remaining_pct: 100 },
        { bucket_id: '3p-5h', window: '5h', is_weekly: false, event_type: 'top_up', day: '2026-11-26', local_time: '10:30', old_remaining_pct: 30, new_remaining_pct: 55 }
      ];
      if (api.filterQuotaResetsForMode(sampleEvents, 'off').length !== 0) {
        throw new Error('Expected mode=off to return []');
      }
      const wkFiltered = api.filterQuotaResetsForMode(sampleEvents, 'weekly');
      if (wkFiltered.length !== 2 || wkFiltered.some(e => e.bucket_id === 'gemini-5h' || e.bucket_id === '3p-5h')) {
        throw new Error('Expected mode=weekly to return only weekly events, got ' + JSON.stringify(wkFiltered));
      }
      const allFiltered = api.filterQuotaResetsForMode(sampleEvents, 'all');
      if (allFiltered.length !== 4) {
        throw new Error('Expected mode=all to return all 4 events');
      }

      // 3. groupQuotaResetsByDay: chronological sort + priority (early_reset > top_up > scheduled) + out-of-range skip
      const timelineSlice = [
        { day: '2026-11-25', tokens: 2000, cost: 2.0, sessions: 2 },
        { day: '2026-11-26', tokens: 3000, cost: 3.0, sessions: 3 }
      ];
      const grouped = api.groupQuotaResetsByDay(sampleEvents, timelineSlice);
      if (Object.keys(grouped).length !== 2) {
        throw new Error('Expected 2 grouped days in slice (skipping 2026-11-24), got ' + JSON.stringify(grouped));
      }
      const g0 = grouped[0];
      if (!g0 || g0.dominantType !== 'early_reset' || g0.events.length !== 2) {
        throw new Error('Expected day index 0 dominantType=early_reset with 2 events, got ' + JSON.stringify(g0));
      }
      if (g0.events[0].local_time !== '04:00' || g0.events[1].local_time !== '20:15') {
        throw new Error('Expected chronological sort within same day (04:00 before 20:15), got ' + JSON.stringify(g0.events));
      }
      const g1 = grouped[1];
      if (!g1 || g1.dominantType !== 'top_up') {
        throw new Error('Expected day index 1 dominantType=top_up');
      }

      // Also verify top_up beats scheduled on same day
      const sameDayTopUp = api.groupQuotaResetsByDay([
        { bucket_id: 'a', event_type: 'scheduled', day: '2026-11-25', local_time: '01:00' },
        { bucket_id: 'b', event_type: 'top_up', day: '2026-11-25', local_time: '02:00' }
      ], timelineSlice);
      if (sameDayTopUp[0].dominantType !== 'top_up') {
        throw new Error('Expected top_up (2) to outrank scheduled (1)');
      }

      // 4. formatResetTooltipLines
      if (api.formatResetTooltipLines([]).length !== 0 || api.formatResetTooltipLines(null).length !== 0) {
        throw new Error('Expected empty array for empty input');
      }
      const lines = api.formatResetTooltipLines(g0);
      if (lines.length !== 2) {
        throw new Error('Expected 2 tooltip lines, got ' + JSON.stringify(lines));
      }
      if (!lines[0].includes('Scheduled Reset') || !lines[0].includes('@ 04:00') || !lines[0].includes('(15% → 100%)')) {
        throw new Error('Unexpected scheduled tooltip line: ' + lines[0]);
      }
      if (!lines[1].includes('Early Reset') || !lines[1].includes('@ 20:15') || !lines[1].includes('(42.5% → 100%)')) {
        throw new Error('Unexpected early_reset tooltip line with fractional pct: ' + lines[1]);
      }
      const noTimeLine = api.formatResetTooltipLines([{
        event_type: 'top_up',
        bucket_label: '3P 5-Hour',
        local_time: '',
        old_remaining_pct: 30,
        new_remaining_pct: 55
      }])[0];
      if (noTimeLine.includes('@') || !noTimeLine.includes('Top-up · 3P 5-Hour (30% → 55%)')) {
        throw new Error('Expected clean tooltip line without @ when local_time missing: ' + noTimeLine);
      }

      // 5. Toggle setTimelineResetMode in static/cached mode (0 extra fetches) + button classes + chart config
      const fetchesBeforeToggle = fetchUrls.length;
      api.setTimelineResetMode('weekly');
      let cfg = api.getConfig();
      if (!cfg || !cfg.options.layout || cfg.options.layout.padding.top !== 18) {
        throw new Error('Expected layout.padding.top === 18 when reset markers exist');
      }
      if (!cfg.options.plugins.quotaResetLines || !cfg.options.plugins.quotaResetLines.eventsByIndex[0]) {
        throw new Error('Expected quotaResetLines.eventsByIndex[0] populated for 2026-11-24');
      }
      const afterBodyFn = cfg.options.plugins.tooltip.callbacks.afterBody;
      const bar0Extra = afterBodyFn([{ dataIndex: 0 }]);
      const bar1Extra = afterBodyFn([{ dataIndex: 1 }]);
      if (!Array.isArray(bar0Extra) || bar0Extra.length !== 1 || !Array.isArray(bar1Extra) || bar1Extra.length !== 0) {
        throw new Error('Expected tooltip afterBody non-empty only on reset bar');
      }

      api.setTimelineResetMode('off');
      if (!getEl('btnResetOff').className.includes('bg-brand-600') || getEl('btnResetWeekly').className.includes('bg-brand-600')) {
        throw new Error('Expected btnResetOff active and btnResetWeekly inactive');
      }
      cfg = api.getConfig();
      if (cfg.options.layout.padding.top !== 0 || Object.keys(cfg.options.plugins.quotaResetLines.eventsByIndex).length !== 0) {
        throw new Error('Expected 0 padding and empty eventsByIndex when reset mode is off');
      }
      if (fetchUrls.length !== fetchesBeforeToggle) {
        throw new Error('Expected 0 fetch calls when toggling reset mode with cached timeline');
      }

      // 6. quotaResetLinesPlugin drawing & collision resolution
      const drawnLines = [];
      const drawnPills = [];
      const mockCtx = {
        strokeStyle: '',
        fillStyle: '',
        lineWidth: 1,
        font: '',
        textAlign: '',
        textBaseline: '',
        _dash: [],
        _lastMove: null,
        _lastLine: null,
        save() {},
        restore() {},
        beginPath() { this._lastMove = null; this._lastLine = null; },
        closePath() {},
        setLineDash(d) { this._dash = d.slice(); },
        moveTo(x, y) { this._lastMove = { x, y }; },
        lineTo(x, y) { this._lastLine = { x, y }; },
        stroke() {
          if (this._lastMove && this._lastLine && this._lastMove.x === this._lastLine.x) {
            drawnLines.push({ x: this._lastMove.x, dash: this._dash.slice(), color: this.strokeStyle });
          }
        },
        roundRect() {},
        fill() {},
        measureText(t) { return { width: String(t).length * 7 }; },
        fillText(text, x, y) { drawnPills.push({ text, x, y, color: this.fillStyle }); }
      };
      const pixelsByIdx = { 0: 22, 1: 120, 2: 132, 3: 320 };
      api.quotaResetLinesPlugin.afterDatasetsDraw(
        {
          ctx: mockCtx,
          chartArea: { left: 20, right: 340, top: 20, bottom: 220 },
          scales: { x: { getPixelForValue: (i) => pixelsByIdx[i] } }
        },
        {},
        {
          eventsByIndex: {
            0: { index: 0, day: '2026-11-24', events: [{ event_type: 'scheduled' }, { event_type: 'scheduled' }], dominantType: 'scheduled' },
            1: { index: 1, day: '2026-11-25', events: [{ event_type: 'scheduled' }], dominantType: 'scheduled' },
            2: { index: 2, day: '2026-11-26', events: [{ event_type: 'early_reset' }], dominantType: 'early_reset' },
            3: { index: 3, day: '2026-11-27', events: [{ event_type: 'top_up' }], dominantType: 'top_up' }
          }
        }
      );

      // ALL 4 vertical lines must be drawn, even when index 1 pill collides with index 2 pill!
      if (drawnLines.length !== 4) {
        throw new Error(`Expected all 4 vertical lines drawn, got ${drawnLines.length}`);
      }
      const lineByX = Object.fromEntries(drawnLines.map(l => [l.x, l]));
      if (JSON.stringify(lineByX[22].dash) !== '[4,4]' || JSON.stringify(lineByX[132].dash) !== '[8,3]' || JSON.stringify(lineByX[320].dash) !== '[2,3]') {
        throw new Error('Unexpected dash patterns: ' + JSON.stringify(drawnLines));
      }
      // Index 1 ('Reset' at x=120) must be skipped because Index 2 ('Early' at x=132) has higher priority
      if (drawnPills.length !== 3) {
        throw new Error(`Expected 3 non-colliding pills (index 1 skipped), got ${JSON.stringify(drawnPills)}`);
      }
      const pillTexts = drawnPills.map(p => p.text);
      if (!pillTexts.includes('Reset ×2') || !pillTexts.includes('Early') || !pillTexts.includes('Top-up')) {
        throw new Error('Unexpected pill labels: ' + JSON.stringify(pillTexts));
      }
      // Edge clamping check: index 0 at x=22 (near left=20) must shift right so pill left >= chartArea.left + 2
      const leftEdgePill = drawnPills.find(p => p.text === 'Reset ×2');
      if (leftEdgePill.x <= 22) {
        throw new Error(`Expected left edge pill center clamped right of 22, got ${leftEdgePill.x}`);
      }

      // 7. fetchDashboardData refreshes quota-resets WITHOUT project param even when project is filtered
      api.setTimelineResetMode('all');
      api.handleProjectChange('my-proj', false);
      await new Promise(r => setTimeout(r, 20));
      const resetFetch = fetchUrls.find(u => u.includes('/api/quota-resets'));
      if (!resetFetch || resetFetch.includes('project=')) {
        throw new Error('Expected /api/quota-resets fetch without project query param, got ' + resetFetch);
      }
      if (api.getAllQuotaResets().length !== 3) {
        throw new Error('Expected allQuotaResets updated from /api/quota-resets fetch');
      }
      cfg = api.getConfig();
      if (Object.keys(cfg.options.plugins.quotaResetLines.eventsByIndex).length !== 2) {
        throw new Error('Expected 2 reset marker days in active chart after fetchDashboardData');
      }

      // 8. Independent update when /api/timeline fails but /api/quota-resets succeeds
      failTimelineFetch = true;
      mockResetsPayload = [
        {
          id: 21,
          bucket_id: 'gemini-weekly',
          bucket_label: 'Gemini Weekly',
          window: 'weekly',
          is_weekly: true,
          event_type: 'scheduled',
          day: '2026-11-24',
          local_time: '12:00',
          old_remaining_pct: 5.0,
          new_remaining_pct: 100.0
        }
      ];
      await api.fetchDashboardData({ source: 'sse' });
      failTimelineFetch = false;
      cfg = api.getConfig();
      const idxMap = cfg.options.plugins.quotaResetLines.eventsByIndex;
      if (Object.keys(idxMap).length !== 1 || !idxMap[0] || idxMap[0].events[0].id !== 21) {
        throw new Error('Expected chart resets updated even when timeline fetch failed, got ' + JSON.stringify(idxMap));
      }

      console.log(JSON.stringify({ status: 'ok', pills: pillTexts, lineCount: drawnLines.length }));
    }

    run().catch(err => {
      console.error(err);
      process.exit(1);
    });
    """

    res = subprocess.run(
        ["node", "-e", node_script], capture_output=True, text=True, cwd=Path.cwd()
    )
    assert res.returncode == 0, f"Node script failed: {res.stderr}\nstdout: {res.stdout}"
    data = json.loads(res.stdout.strip().splitlines()[-1])
    assert data["status"] == "ok"
    assert data["lineCount"] == 4


def test_timeline_by_model_when_project_filtered():
    """Verifies [By Model | Aggregate] toggle, stacked model-family bars, Top-5+Other rollup, tooltips, and cache clearing."""
    node_script = r"""
    const fs = require('fs');
    const code = fs.readFileSync('src/context_monitor/dashboard/static/script.js', 'utf8');

    const elements = {};
    const makeEl = (id = '') => ({
      id,
      textContent: id === 'btnTmStacked' ? 'By Project' : '',
      title: '',
      value: '',
      className: '',
      style: {},
      options: [],
      children: [],
      innerHTML: '',
      classList: {
        _set: new Set(),
        add(...cls) { cls.forEach(c => this._set.add(c)); },
        remove(...cls) { cls.forEach(c => this._set.delete(c)); },
        contains(c) { return this._set.has(c); }
      },
      appendChild(c) { this.children.push(c); },
      addEventListener: () => {}
    });
    const getEl = (id) => {
      if (id === 'timelineChart') {
        return elements.timelineChart || (elements.timelineChart = Object.assign(makeEl('timelineChart'), { getContext: () => ({}) }));
      }
      return elements[id] || (elements[id] = makeEl(id));
    };

    const mockDocument = {
      getElementById: getEl,
      createElement: () => makeEl(),
      querySelectorAll: () => [],
      addEventListener: () => {}
    };
    const mockWindow = {
      location: { search: '?project=proj-alpha', href: 'http://localhost:8765/?project=proj-alpha', pathname: '/', hash: '' },
      history: { pushState: () => {} },
      addEventListener: () => {}
    };
    function mockChart() { return { update: () => {}, destroy: () => {} }; }
    mockChart.defaults = { animation: true, animations: true };
    mockChart.register = () => {};

    const fetchCalls = [];
    const mockFetch = async (url) => {
      fetchCalls.push(String(url));
      return { json: async () => [] };
    };

    const fn = new Function('window', 'document', 'Chart', 'lucide', 'fetch', `
      let capturedConfig = null;
      ${code.replace(
        'function upsertChart(existingChart, canvas, config) {',
        'function upsertChart(existingChart, canvas, config) { capturedConfig = config; return { update: () => {} };'
      )}
      return {
        updateProjectFilterUI,
        renderTimelineChart,
        setTimelineViewMode: window.setTimelineViewMode,
        setTimelineRange: window.setTimelineRange,
        handleProjectChange: window.handleProjectChange,
        setAllTimelineData: (d) => { allTimelineData = d; },
        getAllTimelineData: () => allTimelineData,
        setCycleTimelineData: (d) => { cycleTimelineData = d; },
        setQuotaCap: (v) => { currentWeeklyQuotaCapacity = v; },
        getConfig: () => capturedConfig
      };
    `);

    const api = fn(mockWindow, mockDocument, mockChart, { createIcons: () => {} }, mockFetch);
    api.setQuotaCap(100);
    api.updateProjectFilterUI('proj-alpha');

    const modeHiddenWhenFiltered = getEl('timelineModeGroup').classList.contains('hidden');
    const dividerHiddenWhenFiltered = getEl('timelineDivider').classList.contains('hidden');
    const stackedBtnTextFiltered = getEl('btnTmStacked').textContent;

    // 7 model families -> Top 5 + Other Models
    const sampleData = [
      {
        day: '2026-11-27',
        sessions: 2,
        steps: 10,
        tokens: 1000,
        cost: 1.00,
        models: {
          'Gemini 4 Hydrogen': 400,
          'Gemini 4 Carbon': 250,
          'Gemini 4 Neon': 150,
          'Gemini 4 Argon': 100,
          'Gemini 3.8 Flash': 60,
          'Gemini 2.5 Pro': 25,
          'Claude 3.7 Sonnet': 15
        },
        model_costs: {
          'Gemini 4 Hydrogen': 0.30,
          'Gemini 4 Carbon': 0.25,
          'Gemini 4 Neon': 0.22,
          'Gemini 4 Argon': 0.12,
          'Gemini 3.8 Flash': 0.03,
          'Gemini 2.5 Pro': 0.05,
          'Claude 3.7 Sonnet': 0.03
        }
      }
    ];

    api.setCycleTimelineData(sampleData);
    api.setTimelineRange('cycle');
    const cfgModel = api.getConfig();
    const barDatasets = cfgModel.data.datasets.filter(ds => ds.stack === 'tokens_stack');
    const tooltipLabel = cfgModel.options.plugins.tooltip.callbacks.label;
    const hydrogenTooltip = tooltipLabel({ dataset: barDatasets[0], raw: 400, dataIndex: 0 });
    const otherTooltip = tooltipLabel({ dataset: barDatasets[5], raw: 40, dataIndex: 0 });
    const footerStr = cfgModel.options.plugins.tooltip.callbacks.footer([{ dataIndex: 0 }]);

    // Toggle to Aggregate mode
    api.setTimelineViewMode('aggregate');
    const cfgAgg = api.getConfig();
    const aggBarLabels = cfgAgg.data.datasets.filter(ds => ds.type !== 'line').map(ds => ds.label);

    // Fallback when d.models missing in stacked mode
    api.setTimelineViewMode('stacked');
    api.setCycleTimelineData([{ day: '2026-11-28', sessions: 1, steps: 1, tokens: 500, cost: 0.20 }]);
    api.setTimelineRange('cycle');
    const cfgFallback = api.getConfig();
    const fallbackBarLabels = cfgFallback.data.datasets.filter(ds => ds.type !== 'line').map(ds => ds.label);

    // Switching back to all restores 'By Project' and clears allTimelineData
    api.setAllTimelineData(sampleData);
    api.handleProjectChange('all', false);
    const stackedBtnTextAll = getEl('btnTmStacked').textContent;
    const allTimelineLenAfterSwitch = api.getAllTimelineData().length;

    // Verify STATIC_DATA.cost_by_project.filtered_project fallback when ?project= is absent
    const mockWindowNoParam = {
      location: { search: '', href: 'http://localhost:8765/', pathname: '/', hash: '' },
      history: { pushState: () => {} },
      addEventListener: () => {}
    };
    const fnStatic = new Function('window', 'document', 'Chart', 'lucide', 'fetch', 'STATIC_DATA', `
      ${code}
      return { getProjectFromUrl, getCurrentProject: () => currentProject };
    `);
    const apiStatic = fnStatic(mockWindowNoParam, mockDocument, mockChart, { createIcons: () => {} }, mockFetch, {
      cost_by_project: { filtered_project: 'static-proj' }
    });

    console.log(JSON.stringify({
      modeHiddenWhenFiltered,
      dividerHiddenWhenFiltered,
      stackedBtnTextFiltered,
      barLabels: barDatasets.map(d => d.label),
      xStacked: cfgModel.options.scales.x.stacked,
      yStacked: cfgModel.options.scales.y.stacked,
      hydrogenTooltip,
      otherTooltip,
      footerStr,
      aggBarLabels,
      fallbackBarLabels,
      stackedBtnTextAll,
      allTimelineLenAfterSwitch,
      staticFallbackProject: apiStatic.getProjectFromUrl(),
      staticCurrentProject: apiStatic.getCurrentProject()
    }));
    """
    res = subprocess.run(["node", "-e", node_script], capture_output=True, text=True, cwd=Path.cwd())
    assert res.returncode == 0, f"Node script failed: {res.stderr}"
    out = json.loads(res.stdout)

    assert out["modeHiddenWhenFiltered"] is False
    assert out["dividerHiddenWhenFiltered"] is False
    assert out["stackedBtnTextFiltered"] == "By Model"
    assert out["barLabels"] == ["4 Hydrogen", "4 Carbon", "4 Neon", "4 Argon", "3.8 Flash", "Other Models"]
    assert out["xStacked"] is True and out["yStacked"] is True
    assert "4 Hydrogen: 400 (40.0% · $0.30 · 0.30% wk quota)" in out["hydrogenTooltip"]
    assert "Other Models: 40 (4.0% · $0.08 · 0.08% wk quota)" in out["otherTooltip"]
    assert "Total API Tokens: 1.0k" in out["footerStr"]
    assert out["aggBarLabels"] == ["API Tokens (proj-alpha)"]
    assert out["fallbackBarLabels"] == ["API Tokens (proj-alpha)"]
    assert out["stackedBtnTextAll"] == "By Project"
    assert out["allTimelineLenAfterSwitch"] == 0
    assert out["staticFallbackProject"] == "static-proj"
    assert out["staticCurrentProject"] == "static-proj"


def test_api_projects_strict_filters_against_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Verifies /api/projects filters strictly against AGY_PROJECTS_DIR and canonicalizes ?project= params."""
    pdir = tmp_path / "projects"
    pdir.mkdir()
    (pdir / "ledger.json").write_text(
        json.dumps(
            {
                "id": "11075bb5-8485-489c-b30f-6d403e328506",
                "name": "ledger",
                "projectResources": {
                    "resources": [
                        {"gitFolder": {"folderUri": "file:///Users/akemp/Workspace/ledger"}}
                    ]
                },
            }
        ),
        encoding="utf-8",
    )
    (pdir / "dps.json").write_text(
        json.dumps(
            {
                "id": "c087618f-1c6c-4b31-b821-1db526480e76",
                "name": "DPS",
                "projectResources": {
                    "resources": [
                        {"gitFolder": {"folderUri": "file:///Users/akemp/Workspace/cortex-ui"}},
                        {"gitFolder": {"folderUri": "file:///Users/akemp/Workspace/cortex-api"}},
                    ]
                },
            }
        ),
        encoding="utf-8",
    )
    (pdir / "sidecar.json").write_text(
        json.dumps(
            {
                "id": "s1",
                "name": "context-monitor/panel",
                "sidecar": {"sidecarId": "context-monitor/panel"},
                "projectResources": {},
            }
        ),
        encoding="utf-8",
    )
    (pdir / "outside-of-project.json").write_text(
        json.dumps({"id": "outside-of-project", "name": "Outside of Project"}),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGY_PROJECTS_DIR", str(pdir))

    db_file = tmp_path / "strict_projects_dashboard.db"
    init_db(db_file)
    with get_db_connection(db_file) as conn:
        seeded = [
            ("c-ledger", "ledger", 5),
            ("c-ledger-case", "Ledger", 2),
            ("c-dps", "DPS", 7),
            ("c-cortex", "cortex-ui", 3),
            ("c-uuid", "019f56f8-c692-422f-877b-f87941a852f7", 1),
            ("c-prose", "symbolError", 1),
            ("c-sidecar", "context-monitor/panel", 1),
            ("c-outside", "Outside of Project", 1),
            ("c-unreg", "butler-ledger-migrate", 1),
        ]
        conn.executemany(
            """
            INSERT INTO conversations (
                id, title, project, model_name, created_at, updated_at,
                total_steps, total_tokens, root_id, depth
            ) VALUES (?, ?, ?, 'Gemini 3.8 Flash (High)', '2026-10-14T10:00:00Z', '2026-10-14T10:30:00Z', ?, 1000, ?, 0)
            """,
            [(cid, f"Title {cid}", proj, steps, cid) for cid, proj, steps in seeded],
        )
        conn.commit()

    server.clear_api_cache()
    with patch(
        "context_monitor.dashboard.server.get_db_connection",
        lambda *args, **kwargs: get_db_connection(db_file),
    ):
        httpd = server.DashboardServer(("127.0.0.1", 0), server.DashboardHTTPHandler)
        port = httpd.server_address[1]
        server_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        server_thread.start()
        base_url = f"http://127.0.0.1:{port}"

        try:
            with urllib.request.urlopen(f"{base_url}/api/projects", timeout=5) as resp:
                assert resp.status == 200
                projects = json.loads(resp.read().decode("utf-8"))
                assert projects == ["DPS", "ledger"]

            with urllib.request.urlopen(
                f"{base_url}/api/summary?project=cortex-ui", timeout=5
            ) as resp:
                assert resp.status == 200
                summary_cortex = json.loads(resp.read().decode("utf-8"))
                assert summary_cortex["total_convs"] == 1
                assert summary_cortex["total_steps"] == 7

            with urllib.request.urlopen(
                f"{base_url}/api/summary?project=Ledger", timeout=5
            ) as resp:
                assert resp.status == 200
                summary_ledger = json.loads(resp.read().decode("utf-8"))
                assert summary_ledger["total_convs"] == 1
                assert summary_ledger["total_steps"] == 5

            with urllib.request.urlopen(
                f"{base_url}/api/summary?project=unknown-proj", timeout=5
            ) as resp:
                assert resp.status == 200
                summary_unknown = json.loads(resp.read().decode("utf-8"))
                assert summary_unknown["total_convs"] == 0
        finally:
            server.clear_api_cache()
            httpd.shutdown()
            httpd.server_close()
            server_thread.join(timeout=2)


def test_api_routes_expose_cache_metrics_and_zero_input_safety(tmp_path, monkeypatch):
    from context_monitor.db import refresh_conversation_rollups

    monkeypatch.setattr(
        "context_monitor.quota.discover_language_server_credentials",
        lambda: (None, None),
    )
    db_file = tmp_path / "cache_api.db"
    init_db(db_file)
    conn = get_db_connection(db_file)
    try:
        today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        conn.executemany(
            """
            INSERT INTO conversations (
                id, title, project, model_name, created_at, updated_at,
                total_steps, total_tokens, billed_cost, billed_input_tokens, billed_output_tokens,
                cache_read_tokens, cache_savings_cost, parent_id, root_id, depth
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    "root1",
                    "Root Cache Conv",
                    "cache-proj",
                    "Gemini 4 Carbon",
                    f"{today_str}T10:00:00Z",
                    f"{today_str}T10:15:00Z",
                    2,
                    102500,
                    0.10,
                    100_000,
                    2_000,
                    80_000,
                    0.304,
                    None,
                    "root1",
                    0,
                ),
                (
                    "sub1",
                    "Sub Cache Conv",
                    "cache-proj",
                    "Gemini 4 Carbon",
                    f"{today_str}T10:05:00Z",
                    f"{today_str}T10:10:00Z",
                    1,
                    41000,
                    0.09,
                    40_000,
                    1_000,
                    20_000,
                    0.076,
                    "root1",
                    "root1",
                    1,
                ),
                (
                    "zero1",
                    "Zero Input Conv",
                    "cache-proj",
                    "Gemini 4 Carbon",
                    f"{today_str}T09:00:00Z",
                    f"{today_str}T09:05:00Z",
                    1,
                    200,
                    0.0,
                    0,
                    0,
                    0,
                    0.0,
                    None,
                    "zero1",
                    0,
                ),
            ],
        )
        conn.executemany(
            """
            INSERT INTO steps (
                conversation_id, step_index, created_at, source, step_type,
                category, activity, tool_or_source, est_tokens, phase, model_name,
                billed_cost, billed_input_tokens, billed_output_tokens,
                cache_read_tokens, cache_savings_cost
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    "root1",
                    1,
                    f"{today_str}T10:00:00Z",
                    "user",
                    "USER_INPUT",
                    "User Prompt",
                    "Prompting",
                    "User",
                    500,
                    "discovery",
                    "Gemini 4 Carbon",
                    0.0,
                    0,
                    0,
                    0,
                    0.0,
                ),
                (
                    "root1",
                    2,
                    f"{today_str}T10:05:00Z",
                    "assistant",
                    "PLANNER_RESPONSE",
                    "Agent Reasoning & Text",
                    "Reasoning",
                    "Planner",
                    102_000,
                    "execution",
                    "Gemini 4 Carbon",
                    0.10,
                    100_000,
                    2_000,
                    80_000,
                    0.304,
                ),
                (
                    "sub1",
                    1,
                    f"{today_str}T10:06:00Z",
                    "assistant",
                    "PLANNER_RESPONSE",
                    "Agent Reasoning & Text",
                    "Reasoning",
                    "Planner",
                    41_000,
                    "execution",
                    "Gemini 4 Carbon",
                    0.09,
                    40_000,
                    1_000,
                    20_000,
                    0.076,
                ),
                (
                    "zero1",
                    1,
                    f"{today_str}T09:00:00Z",
                    "user",
                    "USER_INPUT",
                    "User Prompt",
                    "Prompting",
                    "User",
                    200,
                    "discovery",
                    "Gemini 4 Carbon",
                    0.0,
                    0,
                    0,
                    0,
                    0.0,
                ),
            ],
        )
        conn.commit()
        for cid in ("root1", "sub1", "zero1"):
            refresh_conversation_rollups(conn, cid)

        assert api_routes._compute_cache_hit_rate(0, 0) == 0.0
        assert api_routes._compute_cache_hit_rate(500, 0) == 0.0
        assert api_routes._compute_cache_hit_rate(-100, 1_000) == 0.0
        assert api_routes._compute_cache_hit_rate(1_500, 1_000) == 100.0
        assert api_routes._compute_cache_hit_rate(80_000, 100_000) == 80.0

        summary = api_routes.query_summary_data(conn)
        assert summary["total_cache_read_tokens"] == 100_000
        assert summary["cache_hit_rate"] == pytest.approx(71.4, abs=0.1)
        assert summary["total_cache_savings_cost"] == pytest.approx(0.38, abs=0.01)

        timeline = api_routes.query_timeline_data(conn, days=7, tz="UTC")
        active_day = next(d for d in timeline if d["billed_input_tokens"] > 0)
        assert active_day["billed_input_tokens"] == 140_000
        assert active_day["cache_read_tokens"] == 100_000
        assert active_day["uncached_input_tokens"] == 40_000
        assert active_day["cache_hit_rate"] == pytest.approx(71.4, abs=0.1)
        assert active_day["cache_savings_cost"] == pytest.approx(0.38, abs=0.001)

        inactive_day = next(d for d in timeline if d["billed_input_tokens"] == 0)
        assert inactive_day["cache_read_tokens"] == 0
        assert inactive_day["uncached_input_tokens"] == 0
        assert inactive_day["cache_hit_rate"] == 0.0
        assert inactive_day["cache_savings_cost"] == 0.0

        convs = api_routes.query_conversations_list(conn, tz="UTC", view_mode="hierarchy")
        root = next(c for c in convs if c["id"] == "root1")
        assert root["cache_read_tokens"] == 80_000
        assert root["cache_hit_rate"] == 80.0
        assert root["cache_savings_cost"] == pytest.approx(0.304, abs=1e-4)
        assert root["fleet_cache_read_tokens"] == 100_000
        assert root["fleet_cache_hit_rate"] == pytest.approx(71.4, abs=0.1)
        assert root["fleet_cache_savings_cost"] == pytest.approx(0.38, abs=0.001)
        assert root["subagents"][0]["cache_read_tokens"] == 20_000
        assert root["subagents"][0]["cache_hit_rate"] == 50.0
        assert root["subagents"][0]["cache_savings_cost"] == pytest.approx(0.076, abs=1e-4)

        zero_conv = next(c for c in convs if c["id"] == "zero1")
        assert zero_conv["cache_read_tokens"] == 0
        assert zero_conv["cache_hit_rate"] == 0.0
        assert zero_conv["cache_savings_cost"] == 0.0

        details = api_routes.query_session_details(conn, "root1", tz="UTC")
        assert details["conversation"]["cache_read_tokens"] == 80_000
        assert details["conversation"]["cache_hit_rate"] == 80.0
        assert details["conversation"]["cache_savings_cost"] == pytest.approx(0.304, abs=1e-4)

        planner_step = next(s for s in details["steps"] if s["billed_input_tokens"] > 0)
        assert planner_step["cache_read_tokens"] == 80_000
        assert planner_step["cache_hit_rate"] == 80.0
        assert planner_step["cache_savings_cost"] == pytest.approx(0.304, abs=1e-4)

        non_planner = next(s for s in details["steps"] if s["billed_input_tokens"] == 0)
        assert non_planner["cache_read_tokens"] == 0
        assert non_planner["cache_hit_rate"] == 0.0
        assert non_planner["cache_savings_cost"] == 0.0
    finally:
        conn.close()


def test_cache_hit_rate_excludes_non_cacheable_models(tmp_path):
    """Non-cacheable models (Flash, Pro, Claude, GPT) must be excluded from cache hit rate denominators."""
    db_file = tmp_path / "cache_filter.db"
    init_db(db_file)
    conn = get_db_connection(db_file)
    try:
        today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        conn.executemany(
            """
            INSERT INTO conversations (
                id, title, project, model_name, created_at, updated_at,
                total_steps, total_tokens, billed_cost, billed_input_tokens,
                billed_output_tokens, cache_read_tokens, cache_savings_cost,
                parent_id, root_id, depth
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    "c_carbon",
                    "Carbon Root",
                    "projA",
                    "Gemini 4 Carbon",
                    f"{today_str}T10:00:00Z",
                    f"{today_str}T10:05:00Z",
                    1,
                    101_000,
                    0.10,
                    100_000,
                    1_000,
                    80_000,
                    0.304,
                    None,
                    "c_carbon",
                    0,
                ),
                (
                    "c_flash_sub",
                    "Flash Subagent",
                    "projA",
                    "Gemini 3.8 Flash (High)",
                    f"{today_str}T10:02:00Z",
                    f"{today_str}T10:04:00Z",
                    1,
                    50_500,
                    0.01,
                    50_000,
                    500,
                    0,
                    0.0,
                    "c_carbon",
                    "c_carbon",
                    1,
                ),
                (
                    "c_flash_root",
                    "Flash Root",
                    "projA",
                    "Gemini 3.8 Flash (High)",
                    f"{today_str}T11:00:00Z",
                    f"{today_str}T11:05:00Z",
                    1,
                    202_000,
                    0.03,
                    200_000,
                    2_000,
                    10_000,
                    0.0,
                    None,
                    "c_flash_root",
                    0,
                ),
            ],
        )
        conn.executemany(
            """
            INSERT INTO steps (
                conversation_id, step_index, created_at, source, step_type,
                category, activity, tool_or_source, est_tokens, phase,
                model_name, billed_cost, billed_input_tokens, billed_output_tokens,
                cache_read_tokens, cache_savings_cost
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    "c_carbon",
                    1,
                    f"{today_str}T10:00:05Z",
                    "planner",
                    "PLANNER_RESPONSE",
                    "context",
                    "Reasoning",
                    "Planner",
                    101_000,
                    "execution",
                    "Gemini 4 Carbon",
                    0.10,
                    100_000,
                    1_000,
                    80_000,
                    0.304,
                ),
                (
                    "c_carbon",
                    2,
                    f"{today_str}T10:01:05Z",
                    "planner",
                    "PLANNER_RESPONSE",
                    "context",
                    "Reasoning",
                    "Planner",
                    10_000,
                    "execution",
                    "Gemini 3.8 Flash (High)",
                    0.01,
                    20_000,
                    500,
                    5_000,
                    0.0,
                ),
                (
                    "c_flash_sub",
                    1,
                    f"{today_str}T10:02:05Z",
                    "planner",
                    "PLANNER_RESPONSE",
                    "context",
                    "Reasoning",
                    "Planner",
                    50_500,
                    "execution",
                    "Gemini 3.8 Flash (High)",
                    0.01,
                    50_000,
                    500,
                    0,
                    0.0,
                ),
                (
                    "c_flash_root",
                    1,
                    f"{today_str}T11:00:05Z",
                    "planner",
                    "PLANNER_RESPONSE",
                    "context",
                    "Reasoning",
                    "Planner",
                    202_000,
                    "execution",
                    "Gemini 3.8 Flash (High)",
                    0.03,
                    200_000,
                    2_000,
                    10_000,
                    0.0,
                ),
            ],
        )
        conn.commit()

        summary = api_routes.query_summary_data(conn)
        assert summary["total_billed_input_tokens"] == 350_000
        assert summary["cacheable_billed_input_tokens"] == 100_000
        assert summary["cacheable_cache_read_tokens"] == 80_000
        assert summary["cache_hit_rate"] == 80.0

        convs = api_routes.query_conversations_list(conn, tz="UTC", view_mode="hierarchy")
        carbon_root = next(c for c in convs if c["id"] == "c_carbon")
        assert carbon_root["cache_hit_rate"] == 80.0
        assert carbon_root["fleet_cache_hit_rate"] == 80.0
        assert carbon_root["subagents"][0]["cache_hit_rate"] == 0.0
        flash_root = next(c for c in convs if c["id"] == "c_flash_root")
        assert flash_root["cache_hit_rate"] == 0.0

        details = api_routes.query_session_details(conn, "c_carbon", tz="UTC")
        assert details["conversation"]["cache_hit_rate"] == 80.0
        assert details["steps"][0]["cache_hit_rate"] == 80.0
        assert details["steps"][1]["cache_hit_rate"] == 0.0
    finally:
        conn.close()


def test_dashboard_cache_rate_frontend_rendering():
    """Verifies KPI cache sub-label, Hygiene diagnostics card, Cache Split timeline mode,
    tooltip footers, and Session Deep-Dive modal cache scorecard/column in Node.js."""
    script_path = (
        Path(__file__).resolve().parent.parent
        / "src"
        / "context_monitor"
        / "dashboard"
        / "static"
        / "script.js"
    )
    code = script_path.read_text(encoding="utf-8")

    node_script = f"""
    const code = {json.dumps(code)};

    function createMockElement(id = '') {{
      const classes = new Set();
      return {{
        id,
        textContent: '',
        innerHTML: '',
        title: '',
        value: '',
        style: {{}},
        children: [],
        className: '',
        classList: {{
          add: (...c) => c.forEach(x => classes.add(x)),
          remove: (...c) => c.forEach(x => classes.delete(x)),
          contains: (c) => classes.has(c),
          toggle: (c, f) => {{
            if (f === true) classes.add(c);
            else if (f === false) classes.delete(c);
            else if (classes.has(c)) classes.delete(c);
            else classes.add(c);
          }}
        }},
        getContext: () => ({{}}),
        appendChild: function(child) {{ this.children.push(child); }}
      }};
    }}

    const ids = [
      'kpiTokens', 'kpiChars', 'kpiConvs', 'kpiDateRange', 'kpiSteps', 'kpiAvgSteps',
      'kpiTools', 'kpiDuration', 'kpiPairingSub', 'cardActiveTime', 'kpiCost',
      'kpiBilledTokens', 'kpiCacheSavings', 'cardApiValue',
      'diagReReadRate', 'diagReReadBar', 'diagReReadCount', 'diagReReadWaste', 'cardDiagReRead',
      'diagResilienceRate', 'diagResilienceBar', 'diagErrorCount', 'cardDiagResilience',
      'diagCacheRate', 'diagCacheBar', 'diagCacheTokens', 'diagCacheSavings', 'cardDiagCacheRate',
      'timelineChart', 'btnTmStacked', 'btnTmAggregate', 'btnTmCache',
      'btnCycle', 'btn7d', 'btn14d', 'btn30d', 'btnAll',
      'modalTitle', 'modalSub', 'modalModel', 'modalAutonomy', 'modalAutonomyCard',
      'modalThinking', 'modalThinkingCard', 'modalReReads', 'modalReReadsCard',
      'modalCodeLines', 'modalCodeLinesCard', 'modalCacheRate', 'modalCacheRateCard',
      'modalCompactionScore', 'modalCompactionCard', 'modalCompactionBanner',
      'modalTopConsumers', 'modalStepList'
    ];
    const elements = {{}};
    for (const id of ids) elements[id] = createMockElement(id);

    const mockDocument = {{
      getElementById: (id) => elements[id] || null,
      createElement: () => createMockElement(),
      querySelectorAll: () => [],
      addEventListener: () => {{}}
    }};

    const mockChart = {{
      defaults: {{ font: {{}}, elements: {{}}, plugins: {{}} }},
      register: () => {{}}
    }};

    const sessionPayload = {{
      conversation: {{
        id: 'c1',
        title: 'Cache Session',
        created_at: '2026-12-01 10:00:00',
        model_name: 'Gemini 4 Carbon',
        billed_input_tokens: 100000,
        cache_read_tokens: 80000,
        cache_hit_rate: 80.0,
        cache_savings_cost: 0.304,
        redundant_file_reads: 2,
        tool_calls_count: 10,
        user_prompts: 2
      }},
      steps: [
        {{
          step_index: 1,
          activity: 'Prompting',
          tool_or_source: 'User',
          est_tokens: 500,
          billed_cost: 0.0,
          billed_input_tokens: 0,
          cache_read_tokens: 0,
          cache_hit_rate: 0.0,
          cache_savings_cost: 0.0,
          model_name: null,
          detail: 'Start'
        }},
        {{
          step_index: 2,
          activity: 'Reasoning',
          tool_or_source: 'Planner',
          est_tokens: 102000,
          billed_cost: 0.10,
          billed_input_tokens: 100000,
          cache_read_tokens: 80000,
          cache_hit_rate: 80.0,
          cache_savings_cost: 0.304,
          model_name: 'Gemini 4 Carbon',
          detail: 'Reply'
        }}
      ],
      top_consumers: []
    }};

    const mockFetch = async (url) => {{
      if (String(url).includes('/api/session/')) {{
        return {{ json: async () => sessionPayload }};
      }}
      return {{ json: async () => [] }};
    }};
    global.fetch = mockFetch;

    const mockWindow = {{
      location: {{ search: '' }},
      addEventListener: () => {{}},
      history: {{ pushState: () => {{}} }},
      fetch: mockFetch
    }};

    const fn = new Function('window', 'document', 'Chart', 'lucide', 'fetch', `
      let capturedConfig = null;
      ${{code.replace(
        'function upsertChart(existingChart, canvas, config) {{',
        'function upsertChart(existingChart, canvas, config) {{ if (canvas && canvas.id === "timelineChart") capturedConfig = config; return {{ update: () => {{}} }};'
      )}}
      return {{
        renderKPIs,
        renderTimelineChart,
        setTimelineViewMode: window.setTimelineViewMode,
        setAllTimelineData: (d) => {{ allTimelineData = d; }},
        setCycleTimelineData: (d) => {{ cycleTimelineData = d; }},
        inspectSession,
        getConfig: () => capturedConfig
      }};
    `);

    const api = fn(mockWindow, mockDocument, mockChart, {{ createIcons: () => {{}} }}, mockFetch);

    (async () => {{
      const assert = (cond, msg) => {{ if (!cond) throw new Error(msg); }};

      // 1. renderKPIs with cached input
      api.renderKPIs({{
        total_billed_cost: 12.5,
        total_billed_input_tokens: 1000000,
        total_billed_output_tokens: 50000,
        total_cache_read_tokens: 750000,
        cache_hit_rate: 75.0,
        total_cache_savings_cost: 2.8,
        re_read_rate: 12.5,
        total_re_reads: 4,
        re_read_waste_tokens: 3000
      }});
      assert(elements.diagCacheRate.textContent === '75.0%', `diagCacheRate: ${{elements.diagCacheRate.textContent}}`);
      assert(elements.diagCacheBar.style.width === '75%', `diagCacheBar width: ${{elements.diagCacheBar.style.width}}`);
      assert(elements.diagCacheTokens.textContent === '750.0k / 1.00M in', `diagCacheTokens: ${{elements.diagCacheTokens.textContent}}`);
      assert(elements.diagCacheSavings.textContent === '$2.80 saved', `diagCacheSavings: ${{elements.diagCacheSavings.textContent}}`);
      assert(elements.kpiCacheSavings.textContent === '75.0% cached · $2.80 saved', `kpiCacheSavings: ${{elements.kpiCacheSavings.textContent}}`);
      assert(elements.cardApiValue.title.includes('$2.80'), `cardApiValue.title missing savings: ${{elements.cardApiValue.title}}`);
      assert(!elements.cardDiagReRead.title.includes('Context cache health'), `cardDiagReRead.title still has Context cache health`);
      assert(elements.cardDiagReRead.title.includes('File re-read health:'), `cardDiagReRead.title missing File re-read health:`);

      // 1b. renderKPIs with separate cacheable_* fields (non-cacheable models excluded)
      api.renderKPIs({{
        total_billed_cost: 20.0,
        total_billed_input_tokens: 40000000,
        total_billed_output_tokens: 100000,
        total_cache_read_tokens: 12400000,
        cacheable_billed_input_tokens: 16000000,
        cacheable_cache_read_tokens: 12000000,
        cache_hit_rate: 75.0,
        total_cache_savings_cost: 21.0,
        re_read_rate: 10.0,
        total_re_reads: 2,
        re_read_waste_tokens: 1500
      }});
      assert(elements.diagCacheRate.textContent === '75.0%', `cacheable diagCacheRate: ${{elements.diagCacheRate.textContent}}`);
      assert(elements.diagCacheTokens.textContent === '12.00M / 16.00M in', `cacheable diagCacheTokens: ${{elements.diagCacheTokens.textContent}}`);

      // 2. renderKPIs with zero billed input
      api.renderKPIs({{
        total_billed_cost: 0,
        total_billed_input_tokens: 0,
        total_billed_output_tokens: 0,
        total_cache_read_tokens: 0,
        cache_hit_rate: 0,
        total_cache_savings_cost: 0
      }});
      assert(elements.kpiCacheSavings.textContent === 'No cached input yet', `zero input kpiCacheSavings: ${{elements.kpiCacheSavings.textContent}}`);

      // 3. Cache Split timeline mode + tooltip formatting + footer across modes
      const timelineDays = [
        {{
          day: '2026-12-01',
          sessions: 2,
          steps: 10,
          tokens: 105000,
          cost: 0.50,
          billed_input_tokens: 100000,
          cache_read_tokens: 80000,
          uncached_input_tokens: 20000,
          cache_hit_rate: 80.0,
          cache_savings_cost: 0.304,
          projects: {{ projA: 105000 }}
        }},
        {{
          day: '2026-12-02',
          sessions: 0,
          steps: 0,
          tokens: 0,
          cost: 0.0,
          billed_input_tokens: 0,
          cache_read_tokens: 0,
          uncached_input_tokens: 0,
          cache_hit_rate: 0.0,
          cache_savings_cost: 0.0,
          projects: {{}}
        }}
      ];
      api.setCycleTimelineData(timelineDays);
      api.setTimelineViewMode('cache');
      const cfgCache = api.getConfig();
      assert(cfgCache.options.animation === false, 'Cache chart animation must be false');
      assert(cfgCache.options.scales.x.stacked === true, 'x.stacked must be true');
      assert(cfgCache.options.scales.y.stacked === true, 'y.stacked must be true');
      assert(cfgCache.options.scales.yCache && cfgCache.options.scales.yCache.min === 0 && cfgCache.options.scales.yCache.max === 100, 'yCache axis 0-100 required');
      assert(!cfgCache.options.scales.y1 && !cfgCache.options.scales.yCost, 'y1/yCost must be omitted in cache mode');

      const dsCached = cfgCache.data.datasets.find(d => d.label === 'Cached Input');
      const dsUncached = cfgCache.data.datasets.find(d => d.label === 'Uncached Input');
      const dsRate = cfgCache.data.datasets.find(d => d.label === 'Cache Hit Rate (%)');
      assert(dsCached && dsCached.borderColor === '#10b981' && JSON.stringify(dsCached.data) === JSON.stringify([80000, 0]), `Cached Input dataset invalid: ${{JSON.stringify(dsCached)}}`);
      assert(dsUncached && dsUncached.borderColor === '#6366f1' && JSON.stringify(dsUncached.data) === JSON.stringify([20000, 0]), `Uncached Input dataset invalid: ${{JSON.stringify(dsUncached)}}`);
      assert(dsRate && dsRate.borderColor === '#22d3ee' && dsRate.yAxisID === 'yCache' && dsRate.data[0] === 80.0 && dsRate.data[1] === null, `Cache Hit Rate dataset invalid: ${{JSON.stringify(dsRate)}}`);

      const cacheLabelCb = cfgCache.options.plugins.tooltip.callbacks.label;
      const rateTooltip = cacheLabelCb({{ dataset: dsRate, parsed: {{ y: 80.0 }}, raw: 80.0, dataIndex: 0 }});
      assert(rateTooltip === 'Cache Hit Rate (%): 80.0%', `rateTooltip: ${{rateTooltip}}`);
      const cachedTooltip = cacheLabelCb({{ dataset: dsCached, parsed: {{ y: 80000 }}, raw: 80000, dataIndex: 0 }});
      assert(cachedTooltip.includes('80.0k'), `cachedTooltip: ${{cachedTooltip}}`);

      const cacheFooterCb = cfgCache.options.plugins.tooltip.callbacks.footer;
      const cacheFooter = cacheFooterCb([{{ dataIndex: 0 }}]);
      assert(cacheFooter.includes('Cache Hit: 80.0% ($0.30 saved)'), `cacheFooter: ${{cacheFooter}}`);
      const zeroFooter = cacheFooterCb([{{ dataIndex: 1 }}]);
      assert(!zeroFooter.includes('Cache Hit:'), `zeroFooter should not include Cache Hit: ${{zeroFooter}}`);

      // Aggregate mode footer enrichment
      api.setTimelineViewMode('aggregate');
      const cfgAgg = api.getConfig();
      const aggFooter = cfgAgg.options.plugins.tooltip.callbacks.footer([{{ dataIndex: 0 }}]);
      assert(aggFooter.includes('Cache Hit: 80.0% ($0.30 saved)'), `aggFooter: ${{aggFooter}}`);

      // Stacked mode footer enrichment
      api.setTimelineViewMode('stacked');
      const cfgStacked = api.getConfig();
      const stackedFooter = cfgStacked.options.plugins.tooltip.callbacks.footer([{{ dataIndex: 0 }}]);
      assert(stackedFooter.includes('Cache Hit: 80.0% ($0.30 saved)'), `stackedFooter: ${{stackedFooter}}`);

      // 4. Session Deep-Dive modal
      await api.inspectSession('c1');
      assert(elements.modalCacheRate.textContent === '80.0%', `modalCacheRate: ${{elements.modalCacheRate.textContent}}`);
      assert(!elements.modalReReadsCard.title.includes('Context cache health'), 'modalReReadsCard still has Context cache health');
      assert(elements.modalReReadsCard.title.includes('File re-read health:'), 'modalReReadsCard missing File re-read health:');
      const stepHtmls = elements.modalStepList.children.map(tr => tr.innerHTML);
      assert(stepHtmls.some(h => h.includes('colspan="7"')), `Expected colspan="7" on banners: ${{JSON.stringify(stepHtmls)}}`);
      assert(!stepHtmls.some(h => h.includes('colspan="6"')), `Unexpected colspan="6" on banners: ${{JSON.stringify(stepHtmls)}}`);
      assert(stepHtmls.some(h => h.includes('80.0%')), `Expected 80.0% in Cache column: ${{JSON.stringify(stepHtmls)}}`);
      assert(stepHtmls.some(h => h.includes('—')), `Expected — in Cache column for zero-input step: ${{JSON.stringify(stepHtmls)}}`);

      console.log(JSON.stringify({{ status: 'ok' }}));
    }})().catch(err => {{
      console.error(err);
      process.exit(1);
    }});
    """

    res = subprocess.run(
        ["node", "-e", node_script], capture_output=True, text=True, cwd=Path.cwd()
    )
    assert res.returncode == 0, f"Node script failed: {res.stderr}"
    out = json.loads(res.stdout.strip().splitlines()[-1])
    assert out["status"] == "ok"


def _seed_unmigrated_legacy_db(db_file: Path) -> None:
    """Creates a pre-cache SQLite DB lacking cache_read_tokens, cache_savings_cost, and models_used."""
    import sqlite3

    now_utc = datetime.now(timezone.utc).replace(microsecond=0)
    today_utc = now_utc.replace(hour=0, minute=0, second=0)
    reset_utc = today_utc + timedelta(days=5, hours=12, minutes=30)
    start_utc = reset_utc - timedelta(days=7)
    before_boundary = (start_utc - timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S")
    after_boundary = (start_utc + timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
    child_ts = (today_utc - timedelta(hours=12)).strftime("%Y-%m-%dT%H:%M:%SZ")
    start_hour = start_utc.strftime("%Y-%m-%dT%H")

    conn = sqlite3.connect(str(db_file))
    try:
        conn.executescript(
            """
            CREATE TABLE conversations (
                id TEXT PRIMARY KEY,
                title TEXT,
                project TEXT,
                model_name TEXT,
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
        conn.execute(
            """
            INSERT INTO quota_state (bucket_id, group_name, window, remaining_fraction, reset_time, calibrated_capacity, fetched_at)
            VALUES ('gemini-weekly', 'Gemini Weekly', 'weekly', 0.85, ?, 500.0, ?)
            """,
            (reset_utc.strftime("%Y-%m-%dT%H:%M:%SZ"), now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")),
        )
        conn.execute(
            """
            INSERT INTO conversations (
                id, title, project, model_name, created_at, updated_at,
                total_steps, total_tokens, billed_cost, billed_input_tokens, billed_output_tokens,
                parent_id, root_id, depth
            ) VALUES ('c1', 'Legacy Root', 'legacy-proj', 'Gemini 4 Carbon', ?, ?, 2, 1500, 0.40, 1200, 300, NULL, 'c1', 0)
            """,
            (before_boundary, after_boundary),
        )
        conn.execute(
            """
            INSERT INTO conversations (
                id, title, project, model_name, created_at, updated_at,
                total_steps, total_tokens, billed_cost, billed_input_tokens, billed_output_tokens,
                parent_id, root_id, depth, subagent_role, invoking_step_index
            ) VALUES ('c2', 'Legacy Child', 'legacy-proj', 'Gemini 4 Carbon', ?, ?, 1, 500, 0.10, 400, 100, 'c1', 'c1', 1, 'Worker', 2)
            """,
            (child_ts, child_ts),
        )
        conn.execute(
            """
            INSERT INTO steps (
                conversation_id, step_index, created_at, source, category, activity,
                est_tokens, phase, model_name, billed_cost, billed_input_tokens, billed_output_tokens
            ) VALUES
            ('c1', 1, ?, 'model', 'assistant', 'Planning', 500, 'planning', 'Gemini 4 Carbon', 0.15, 400, 100),
            ('c1', 2, ?, 'model', 'assistant', 'Coding', 1000, 'execution', 'Gemini 4 Carbon', 0.25, 800, 200),
            ('c2', 1, ?, 'model', 'assistant', 'Testing', 500, 'verification', 'Gemini 4 Carbon', 0.10, 400, 100)
            """,
            (before_boundary, after_boundary, child_ts),
        )
        conn.execute(
            """
            INSERT INTO hourly_step_rollups (hour_key, conversation_id, step_count, est_tokens, billed_tokens, billed_cost)
            VALUES (?, 'c1', 2, 1500, 1500, 0.40)
            """,
            (start_hour,),
        )
        conn.commit()
    finally:
        conn.close()


def test_api_routes_tolerate_unmigrated_legacy_db(tmp_path: Path, monkeypatch):
    """Unmigrated pre-cache DBs must work across all api_routes queries and auto-migrate in entrypoints."""
    monkeypatch.setattr(
        "context_monitor.quota.discover_language_server_credentials",
        lambda *args, **kwargs: (None, None),
    )

    legacy_db = tmp_path / "legacy_api.db"
    _seed_unmigrated_legacy_db(legacy_db)

    with get_db_connection(legacy_db) as conn:
        summary = api_routes.query_summary_data(conn)
        assert summary["total_convs"] == 2
        assert summary["total_billed_input_tokens"] == 1600
        assert summary["total_cache_read_tokens"] == 0
        assert summary["cache_hit_rate"] == 0.0
        assert summary["total_cache_savings_cost"] == 0.0

        tl_7 = api_routes.query_timeline_data(conn, days=7, tz="UTC")
        assert len(tl_7) == 7
        assert sum(d["tokens"] for d in tl_7) == 2000
        assert all(d["cache_read_tokens"] == 0 for d in tl_7)
        assert all(d["cache_hit_rate"] == 0.0 for d in tl_7)
        assert all(d["cache_savings_cost"] == 0.0 for d in tl_7)

        tl_cycle = api_routes.query_timeline_data(conn, days="cycle", tz="UTC")
        assert tl_cycle[0]["steps"] == 1
        assert tl_cycle[0]["tokens"] == 1000
        assert all(d["cache_read_tokens"] == 0 for d in tl_cycle)
        assert all(d["cache_hit_rate"] == 0.0 for d in tl_cycle)
        assert all(d["cache_savings_cost"] == 0.0 for d in tl_cycle)

        convs_hier = api_routes.query_conversations_list(conn, tz="UTC", view_mode="hierarchy")
        assert len(convs_hier) == 1
        root_conv = convs_hier[0]
        assert root_conv["id"] == "c1"
        assert root_conv["cache_read_tokens"] == 0
        assert root_conv["cache_hit_rate"] == 0.0
        assert root_conv["cache_savings_cost"] == 0.0
        assert root_conv["fleet_cache_read_tokens"] == 0
        assert root_conv["fleet_cache_hit_rate"] == 0.0
        assert root_conv["fleet_cache_savings_cost"] == 0.0
        assert len(root_conv["subagents"]) == 1
        assert root_conv["subagents"][0]["cache_read_tokens"] == 0
        assert root_conv["subagents"][0]["cache_hit_rate"] == 0.0
        assert root_conv["subagents"][0]["cache_savings_cost"] == 0.0

        convs_flat = api_routes.query_conversations_list(conn, tz="UTC", view_mode="flat")
        assert len(convs_flat) == 2
        assert all(c["cache_read_tokens"] == 0 for c in convs_flat)
        assert all(c["cache_hit_rate"] == 0.0 for c in convs_flat)
        assert all(c["cache_savings_cost"] == 0.0 for c in convs_flat)

        details = api_routes.query_session_details(conn, "c1", tz="UTC")
        assert details is not None
        assert details["conversation"]["cache_read_tokens"] == 0
        assert details["conversation"]["cache_hit_rate"] == 0.0
        assert details["conversation"]["cache_savings_cost"] == 0.0
        assert len(details["steps"]) == 2
        assert all(s["cache_read_tokens"] == 0 for s in details["steps"])
        assert all(s["cache_hit_rate"] == 0.0 for s in details["steps"])
        assert all(s["cache_savings_cost"] == 0.0 for s in details["steps"])

        direct_analytics = api_routes.get_analytics_data(conn, tz="UTC")
        assert direct_analytics["summary"]["total_cache_read_tokens"] == 0
        direct_details = api_routes.get_conversation_details(conn, "c1", tz="UTC")
        assert direct_details is not None
        assert direct_details["conversation"]["cache_read_tokens"] == 0

    # Read-only DB guard: if init_db raises OperationalError, db_path entrypoints still succeed
    import sqlite3

    legacy_db_ro = tmp_path / "legacy_readonly.db"
    _seed_unmigrated_legacy_db(legacy_db_ro)

    def _raise_readonly(_conn):
        raise sqlite3.OperationalError("attempt to write a readonly database")

    with monkeypatch.context() as mp:
        mp.setattr("context_monitor.db.init_db", _raise_readonly)
        ro_analytics = api_routes.get_analytics_data(db_path=legacy_db_ro, tz="UTC")
        assert ro_analytics["summary"]["total_cache_read_tokens"] == 0
        ro_details = api_routes.get_conversation_details("c1", db_path=legacy_db_ro, tz="UTC")
        assert ro_details is not None
        assert ro_details["conversation"]["cache_read_tokens"] == 0

    # Direct db_path entrypoints must auto-migrate the DB schema via init_db(c)
    legacy_db_analytics = tmp_path / "legacy_analytics_entrypoint.db"
    _seed_unmigrated_legacy_db(legacy_db_analytics)
    analytics_payload = api_routes.get_analytics_data(db_path=legacy_db_analytics, tz="UTC")
    assert analytics_payload["summary"]["total_cache_read_tokens"] == 0
    assert analytics_payload["summary"]["cache_hit_rate"] == 0.0
    assert analytics_payload["summary"]["total_cache_savings_cost"] == 0.0
    with get_db_connection(legacy_db_analytics) as conn_a:
        step_cols_a = {r[1] for r in conn_a.execute("PRAGMA table_info(steps)").fetchall()}
        assert {"cache_read_tokens", "cache_savings_cost"}.issubset(step_cols_a)

    legacy_db_details = tmp_path / "legacy_details_entrypoint.db"
    _seed_unmigrated_legacy_db(legacy_db_details)
    details_payload = api_routes.get_conversation_details("c1", db_path=legacy_db_details, tz="UTC")
    assert details_payload is not None
    assert details_payload["conversation"]["cache_read_tokens"] == 0
    assert details_payload["conversation"]["cache_hit_rate"] == 0.0
    assert details_payload["conversation"]["cache_savings_cost"] == 0.0
    with get_db_connection(legacy_db_details) as conn_d:
        step_cols_d = {r[1] for r in conn_d.execute("PRAGMA table_info(steps)").fetchall()}
        assert {"cache_read_tokens", "cache_savings_cost"}.issubset(step_cols_d)


def test_session_details_fleet_uses_post_checkpoint_native_active_tokens(tmp_path: Path):
    """Verifies query_session_details computes fleet node active_tokens/context_pct from post-checkpoint PLANNER_RESPONSE native tokens while preserving cumulative total_tokens."""
    db_file = tmp_path / "test_fleet_active_cap.db"
    init_db(db_file)

    with get_db_connection(db_file) as conn:
        conn.execute(
            """
            INSERT INTO conversations (
                id, title, project, model_name, created_at, updated_at,
                total_steps, total_tokens, billed_cost, billed_input_tokens, billed_output_tokens,
                parent_id, root_id, depth, subagent_role, subagent_type
            ) VALUES (
                'root-cap', 'Root Coordinator', 'test-proj', 'Gemini 4 Neon (High)',
                '2026-12-04T10:00:00Z', '2026-12-04T10:10:00Z',
                5, 300000, 1.50, 260000, 3000,
                NULL, 'root-cap', 0, 'Root Coordinator', 'self'
            )
            """
        )
        conn.execute(
            """
            INSERT INTO conversations (
                id, title, project, model_name, created_at, updated_at,
                total_steps, total_tokens, billed_cost, billed_input_tokens, billed_output_tokens,
                parent_id, root_id, depth, subagent_role, subagent_type, invoking_step_index
            ) VALUES (
                'child-cap', 'Child Worker', 'test-proj', 'Gemini 4 Hydrogen (High)',
                '2026-12-04T10:02:00Z', '2026-12-04T10:08:00Z',
                2, 150000, 0.50, 120000, 1000,
                'root-cap', 'root-cap', 1, 'Worker', 'subagent', 3
            )
            """
        )
        conn.executemany(
            """
            INSERT INTO steps (
                conversation_id, step_index, created_at, source, step_type,
                category, activity, tool_or_source, est_tokens, thinking_tokens,
                phase, model_name, billed_cost, billed_input_tokens, billed_output_tokens, cache_read_tokens
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                # root-cap: pre-checkpoint planner + CHECKPOINT with outlier billed_input + post-checkpoint planner + post-PR generic + ephemeral
                ("root-cap", 1, "2026-12-04T10:00:00Z", "assistant", "PLANNER_RESPONSE", "Agent Reasoning", "Plan", "Planner", 5000, 0, "execution", "Gemini 4 Neon (High)", 0.80, 200000, 2000, 0),
                ("root-cap", 2, "2026-12-04T10:01:00Z", "system", "CHECKPOINT", "Context Summaries", "Checkpoint", "System", 6000, 0, "execution", "Gemini 4 Neon (High)", 0.0, 250000, 0, 0),
                ("root-cap", 3, "2026-12-04T10:02:00Z", "assistant", "PLANNER_RESPONSE", "Agent Reasoning", "Plan", "Planner", 2000, 0, "execution", "Gemini 4 Neon (High)", 0.70, 60000, 1000, 40000),
                ("root-cap", 4, "2026-12-04T10:03:00Z", "tool", "GENERIC", "Tool Output", "Read", "read_file", 4000, 0, "execution", "Gemini 4 Neon (High)", 0.0, 0, 0, 0),
                ("root-cap", 5, "2026-12-04T10:04:00Z", "system", "EPHEMERAL_MESSAGE", "System: Ephemeral", "Inject", "System", 500, 0, "execution", "Gemini 4 Neon (High)", 0.0, 0, 0, 0),
                # child-cap: pre-checkpoint planner + fresh CHECKPOINT (no post-checkpoint planner yet -> falls back to post-CP SUM(est_tokens)=3500)
                ("child-cap", 4, "2026-12-04T10:03:00Z", "assistant", "PLANNER_RESPONSE", "Agent Reasoning", "Plan", "Planner", 2000, 0, "execution", "Gemini 4 Hydrogen (High)", 0.50, 120000, 1000, 0),
                ("child-cap", 5, "2026-12-04T10:04:00Z", "system", "CHECKPOINT", "Context Summaries", "Checkpoint", "System", 3500, 0, "execution", "Gemini 4 Hydrogen (High)", 0.0, 0, 0, 0),
            ],
        )
        conn.commit()

        with patch(
            "context_monitor.quota.discover_language_server_credentials",
            return_value=(None, None),
        ):
            result = api_routes.query_session_details(conn, "root-cap")

    assert result is not None
    root_node = next(n for n in result["fleet_nodes"] if n["id"] == "root-cap")
    assert root_node["active_tokens"] == 65000
    assert root_node["max_tokens"] == 512000
    assert root_node["context_pct"] == 12.7
    assert root_node["total_tokens"] == 300000

    child_node = next(n for n in result["fleet_nodes"] if n["id"] == "child-cap")
    assert child_node["active_tokens"] == 3500
    assert child_node["max_tokens"] == 512000
    assert child_node["context_pct"] == 0.7
    assert child_node["total_tokens"] == 150000


def test_timeline_per_cycle_and_per_bucket_quota_pct(tmp_path: Path):
    """Timeline uses historical cycle capacity and separates Gemini vs 3P weekly quota."""
    import json
    import shutil
    import subprocess
    from context_monitor.db import get_db_connection, init_db, upsert_quota_state

    db_file = tmp_path / "timeline_quota.db"
    init_db(db_file)
    with get_db_connection(db_file) as conn:
        conn.execute(
            "INSERT INTO conversations (id, title, project, model_name) VALUES ('c-gem', 'G', 'proj-a', 'Gemini 4 Neon (High)')"
        )
        conn.execute(
            "INSERT INTO conversations (id, title, project, model_name) VALUES ('c-3p', 'C', 'proj-a', 'Claude Opus 5.5 (High)')"
        )
        conn.executemany(
            """
            INSERT INTO steps (
                conversation_id, step_index, created_at, source, step_type,
                model_name, billed_cost, billed_input_tokens, billed_output_tokens
            ) VALUES (?, ?, ?, 'assistant', 'PLANNER_RESPONSE', ?, ?, 1000, 500)
            """,
            [
                # Historical Gemini cycle (2026-12-05 -> 2026-12-12, old_rem=0.0 -> cap=$2000):
                # 2026-12-11 has $332 Gemini => 16.60% (NOT $332/$560 = 59.29%)
                ("c-gem", 1, "2026-12-10T18:00:00Z", "Gemini 4 Neon (High)", 1668.0),
                ("c-gem", 2, "2026-12-11T18:00:00Z", "Gemini 4 Neon (High)", 332.0),
                # Historical 3P cycle (2026-12-05 -> 2026-12-12, old_rem=0.50 -> cap=$200):
                # 2026-12-09 has $100 Gemini (5.00%) + $40 3P (20.00%)
                ("c-gem", 3, "2026-12-09T18:00:00Z", "Gemini 4 Neon (High)", 0.0),
                ("c-3p", 1, "2026-12-09T18:00:00Z", "Claude Opus 5.5 (High)", 100.0),
                # Active Gemini cycle (after 2026-12-12, calibrated_capacity=$560)
                ("c-gem", 4, "2026-12-14T18:00:00Z", "Gemini Neon (High)", 56.0),
            ],
        )
        conn.executemany(
            """
            INSERT INTO quota_reset_events (
                bucket_id, group_name, window, event_type, reset_at, detected_at,
                old_remaining_fraction, new_remaining_fraction, delta_fraction,
                old_reset_time, new_reset_time, source
            ) VALUES (?, ?, 'weekly', 'scheduled', ?, ?, ?, 1.0, ?, ?, '', 'python')
            """,
            [
                (
                    "gemini-weekly",
                    "Gemini Models",
                    "2026-12-12T22:00:00Z",
                    "2026-12-12T22:00:00Z",
                    0.0,
                    1.0,
                    "2026-12-12T22:00:00Z",
                ),
                (
                    "3p-weekly",
                    "Claude and GPT models",
                    "2026-12-12T04:00:00Z",
                    "2026-12-12T04:00:00Z",
                    0.5,
                    0.5,
                    "2026-12-12T04:00:00Z",
                ),
            ],
        )
        upsert_quota_state(
            conn,
            [
                {
                    "bucket_id": "gemini-weekly",
                    "group_name": "Gemini Models",
                    "window": "weekly",
                    "remaining_fraction": 0.90,
                    "reset_time": "2026-12-19T22:00:00Z",
                    "calibrated_capacity": 560.0,
                    "fetched_at": "2026-12-14T18:00:00Z",
                },
                {
                    "bucket_id": "3p-weekly",
                    "group_name": "Claude and GPT models",
                    "window": "weekly",
                    "remaining_fraction": 1.0,
                    "reset_time": "2026-12-19T04:00:00Z",
                    "calibrated_capacity": 240.0,
                    "fetched_at": "2026-12-14T18:00:00Z",
                },
            ],
        )
        conn.commit()

        timeline = api_routes.query_timeline_data(conn, days=None, tz="UTC")
        by_day = {item["day"]: item for item in timeline}

        assert by_day["2026-12-11"]["gemini_weekly_capacity"] == 2000.0
        assert by_day["2026-12-11"]["gemini_quota_pct"] == 16.6
        assert by_day["2026-12-11"]["threep_quota_pct"] == 0.0

        assert by_day["2026-12-09"]["threep_cost"] == 100.0
        assert by_day["2026-12-09"]["threep_weekly_capacity"] == 200.0
        assert by_day["2026-12-09"]["threep_quota_pct"] == 50.0

        assert by_day["2026-12-14"]["gemini_weekly_capacity"] == 560.0
        assert by_day["2026-12-14"]["gemini_quota_pct"] == 10.0

    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")

    js_path = (
        Path(__file__).resolve().parents[1]
        / "src"
        / "context_monitor"
        / "dashboard"
        / "static"
        / "script.js"
    )
    js_code = js_path.read_text(encoding="utf-8")
    harness = f"""
    const jsCode = {json.dumps(js_code)};
    const mockDocument = {{
      getElementById: () => ({{ getContext: () => ({{}}), addEventListener: () => {{}}, classList: {{ add: () => {{}}, remove: () => {{}}, toggle: () => {{}}, contains: () => false }} }}),
      querySelectorAll: () => [],
      addEventListener: () => {{}},
      body: {{ classList: {{ contains: () => false, add: () => {{}}, remove: () => {{}} }} }}
    }};
    const mockWindow = {{
      location: {{ search: '', href: 'http://localhost/', pathname: '/', hash: '' }},
      history: {{ pushState: () => {{}} }},
      addEventListener: () => {{}}
    }};
    const mockChart = Object.assign(function() {{}}, {{ register: () => {{}}, defaults: {{}} }});
    const fn = new Function('window', 'document', 'Chart', 'lucide', 'fetch', `
      ${{jsCode}}
      return {{ formatDayQuotaPctLabel, formatSegmentQuotaPctLabel }};
    `);
    const api = fn(mockWindow, mockDocument, mockChart, {{ createIcons: () => {{}} }}, () => Promise.resolve({{}}));
    console.log(JSON.stringify({{
      gemOnly: api.formatDayQuotaPctLabel({{ gemini_cost: 332, threep_cost: 0, gemini_quota_pct: 16.6, threep_quota_pct: 0, gemini_weekly_capacity: 2000 }}, 332),
      mixed: api.formatDayQuotaPctLabel({{ gemini_cost: 423.54, threep_cost: 5.63, gemini_quota_pct: 21.11, threep_quota_pct: 2.83 }}, 429.17),
      only3p: api.formatDayQuotaPctLabel({{ gemini_cost: 0, threep_cost: 100, gemini_quota_pct: 0, threep_quota_pct: 50.0 }}, 100),
      seg3p: api.formatSegmentQuotaPctLabel({{ gemini_weekly_capacity: 2000, threep_weekly_capacity: 200 }}, 'Claude Opus 5.5', 40, true),
      segGem: api.formatSegmentQuotaPctLabel({{ gemini_weekly_capacity: 2000, threep_weekly_capacity: 200 }}, 'Gemini 4 Neon', 200, true),
    }}));
    """
    proc = subprocess.run([node, "-e", harness], capture_output=True, text=True, check=True)
    out = json.loads(proc.stdout.strip())
    assert out["gemOnly"] == "16.60% of weekly quota"
    assert out["mixed"] == "21.11% Gemini wk · 2.83% 3P wk"
    assert out["only3p"] == "50.00% of 3P weekly quota"
    assert out["seg3p"] == "20.00% 3P wk quota"
    assert out["segGem"] == "10.00% wk quota"


def test_dashboard_read_queries_do_not_block_on_live_quota_sync(tmp_path: Path, monkeypatch):
    """Dashboard read paths must use cached SQLite quota_state without triggering live RPC sync."""
    import sqlite3

    def _boom(*args, **kwargs):
        raise AssertionError("must not sync live quota on read path")

    monkeypatch.setattr(api_routes, "sync_and_get_quota_state", _boom)

    db_file = tmp_path / "cached_reads.db"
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
                    "remaining_fraction": 0.72,
                    "reset_time": "2026-10-21T02:27:22Z",
                    "calibrated_capacity": 800.0,
                    "fetched_at": now_iso,
                },
                {
                    "bucket_id": "gemini-5h",
                    "group_name": "Gemini Models",
                    "window": "5h",
                    "remaining_fraction": 0.88,
                    "reset_time": "2026-10-14T18:00:00Z",
                    "calibrated_capacity": 240.0,
                    "fetched_at": now_iso,
                },
            ],
        )
        conn.execute(
            """
            INSERT INTO conversations (
                id, title, project, model_name, created_at, updated_at,
                total_steps, total_tokens, billed_cost, billed_input_tokens, billed_output_tokens,
                root_id, depth
            ) VALUES (
                'conv-cached-1', 'Cached Read Conv', 'proj-a', 'Gemini 3.8 Flash (High)',
                ?, ?, 1, 1000, 8.0, 800, 200, 'conv-cached-1', 0
            )
            """,
            (now_iso, now_iso),
        )
        conn.execute(
            """
            INSERT INTO steps (
                conversation_id, step_index, phase, category, activity,
                tool_or_source, model_name, est_tokens, detail, created_at,
                billed_cost, billed_input_tokens, billed_output_tokens
            ) VALUES (
                'conv-cached-1', 0, 'coding', 'code', 'edit', 'write_file',
                'Gemini 3.8 Flash (High)', 1000, '', ?, 8.0, 800, 200
            )
            """,
            (now_iso,),
        )
        conn.commit()

        q_data = api_routes.query_quota_data(conn, allow_live_sync=False)
        assert q_data["gemini-weekly"]["calibrated_capacity"] == 800.0
        q_none = api_routes.query_quota_data(None, allow_live_sync=False)
        assert "gemini-weekly" in q_none

        summary = api_routes.query_summary_data(conn)
        assert summary["quota"]["gemini-weekly"]["calibrated_capacity"] == 800.0

        convs = api_routes.query_conversations_list(conn)
        assert len(convs) == 1
        assert convs[0]["weekly_quota_pct"] == 1.0

        details = api_routes.query_session_details(conn, "conv-cached-1")
        assert details is not None
        assert details["weekly_quota_pct"] == 1.0

    # Legacy DB without quota_state table must also succeed cleanly
    legacy_db = tmp_path / "no_quota_table.db"
    init_db(legacy_db)
    conn_legacy = sqlite3.connect(legacy_db)
    conn_legacy.row_factory = sqlite3.Row
    try:
        conn_legacy.execute("DROP TABLE IF EXISTS quota_state")
        conn_legacy.execute(
            """
            INSERT INTO conversations (id, title, project, model_name, created_at, updated_at, total_steps, total_tokens, root_id, depth)
            VALUES ('legacy-conv', 'Legacy', 'proj', 'Gemini 3.8 Flash (High)', ?, ?, 1, 500, 'legacy-conv', 0)
            """,
            (now_iso, now_iso),
        )
        conn_legacy.execute(
            """
            INSERT INTO steps (conversation_id, step_index, phase, category, activity, tool_or_source, model_name, est_tokens, detail, created_at)
            VALUES ('legacy-conv', 0, 'coding', 'code', 'edit', 'write_file', 'Gemini 3.8 Flash (High)', 500, '', ?)
            """,
            (now_iso,),
        )
        conn_legacy.commit()

        assert api_routes._get_cached_quota_state(conn_legacy) == []
        assert "gemini-weekly" in api_routes.query_quota_data(
            conn_legacy, allow_live_sync=False
        )
        assert api_routes.query_summary_data(conn_legacy)["total_convs"] == 1
        assert len(api_routes.query_conversations_list(conn_legacy)) == 1
        assert api_routes.query_session_details(conn_legacy, "legacy-conv") is not None
    finally:
        conn_legacy.close()


def test_trigger_background_quota_refresh_single_flight_and_broadcasts_sse(
    tmp_path: Path, monkeypatch
):
    """Background quota refresh deduplicates concurrent calls, clears cache on change, and pushes SSE."""
    from context_monitor.dashboard import sse_stream
    import context_monitor.quota as quota_mod

    db_file = tmp_path / "bg_quota.db"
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
                    "remaining_fraction": 0.80,
                    "reset_time": "2026-10-21T02:27:22Z",
                    "calibrated_capacity": 700.0,
                    "fetched_at": now_iso,
                }
            ],
        )

    started = threading.Event()
    release = threading.Event()
    done = threading.Event()
    clear_calls: list[int] = []

    def _fake_sync(conn):
        started.set()
        release.wait(timeout=5)
        rows = [
            {
                "bucket_id": "gemini-weekly",
                "group_name": "Gemini Models",
                "window": "weekly",
                "remaining_fraction": 0.65,
                "reset_time": "2026-10-21T02:27:22Z",
                "calibrated_capacity": 750.0,
                "fetched_at": now_iso,
            }
        ]
        upsert_quota_state(conn, rows)
        return rows

    orig_clear = server.clear_api_cache

    def _spy_clear():
        clear_calls.append(1)
        orig_clear()

    client_q = sse_stream.queue.Queue(maxsize=10)
    with sse_stream.SSE_LOCK:
        sse_stream.SSE_CLIENTS.add(client_q)

    monkeypatch.setattr(quota_mod, "sync_and_get_quota_state", _fake_sync)
    monkeypatch.setattr(server, "clear_api_cache", _spy_clear)

    try:
        assert server.trigger_background_quota_refresh(db_file, force=True) is True
        assert started.wait(timeout=2)
        # Concurrent call while in flight must return False
        assert server.trigger_background_quota_refresh(db_file, force=True) is False
        release.set()

        # Wait for SSE push
        msg = client_q.get(timeout=5)
        assert msg["event"] == "quota_update"
        assert "quota" in msg["data"]
        assert msg["data"]["quota"]["gemini-weekly"]["calibrated_capacity"] == 750.0

        # Wait until _BG_QUOTA_INFLIGHT resets
        deadline = threading.Event()
        for _ in range(50):
            with server._BG_QUOTA_LOCK:
                if not server._BG_QUOTA_INFLIGHT:
                    done.set()
                    break
            deadline.wait(0.05)
        assert done.is_set()
        assert len(clear_calls) >= 1

        # Verify exception inside worker is caught and resets _BG_QUOTA_INFLIGHT = False
        err_started = threading.Event()

        def _failing_sync(conn):
            err_started.set()
            raise RuntimeError("boom in background sync")

        monkeypatch.setattr(quota_mod, "sync_and_get_quota_state", _failing_sync)
        assert server.trigger_background_quota_refresh(db_file, force=True) is True
        assert err_started.wait(timeout=2)
        reset_ok = False
        for _ in range(50):
            with server._BG_QUOTA_LOCK:
                if not server._BG_QUOTA_INFLIGHT:
                    reset_ok = True
                    break
            deadline.wait(0.05)
        assert reset_ok is True
    finally:
        release.set()
        with sse_stream.SSE_LOCK:
            sse_stream.SSE_CLIENTS.discard(client_q)


def test_clear_api_cache_invalidates_weekly_cycle_cache(monkeypatch):
    """server.clear_api_cache() must invalidate quota.invalidate_weekly_cycle_cache."""
    import context_monitor.quota as quota_mod

    called = []
    monkeypatch.setattr(
        quota_mod, "invalidate_weekly_cycle_cache", lambda: called.append(True)
    )
    server.clear_api_cache()
    assert len(called) == 1


def test_build_static_bundle_syncs_quota_before_summary(tmp_path: Path, monkeypatch):
    """build_static_bundle must call query_quota_data (live sync) before query_summary_data."""
    db_file = tmp_path / "bundle_order.db"
    init_db(db_file)
    call_order: list[tuple[str, bool | None]] = []

    orig_qqd = api_routes.query_quota_data
    orig_qsd = api_routes.query_summary_data

    def _spy_qqd(conn, model_name=None, billed_cost=0.0, *, allow_live_sync=True):
        call_order.append(("quota", allow_live_sync))
        return orig_qqd(
            conn,
            model_name=model_name,
            billed_cost=billed_cost,
            allow_live_sync=allow_live_sync,
        )

    def _spy_qsd(conn, tz=None, project=None, *, sync_quota=False):
        call_order.append(("summary", sync_quota))
        return orig_qsd(conn, tz=tz, project=project, sync_quota=sync_quota)

    monkeypatch.setattr(api_routes, "query_quota_data", _spy_qqd)
    monkeypatch.setattr(api_routes, "query_summary_data", _spy_qsd)
    monkeypatch.setattr(
        "context_monitor.quota.discover_language_server_credentials",
        lambda *args, **kwargs: (None, None),
    )

    with get_db_connection(db_file) as conn:
        bundle = server.build_static_bundle(conn)

    assert "summary" in bundle
    assert "quota" in bundle
    assert call_order[0] == ("quota", True)
    summary_idx = next(i for i, item in enumerate(call_order) if item[0] == "summary")
    assert summary_idx > 0


def test_http_conversation_subagents_route_and_include_subagents_param(tmp_path: Path):
    """Verifies /api/conversations?include_subagents=0 and /api/conversations/<root_id>/subagents routes."""
    import urllib.error

    db_file = tmp_path / "test_http_lazy_subagents.db"
    init_db(db_file)
    with get_db_connection(db_file) as conn:
        conn.execute(
            """
            INSERT INTO conversations (
                id, title, project, model_name, created_at, updated_at,
                total_steps, total_tokens, billed_cost, billed_input_tokens, billed_output_tokens,
                parent_id, root_id, depth, subagent_role, subagent_type, invoking_step_index,
                active_agent_seconds, active_pairing_seconds
            ) VALUES
            ('http-root-1', 'HTTP Root Session', 'proj-http', 'Gemini 3.8 Flash (High)',
             '2026-10-14T10:00:00Z', '2026-10-14T10:30:00Z',
             5, 10000, 1.50, 8000, 2000,
             NULL, 'http-root-1', 0, NULL, NULL, NULL, 100.0, 50.0),
            ('http-sub-1', 'HTTP Subagent Worker', 'proj-http', 'Gemini 3.8 Flash (High)',
             '2026-10-14T10:05:00Z', '2026-10-14T10:20:00Z',
             3, 5000, 0.75, 4000, 1000,
             'http-root-1', 'http-root-1', 1, 'Worker', 'self', 2, 60.0, 0.0)
            """
        )
        conn.commit()

    with (
        patch(
            "context_monitor.dashboard.server.get_db_connection",
            lambda *args, **kwargs: get_db_connection(db_file),
        ),
        patch(
            "context_monitor.quota.discover_language_server_credentials",
            return_value=(None, None),
        ),
    ):
        httpd = server.DashboardServer(("127.0.0.1", 0), server.DashboardHTTPHandler)
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        base_url = f"http://127.0.0.1:{port}"
        try:
            # 1. Compact root rows when include_subagents=0
            with urllib.request.urlopen(
                f"{base_url}/api/conversations?view=hierarchy&include_subagents=0",
                timeout=5,
            ) as resp:
                assert resp.status == 200
                rows = json.loads(resp.read().decode("utf-8"))
                assert len(rows) == 1
                root = rows[0]
                assert root["id"] == "http-root-1"
                assert root["subagents"] == []
                assert root["subagents_loaded"] is False
                assert root["subagent_count"] == 1

            # 2. Lazy subagents endpoint returns HTTP 200 with descendant list
            with urllib.request.urlopen(
                f"{base_url}/api/conversations/http-root-1/subagents",
                timeout=5,
            ) as resp:
                assert resp.status == 200
                descs = json.loads(resp.read().decode("utf-8"))
                assert isinstance(descs, list)
                assert len(descs) == 1
                assert descs[0]["id"] == "http-sub-1"

            # 3. Nonexistent root_id returns HTTP 404
            with pytest.raises(urllib.error.HTTPError) as exc_info:
                urllib.request.urlopen(
                    f"{base_url}/api/conversations/nonexistent-id/subagents",
                    timeout=5,
                )
            assert exc_info.value.code == 404

            # 4. /api/conversations/<root_id> still routes to query_session_details
            with urllib.request.urlopen(
                f"{base_url}/api/conversations/http-root-1",
                timeout=5,
            ) as resp:
                assert resp.status == 200
                details = json.loads(resp.read().decode("utf-8"))
                assert "steps" in details
                assert details["conversation"]["id"] == "http-root-1"
        finally:
            httpd.shutdown()
            thread.join(timeout=2)


def test_index_html_defers_non_critical_scripts_and_keeps_static_export_valid(
    test_db: Path, tmp_path: Path
):
    """Verifies index.html preconnect hints, deferred scripts, sync Tailwind, and static export parity."""
    index_path = (
        Path(__file__).resolve().parent.parent
        / "src"
        / "context_monitor"
        / "dashboard"
        / "templates"
        / "index.html"
    )
    template_html = index_path.read_text(encoding="utf-8")

    # 1. Non-CORS preconnect hints for all three CDN origins (no crossorigin attribute).
    for origin in (
        "https://cdn.tailwindcss.com",
        "https://cdn.jsdelivr.net",
        "https://unpkg.com",
    ):
        matches = re.findall(
            rf'<link\b[^>]*rel="preconnect"[^>]*href="{re.escape(origin)}"[^>]*>',
            template_html,
        )
        assert matches, f"Missing preconnect link for {origin}"
        assert all("crossorigin" not in tag.lower() for tag in matches), (
            f"Preconnect for {origin} must omit crossorigin to match non-CORS <script> tags: {matches}"
        )

    # 2. Preconnect hints appear before CDN <script> tags.
    tailwind_script_match = re.search(
        r'<script\b[^>]*src="https://cdn\.tailwindcss\.com"[^>]*></script>',
        template_html,
    )
    assert tailwind_script_match is not None
    for origin in (
        "https://cdn.tailwindcss.com",
        "https://cdn.jsdelivr.net",
        "https://unpkg.com",
    ):
        link_pos = template_html.index(f'<link rel="preconnect" href="{origin}">')
        assert link_pos < tailwind_script_match.start()

    # 3. Tailwind Play CDN remains synchronous (no defer/async) to prevent FOUC before tailwind.config.
    tailwind_tag = tailwind_script_match.group(0)
    assert not re.search(r"\b(?:defer|async)\b", tailwind_tag), tailwind_tag

    # 4. Chart.js and Lucide CDN scripts have defer.
    chart_match = re.search(
        r'<script\b[^>]*src="https://cdn\.jsdelivr\.net/npm/chart\.js"[^>]*></script>',
        template_html,
    )
    assert chart_match is not None
    assert re.search(r"\bdefer\b", chart_match.group(0)), chart_match.group(0)

    lucide_match = re.search(
        r'<script\b[^>]*src="https://unpkg\.com/lucide@latest"[^>]*></script>',
        template_html,
    )
    assert lucide_match is not None
    assert re.search(r"\bdefer\b", lucide_match.group(0)), lucide_match.group(0)

    # 5. Live script tag has defer.
    assert '<script src="/static/script.js" defer></script>' in template_html

    # 6. Static export remains valid with IS_STATIC_EXPORT = true, deferred CDNs, and ensureChartInitialized.
    out_file = tmp_path / "out.html"
    with (
        patch(
            "context_monitor.dashboard.server.init_db",
            lambda: init_db(test_db),
        ),
        patch(
            "context_monitor.dashboard.server.get_db_connection",
            lambda *args, **kwargs: get_db_connection(test_db),
        ),
        patch(
            "context_monitor.quota.discover_language_server_credentials",
            return_value=(None, None),
        ),
    ):
        server.export_standalone_html(out_file, include_conversations=True)

    assert out_file.exists()
    exported_html = out_file.read_text(encoding="utf-8")
    assert "IS_STATIC_EXPORT = true" in exported_html
    assert (
        '<script src="https://cdn.jsdelivr.net/npm/chart.js" defer></script>'
        in exported_html
    )
    assert '<script src="https://unpkg.com/lucide@latest" defer></script>' in exported_html
    assert "function ensureChartInitialized" in exported_html


def test_trigger_background_quota_refresh_none_and_per_db_cooldown(
    tmp_path: Path, monkeypatch
):
    """trigger_background_quota_refresh rejects None, scopes cooldown per DB, resets on clear_api_cache, and resets inflight on Thread.start error."""
    import context_monitor.quota as quota_mod

    db_a = tmp_path / "quota_a.db"
    db_b = tmp_path / "quota_b.db"
    init_db(db_a)
    init_db(db_b)

    server.clear_api_cache()
    with server._BG_QUOTA_LOCK:
        server._BG_QUOTA_INFLIGHT = False

    started_dbs: list[str] = []
    done_event = threading.Event()

    def _fake_sync(conn):
        row = conn.execute("PRAGMA database_list;").fetchall()[0]
        started_dbs.append(str(Path(row[2]).resolve()))
        done_event.set()
        return []

    monkeypatch.setattr(quota_mod, "sync_and_get_quota_state", _fake_sync)
    monkeypatch.setattr(
        quota_mod,
        "discover_language_server_credentials",
        lambda *args, **kwargs: (None, None),
    )

    def _wait_idle():
        pause = threading.Event()
        for _ in range(100):
            with server._BG_QUOTA_LOCK:
                if not server._BG_QUOTA_INFLIGHT:
                    return True
            pause.wait(0.02)
        return False

    # 1. db_path=None returns False immediately without recording cooldown or blocking db_a
    before_attempt = dict(server._BG_QUOTA_LAST_ATTEMPT)
    assert server.trigger_background_quota_refresh(None, force=False) is False
    assert server._BG_QUOTA_LAST_ATTEMPT == before_attempt
    assert server.trigger_background_quota_refresh(db_a, force=False) is True
    assert done_event.wait(timeout=2)
    assert _wait_idle()

    # 2. Within 15s cooldown: db_a suppressed, distinct db_b NOT suppressed
    done_event.clear()
    assert server.trigger_background_quota_refresh(db_a, force=False) is False
    assert server.trigger_background_quota_refresh(db_b, force=False) is True
    assert done_event.wait(timeout=2)
    assert _wait_idle()

    # 3. clear_api_cache() resets cooldown so db_a can refresh immediately with force=False
    done_event.clear()
    server.clear_api_cache()
    assert server.trigger_background_quota_refresh(db_a, force=False) is True
    assert done_event.wait(timeout=2)
    assert _wait_idle()

    # 4. If Thread.start raises RuntimeError, _BG_QUOTA_INFLIGHT resets to False
    def _boom_start(self):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(threading.Thread, "start", _boom_start)
    server.clear_api_cache()
    with pytest.raises(RuntimeError, match="can't start new thread"):
        server.trigger_background_quota_refresh(db_a, force=True)
    with server._BG_QUOTA_LOCK:
        assert server._BG_QUOTA_INFLIGHT is False


def test_get_cached_api_response_prevents_stale_writeback_on_concurrent_mutation(
    tmp_path: Path,
):
    """Out-of-band DB writes or clear_api_cache() during compute_fn must prevent stale writeback."""
    db_file = tmp_path / "cache_race.db"
    init_db(db_file)
    with get_db_connection(db_file) as conn:
        conn.execute(
            """
            INSERT INTO conversations (id, title, project, created_at, updated_at)
            VALUES ('race-1', 'Initial Title', 'proj-race', '2026-10-14T10:00:00Z', '2026-10-14T10:00:00Z')
            """
        )
        conn.commit()

    server.clear_api_cache()

    # Case A: out-of-band writer advances PRAGMA data_version while compute_fn is running
    with get_db_connection(db_file) as conn:
        def _compute_stale_with_oob_write():
            with get_db_connection(db_file) as writer:
                writer.execute(
                    "UPDATE conversations SET title = 'Fresh Title' WHERE id = 'race-1'"
                )
                writer.commit()
            return {"value": "stale"}

        first = json.loads(
            server.get_cached_api_response(
                conn, "/api/test-race", _compute_stale_with_oob_write
            ).decode("utf-8")
        )
        assert first == {"value": "stale"}

        second = json.loads(
            server.get_cached_api_response(
                conn, "/api/test-race", lambda: {"value": "fresh"}
            ).decode("utf-8")
        )
        assert second == {"value": "fresh"}

    # Case B: clear_api_cache() runs mid-flight during compute_fn
    server.clear_api_cache()
    with get_db_connection(db_file) as conn:
        def _compute_stale_with_clear():
            server.clear_api_cache()
            return {"value": "stale"}

        first_b = json.loads(
            server.get_cached_api_response(
                conn, "/api/test-race-clear", _compute_stale_with_clear
            ).decode("utf-8")
        )
        assert first_b == {"value": "stale"}

        second_b = json.loads(
            server.get_cached_api_response(
                conn, "/api/test-race-clear", lambda: {"value": "fresh"}
            ).decode("utf-8")
        )
        assert second_b == {"value": "fresh"}


def test_http_conversation_routes_strict_segments_and_unquote(tmp_path: Path):
    """Validates strict path segment counts and URL unquoting on /api/conversations/* routes."""
    import urllib.error

    db_file = tmp_path / "test_http_strict_routes.db"
    init_db(db_file)
    with get_db_connection(db_file) as conn:
        conn.execute(
            """
            INSERT INTO conversations (
                id, title, project, model_name, created_at, updated_at,
                total_steps, total_tokens, billed_cost, billed_input_tokens, billed_output_tokens,
                parent_id, root_id, depth, subagent_role, subagent_type, invoking_step_index,
                active_agent_seconds, active_pairing_seconds
            ) VALUES
            ('bar', 'Bar Root', 'proj-r', 'Gemini 3.8 Flash (High)',
             '2026-10-14T10:00:00Z', '2026-10-14T10:30:00Z',
             5, 10000, 1.50, 8000, 2000,
             NULL, 'bar', 0, NULL, NULL, NULL, 100.0, 50.0),
            ('bar-sub', 'Bar Sub', 'proj-r', 'Gemini 3.8 Flash (High)',
             '2026-10-14T10:05:00Z', '2026-10-14T10:20:00Z',
             3, 5000, 0.75, 4000, 1000,
             'bar', 'bar', 1, 'Worker', 'self', 2, 60.0, 0.0),
            ('conv with space', 'Space Root', 'proj-r', 'Gemini 3.8 Flash (High)',
             '2026-10-14T11:00:00Z', '2026-10-14T11:30:00Z',
             5, 10000, 1.50, 8000, 2000,
             NULL, 'conv with space', 0, NULL, NULL, NULL, 100.0, 50.0),
            ('space-sub', 'Space Sub', 'proj-r', 'Gemini 3.8 Flash (High)',
             '2026-10-14T11:05:00Z', '2026-10-14T11:20:00Z',
             3, 5000, 0.75, 4000, 1000,
             'conv with space', 'conv with space', 1, 'Worker', 'self', 2, 60.0, 0.0)
            """
        )
        conn.commit()

    server.clear_api_cache()
    with (
        patch(
            "context_monitor.dashboard.server.get_db_connection",
            lambda *args, **kwargs: get_db_connection(db_file),
        ),
        patch(
            "context_monitor.quota.discover_language_server_credentials",
            return_value=(None, None),
        ),
    ):
        httpd = server.DashboardServer(("127.0.0.1", 0), server.DashboardHTTPHandler)
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        base_url = f"http://127.0.0.1:{port}"
        try:
            with pytest.raises(urllib.error.HTTPError) as exc_info:
                urllib.request.urlopen(
                    f"{base_url}/api/conversations/foo/bar/subagents", timeout=5
                )
            assert exc_info.value.code == 404

            with pytest.raises(urllib.error.HTTPError) as exc_info:
                urllib.request.urlopen(
                    f"{base_url}/api/conversations/subagents", timeout=5
                )
            assert exc_info.value.code == 400

            with pytest.raises(urllib.error.HTTPError) as exc_info:
                urllib.request.urlopen(
                    f"{base_url}/api/conversations/foo/bar", timeout=5
                )
            assert exc_info.value.code == 404

            with urllib.request.urlopen(
                f"{base_url}/api/conversations/conv%20with%20space", timeout=5
            ) as resp:
                assert resp.status == 200
                details = json.loads(resp.read().decode("utf-8"))
                assert details["conversation"]["id"] == "conv with space"

            with urllib.request.urlopen(
                f"{base_url}/api/conversations/conv%20with%20space/subagents",
                timeout=5,
            ) as resp:
                assert resp.status == 200
                descs = json.loads(resp.read().decode("utf-8"))
                assert len(descs) == 1
                assert descs[0]["id"] == "space-sub"
        finally:
            httpd.shutdown()
            thread.join(timeout=2)


def test_static_export_fetch_shim_fragment_and_ok_flag(tmp_path: Path):
    """Static export window.fetch shim must return ok/status, strip #fragments, and strictly route /api/conversations/*."""
    db_file = tmp_path / "static_shim.db"
    init_db(db_file)
    with get_db_connection(db_file) as conn:
        conn.execute(
            """
            INSERT INTO conversations (
                id, title, project, model_name, created_at, updated_at,
                total_steps, total_tokens, billed_cost, billed_input_tokens, billed_output_tokens,
                parent_id, root_id, depth, subagent_role, subagent_type, invoking_step_index,
                active_agent_seconds, active_pairing_seconds
            ) VALUES
            ('root-1', 'Root 1', 'proj-s', 'Gemini 3.8 Flash (High)',
             '2026-10-14T10:00:00Z', '2026-10-14T10:30:00Z',
             5, 10000, 1.50, 8000, 2000,
             NULL, 'root-1', 0, NULL, NULL, NULL, 100.0, 50.0),
            ('sub-1', 'Sub 1', 'proj-s', 'Gemini 3.8 Flash (High)',
             '2026-10-14T10:05:00Z', '2026-10-14T10:20:00Z',
             3, 5000, 0.75, 4000, 1000,
             'root-1', 'root-1', 1, 'Worker', 'self', 2, 60.0, 0.0)
            """
        )
        conn.commit()

    out_file = tmp_path / "static_shim.html"
    with (
        patch(
            "context_monitor.dashboard.server.init_db",
            lambda: init_db(db_file),
        ),
        patch(
            "context_monitor.dashboard.server.get_db_connection",
            lambda *args, **kwargs: get_db_connection(db_file),
        ),
        patch(
            "context_monitor.quota.discover_language_server_credentials",
            return_value=(None, None),
        ),
    ):
        server.export_standalone_html(out_file, include_conversations=True)

    html = out_file.read_text(encoding="utf-8")
    embedded_match = re.search(
        r"<script>(\s*const IS_STATIC_EXPORT = true;[\s\S]*?)</script>", html
    )
    assert embedded_match is not None
    embedded_js = embedded_match.group(1)
    embedded_js_json = json.dumps(embedded_js)

    node_script = f"""
    const window = {{}};
    const evalEmbedded = new Function('window', {embedded_js_json} + '; return {{ STATIC_DATA, IS_STATIC_EXPORT }};');
    const {{ STATIC_DATA }} = evalEmbedded(window);

    (async () => {{
      const sumRes = await window.fetch('/api/summary');
      if (sumRes.ok !== true || sumRes.status !== 200) {{
        throw new Error('Expected ok:true, status:200 for /api/summary, got ' + JSON.stringify({{ ok: sumRes.ok, status: sumRes.status }}));
      }}

      const subRes = await window.fetch('/api/conversations/root-1/subagents?tz=UTC#section');
      const subData = await subRes.json();
      if (subRes.ok !== true || subRes.status !== 200 || !Array.isArray(subData) || subData.length !== 1 || subData[0].id !== 'sub-1') {{
        throw new Error('Unexpected subagents response: ' + JSON.stringify({{ ok: subRes.ok, status: subRes.status, subData }}));
      }}

      const missingIdRes = await window.fetch('/api/conversations/subagents');
      if (missingIdRes.ok !== false || missingIdRes.status !== 400) {{
        throw new Error('Expected ok:false, status:400 for /api/conversations/subagents, got ' + JSON.stringify({{ ok: missingIdRes.ok, status: missingIdRes.status }}));
      }}

      const extraSegRes = await window.fetch('/api/conversations/foo/bar/subagents');
      if (extraSegRes.ok !== false || extraSegRes.status !== 404) {{
        throw new Error('Expected ok:false, status:404 for /api/conversations/foo/bar/subagents, got ' + JSON.stringify({{ ok: extraSegRes.ok, status: extraSegRes.status }}));
      }}

      const convRes = await window.fetch('/api/conversations');
      const convData = await convRes.json();
      if (convRes.ok !== true || convRes.status !== 200 || convData.length !== STATIC_DATA.conversations.length) {{
        throw new Error('Expected ok:true, status:200 with full list for /api/conversations');
      }}

      const qRes = await window.fetch('/api/quota-resets?scope=weekly#frag');
      if (qRes.ok !== true || qRes.status !== 200) {{
        throw new Error('Expected ok:true, status:200 for /api/quota-resets?scope=weekly#frag');
      }}

      console.log('OK');
    }})().catch(err => {{
      console.error(err);
      process.exit(1);
    }});
    """

    proc = subprocess.run(
        ["node", "-e", node_script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"node failed:\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}"


def test_broadcast_sse_fallback_invalidates_weekly_cycle_cache(monkeypatch):
    """If server.clear_api_cache raises in broadcast_sse, weekly cycle cache must still be invalidated."""
    import context_monitor.quota as quota_mod
    from context_monitor.dashboard import sse_stream

    called = []
    monkeypatch.setattr(sse_stream, "_CHANGE_CALLBACKS", [])
    monkeypatch.setattr(
        server,
        "clear_api_cache",
        lambda: (_ for _ in ()).throw(RuntimeError("clear failed")),
    )
    monkeypatch.setattr(
        quota_mod, "invalidate_weekly_cycle_cache", lambda: called.append(True)
    )
    sse_stream.broadcast_sse("db_update", {})
    assert len(called) == 1


def test_standalone_library_entrypoints_sync_quota(tmp_path, monkeypatch):
    """Standalone library helpers sync quota live; HTTP-facing query helpers default to cached reads."""
    from context_monitor.dashboard import api_routes
    from context_monitor.db import get_db_connection, init_db

    db_file = tmp_path / "test_standalone_quota.db"
    init_db(db_file)
    conn = get_db_connection(db_file)
    try:
        conn.execute(
            """
            INSERT INTO conversations (
                id, title, project, model_name, created_at, updated_at,
                total_steps, total_tokens, billed_cost, billed_input_tokens, billed_output_tokens
            ) VALUES (
                'conv-q1', 'Quota Test', 'proj-q', 'Gemini 3.8 Pro',
                '2026-12-10T10:00:00Z', '2026-12-10T10:05:00Z',
                1, 100, 0.01, 50, 50
            )
            """
        )
        conn.commit()

        sync_calls = []

        def fake_sync(c):
            sync_calls.append(c)
            return []

        monkeypatch.setattr(api_routes, "sync_and_get_quota_state", fake_sync)

        # HTTP-facing query helpers default to cached reads
        api_routes.query_summary_data(conn)
        assert len(sync_calls) == 0
        api_routes.query_session_details(conn, "conv-q1")
        assert len(sync_calls) == 0

        # Standalone library entrypoints invoke live quota sync
        api_routes.get_analytics_data(conn)
        assert len(sync_calls) == 1
        api_routes.get_conversation_details(conn, "conv-q1")
        assert len(sync_calls) == 2
    finally:
        conn.close()


def test_frontend_tier2_trailing_cooldown_stale_retry_and_tz_guard():
    """Verifies Tier 2 trailing cooldown flush, deferred stale clear on failure, non-SSE gen guard, multi-anchor observer, and #tzLabel SSE guard."""
    import subprocess

    node_script = r"""
    const assert = require('assert');
    const fs = require('fs');
    const code = fs.readFileSync('src/context_monitor/dashboard/static/script.js', 'utf8');

    // Zero polling invariant: substring setInterval must never appear anywhere (even in comments)
    assert.ok(!code.includes('setInterval'), 'script.js must never contain substring setInterval');

    function createMockElement(id = '') {
      let _html = '';
      const classes = new Set();
      const attrs = {};
      const el = {
        id,
        textContent: '',
        value: '',
        title: '',
        style: {},
        className: '',
        options: [],
        children: [],
        appendChild(child) { this.children.push(child); },
        querySelector: () => null,
        querySelectorAll: () => [],
        getContext: () => ({}),
        closest: (sel) => sel === '.card' ? el._card || el : null,
        setAttribute(k, v) { attrs[k] = String(v); },
        getAttribute(k) { return attrs[k]; },
        addEventListener: () => {},
        removeEventListener: () => {},
        get innerHTML() { return _html; },
        set innerHTML(val) {
          _html = val;
          if (val === '') this.children = [];
        },
        classList: {
          add(...c) { c.forEach(x => classes.add(x)); },
          remove(...c) { c.forEach(x => classes.delete(x)); },
          contains(c) { return classes.has(c); }
        }
      };
      return el;
    }

    const cardProjectCost = createMockElement('card-project-cost');
    const cardTopCost = createMockElement('card-top-cost');
    const cardHotFiles = createMockElement('card-hot-files');
    const cardTools = createMockElement('card-tools');
    const cardMcpServer = createMockElement('card-mcp-server');
    const cardMcpTools = createMockElement('card-mcp-tools');
    const cardHeatmap = createMockElement('card-heatmap');

    const mockElements = {
      tzLabel: createMockElement('tzLabel'),
      syncText: createMockElement('syncText'),
      liveSyncBadge: createMockElement('liveSyncBadge'),
      projectCostChart: createMockElement('projectCostChart'),
      topCostDriversBody: createMockElement('topCostDriversBody'),
      hotFilesTableBody: createMockElement('hotFilesTableBody'),
      toolsChart: createMockElement('toolsChart'),
      mcpServerChart: createMockElement('mcpServerChart'),
      mcpToolsTableBody: createMockElement('mcpToolsTableBody'),
      heatmapOpsCount: createMockElement('heatmapOpsCount'),
      convSearch: createMockElement('convSearch'),
      convModelFilter: createMockElement('convModelFilter'),
      convFilterCount: createMockElement('convFilterCount'),
      convTableBody: createMockElement('convTableBody'),
      projectFilter: createMockElement('projectFilter'),
    };
    mockElements.projectCostChart._card = cardProjectCost;
    mockElements.topCostDriversBody._card = cardTopCost;
    mockElements.hotFilesTableBody._card = cardHotFiles;
    mockElements.toolsChart._card = cardTools;
    mockElements.mcpServerChart._card = cardMcpServer;
    mockElements.mcpToolsTableBody._card = cardMcpTools;
    mockElements.heatmapOpsCount._card = cardHeatmap;

    const mockDocument = {
      getElementById: (id) => mockElements[id] || createMockElement(id),
      createElement: () => createMockElement(),
      querySelectorAll: () => [],
      addEventListener: () => {}
    };
    const mockWindow = {
      location: { search: '', href: 'http://localhost:8765/', pathname: '/', hash: '' },
      addEventListener: () => {},
      history: { pushState: () => {} }
    };

    let ioCallback = null;
    const ioObserved = [];
    class MockIntersectionObserver {
      constructor(cb) { ioCallback = cb; }
      observe(el) { ioObserved.push(el); }
      disconnect() {}
    }

    let fakeNow = 1000000;
    const origDateNow = Date.now;
    Date.now = () => fakeNow;

    let timerIdSeq = 1;
    const timers = new Map();
    const fakeSetTimeout = (fn, delay) => {
      const id = timerIdSeq++;
      timers.set(id, { fn, delay, cancelled: false });
      return id;
    };
    const fakeClearTimeout = (id) => {
      const t = timers.get(id);
      if (t) {
        t.cancelled = true;
        timers.delete(id);
      }
    };

    const fetchCalls = [];
    let fetchImpl = async (url) => ({ ok: true, status: 200, json: async () => [] });
    const mockFetch = (url, opts) => {
      fetchCalls.push({ url, opts });
      return fetchImpl(url, opts);
    };

    const vm = require('vm');
    const context = {
      console,
      URLSearchParams,
      Intl,
      Date,
      Math,
      JSON,
      Map,
      Set,
      Array,
      Object,
      Promise,
      AbortController,
      document: mockDocument,
      window: mockWindow,
      fetch: mockFetch,
      IntersectionObserver: MockIntersectionObserver,
      setTimeout: fakeSetTimeout,
      clearTimeout: fakeClearTimeout,
      EventSource: function() { this.addEventListener = () => {}; this.close = () => {}; },
    };
    vm.createContext(context);
    const exportSnippet = `
      ;globalThis.__test = {
        fetchDashboardData,
        refreshTier2Endpoint,
        initTier2VisibilityObserver,
        handleProjectChange: window.handleProjectChange,
        visibleTier2Keys,
        staleTier2Keys,
        lastTier2FetchAt,
        getLastSummaryHasTz: () => lastSummaryHasTz,
      };
    `;
    vm.runInContext(code + exportSnippet, context);
    const api = context.__test;

    (async () => {
      api.initTier2VisibilityObserver();
      assert.ok(ioObserved.includes(cardTopCost), 'observer must observe #topCostDriversBody card');
      assert.ok(ioObserved.includes(cardMcpTools), 'observer must observe #mcpToolsTableBody card');

      // 1. Multi-anchor observer: #topCostDriversBody alone marks costByProject visible;
      //    #projectCostChart leaving does not evict costByProject while #topCostDriversBody stays intersecting.
      ioCallback([{ target: cardTopCost, isIntersecting: true }]);
      assert.ok(api.visibleTier2Keys.has('costByProject'), 'costByProject visible when topCostDriversBody intersects');
      ioCallback([{ target: cardProjectCost, isIntersecting: true }]);
      ioCallback([{ target: cardProjectCost, isIntersecting: false }]);
      assert.ok(api.visibleTier2Keys.has('costByProject'), 'costByProject stays visible while topCostDriversBody intersects');
      ioCallback([{ target: cardTopCost, isIntersecting: false }]);
      assert.ok(!api.visibleTier2Keys.has('costByProject'), 'costByProject evicted when all anchors leave');

      // 2. Trailing cooldown flush for visible hotFiles skipped during 15s SSE cooldown
      ioCallback([{ target: cardHotFiles, isIntersecting: true }]);
      api.lastTier2FetchAt.hotFiles = fakeNow; // just fetched
      fetchCalls.length = 0;
      fetchImpl = async (url) => {
        if (url.includes('/api/summary')) return { ok: true, status: 200, json: async () => ({ timezone_label: 'America/New_York (EST)' }) };
        if (url.includes('/api/activity-matrix')) return { ok: true, status: 200, json: async () => ({ timezone_abbr: 'UTC', grid: [] }) };
        return { ok: true, status: 200, json: async () => [] };
      };
      fakeNow += 2000; // within 15s cooldown
      await api.fetchDashboardData({ source: 'sse' });
      assert.ok(!fetchCalls.some(c => c.url.startsWith('/api/hot-files')), 'hotFiles should be skipped during cooldown');
      assert.ok(api.staleTier2Keys.has('hotFiles'), 'hotFiles must be marked stale');
      const hotTimers = Array.from(timers.values()).filter(t => !t.cancelled);
      assert.ok(hotTimers.length >= 1, 'trailing setTimeout must be scheduled for skipped visible Tier 2 card');

      // Trigger trailing timer -> flushes /api/hot-files
      fetchCalls.length = 0;
      const [firedId, firedTimer] = Array.from(timers.entries()).find(([, t]) => !t.cancelled);
      timers.delete(firedId);
      firedTimer.fn();
      await new Promise(r => setImmediate(r));
      assert.ok(fetchCalls.some(c => c.url.startsWith('/api/hot-files')), 'trailing cooldown timer must flush /api/hot-files');

      // Cancel trailing timer when non-SSE load fires first
      api.lastTier2FetchAt.hotFiles = fakeNow;
      fakeNow += 1000;
      await api.fetchDashboardData({ source: 'sse' });
      assert.ok(Array.from(timers.values()).some(t => !t.cancelled), 'trailing timer scheduled again');
      await api.fetchDashboardData({ source: 'user' });
      assert.strictEqual(Array.from(timers.values()).filter(t => !t.cancelled).length, 0, 'non-SSE load must cancel trailing cooldown timers');

      // 3. Deferred stale clear: failed refreshTier2Endpoint('hotFiles') leaves key in staleTier2Keys
      api.staleTier2Keys.add('hotFiles');
      fetchImpl = async (url) => {
        if (url.startsWith('/api/hot-files')) throw new Error('network boom');
        return { ok: true, status: 200, json: async () => [] };
      };
      await api.refreshTier2Endpoint('hotFiles');
      assert.ok(api.staleTier2Keys.has('hotFiles'), 'failed refreshTier2Endpoint must keep hotFiles in staleTier2Keys');

      // 4. Concurrent SSE fetchDashboardData does NOT discard in-flight refreshTier2Endpoint for same project,
      //    while handleProjectChange() DOES discard it.
      let resolveHot = null;
      let hotFilesRendered = null;
      fetchImpl = (url) => {
        if (url.startsWith('/api/hot-files')) {
          return new Promise(res => { resolveHot = res; });
        }
        return Promise.resolve({ ok: true, status: 200, json: async () => ({}) });
      };
      api.lastTier2FetchAt.hotFiles = fakeNow;
      const pRefresh = api.refreshTier2Endpoint('hotFiles');
      await api.fetchDashboardData({ source: 'sse' });
      const origHotNow = fakeNow;
      fakeNow += 50;
      resolveHot({ ok: true, status: 200, json: async () => [{ file_path: 'kept.py', total_ops: 5 }] });
      await pRefresh;
      assert.strictEqual(api.lastTier2FetchAt.hotFiles, fakeNow, 'concurrent SSE must NOT discard refreshTier2Endpoint');

      // Now test handleProjectChange() discarding stale refreshTier2Endpoint
      let resolveHotOld = null;
      fetchImpl = (url) => {
        if (url.startsWith('/api/hot-files')) {
          return new Promise(res => { resolveHotOld = res; });
        }
        return Promise.resolve({ ok: true, status: 200, json: async () => ({}) });
      };
      const prevHotFetchAt = api.lastTier2FetchAt.hotFiles;
      const pOldProj = api.refreshTier2Endpoint('hotFiles');
      api.handleProjectChange('proj-b', false);
      fakeNow += 50;
      resolveHotOld({ ok: true, status: 200, json: async () => [{ file_path: 'stale.py', total_ops: 1 }] });
      await pOldProj;
      assert.strictEqual(api.lastTier2FetchAt.hotFiles, prevHotFetchAt, 'handleProjectChange must discard stale refreshTier2Endpoint');

      // 5. #tzLabel guard: activity-matrix resolving before /api/summary on SSE must NOT downgrade tzLabel
      api.handleProjectChange('all', false);
      mockElements.tzLabel.textContent = '';
      let resolveSummary = null;
      fetchImpl = (url) => {
        if (url.includes('/api/summary')) {
          return new Promise(res => { resolveSummary = res; });
        }
        if (url.includes('/api/activity-matrix')) {
          return Promise.resolve({ ok: true, status: 200, json: async () => ({ timezone_abbr: 'UTC', grid: [] }) });
        }
        return Promise.resolve({ ok: true, status: 200, json: async () => [] });
      };
      const pInit = api.fetchDashboardData({ source: 'user' });
      resolveSummary({ ok: true, status: 200, json: async () => ({ timezone_label: 'America/New_York (EST)' }) });
      await pInit;
      assert.strictEqual(mockElements.tzLabel.textContent, 'America/New_York (EST)');
      assert.strictEqual(api.getLastSummaryHasTz(), true);

      // SSE where activity-matrix resolves BEFORE summary
      ioCallback([{ target: cardHeatmap, isIntersecting: true }]);
      api.lastTier2FetchAt.activityMatrix = 0;
      let resolveSummary2 = null;
      fetchImpl = (url) => {
        if (url.includes('/api/summary')) {
          return new Promise(res => { resolveSummary2 = res; });
        }
        if (url.includes('/api/activity-matrix')) {
          return Promise.resolve({ ok: true, status: 200, json: async () => ({ timezone_abbr: 'FALLBACK_TZ', grid: [] }) });
        }
        return Promise.resolve({ ok: true, status: 200, json: async () => [] });
      };
      const pSse = api.fetchDashboardData({ source: 'sse' });
      await new Promise(r => setImmediate(r));
      assert.strictEqual(mockElements.tzLabel.textContent, 'America/New_York (EST)', 'activity-matrix must NOT downgrade #tzLabel while lastSummaryHasTz is true');
      resolveSummary2({ ok: true, status: 200, json: async () => ({ timezone_label: 'America/New_York (EST)' }) });
      await pSse;

      Date.now = origDateNow;
      console.log('OK');
    })().catch((err) => {
      Date.now = origDateNow;
      console.error(err);
      process.exit(1);
    });
    """

    proc = subprocess.run(
        ["node", "-e", node_script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"node failed:\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}"


def test_frontend_lazy_subagent_race_storm_cap_xss_and_view_mode_guard():
    """Verifies lazy subagent sig/mode race guards, auto-expand storm cap, retry XSS fix, setConvViewMode race guard, debounce wiring, and isStaticExportMode cleanup."""
    import re
    import subprocess

    dashboard_dir = (
        Path(__file__).resolve().parent.parent / "src" / "context_monitor" / "dashboard"
    )
    js_content = (dashboard_dir / "static" / "script.js").read_text(encoding="utf-8")
    html_content = (dashboard_dir / "templates" / "index.html").read_text(encoding="utf-8")

    # 1. index.html wires #convSearch to onConvSearchInput()
    assert 'id="convSearch" oninput="onConvSearchInput()"' in html_content, (
        "index.html must wire #convSearch to oninput=\"onConvSearchInput()\""
    )

    # 2. Zero raw IS_STATIC_EXPORT references outside isStaticExportMode()
    raw_refs = re.findall(r"\bIS_STATIC_EXPORT\b", js_content)
    helper_body = js_content.split("function isStaticExportMode()")[1].split("}")[0]
    helper_refs = re.findall(r"\bIS_STATIC_EXPORT\b", helper_body)
    assert len(raw_refs) == len(helper_refs), (
        f"Found raw IS_STATIC_EXPORT references outside isStaticExportMode(): total={len(raw_refs)}, helper={len(helper_refs)}"
    )

    node_script = r"""
    const assert = require('assert');
    const fs = require('fs');
    const code = fs.readFileSync('src/context_monitor/dashboard/static/script.js', 'utf8');

    function createMockElement(id = '') {
      let _html = '';
      const classes = new Set();
      const el = {
        id,
        textContent: '',
        value: '',
        title: '',
        style: {},
        className: '',
        options: [],
        children: [],
        appendChild(child) { this.children.push(child); },
        querySelector: () => null,
        querySelectorAll: () => [],
        getContext: () => ({}),
        setAttribute: () => {},
        getAttribute: () => null,
        addEventListener: () => {},
        removeEventListener: () => {},
        get innerHTML() { return _html; },
        set innerHTML(val) {
          _html = val;
          if (val === '') this.children = [];
        },
        classList: {
          add(...c) { c.forEach(x => classes.add(x)); },
          remove(...c) { c.forEach(x => classes.delete(x)); },
          contains(c) { return classes.has(c); }
        }
      };
      return el;
    }

    const mockElements = {
      convSearch: createMockElement('convSearch'),
      convModelFilter: createMockElement('convModelFilter'),
      convFilterCount: createMockElement('convFilterCount'),
      convTableBody: createMockElement('convTableBody'),
      btnConvHierarchy: createMockElement('btnConvHierarchy'),
      btnConvFlat: createMockElement('btnConvFlat'),
    };

    const mockDocument = {
      getElementById: (id) => mockElements[id] || createMockElement(id),
      createElement: () => createMockElement(),
      querySelectorAll: () => [],
      addEventListener: () => {}
    };
    const mockWindow = {
      location: { search: '', href: 'http://localhost:8765/', pathname: '/', hash: '' },
      addEventListener: () => {},
      history: { pushState: () => {} }
    };

    const fetchCalls = [];
    let fetchImpl = async () => ({ ok: true, status: 200, json: async () => [] });
    const vm = require('vm');
    const context = {
      console,
      URLSearchParams,
      Intl,
      Date,
      Math,
      JSON,
      Map,
      Set,
      Array,
      Object,
      Promise,
      AbortController,
      setTimeout,
      clearTimeout,
      document: mockDocument,
      window: mockWindow,
      fetch: (url, opts) => { fetchCalls.push({ url, opts }); return fetchImpl(url, opts); },
      EventSource: function() { this.addEventListener = () => {}; this.close = () => {}; },
    };
    vm.createContext(context);
    const exportSnippet = `
      ;globalThis.__test = {
        renderConversations,
        filterConversations,
        loadConversationSubagents,
        retryConversationSubagents: window.retryConversationSubagents,
        setConvViewMode: window.setConvViewMode,
        onConvSearchInput: window.onConvSearchInput,
        getAllConversations: () => allConversations,
        getLoadedSubagentsCache: () => loadedSubagentsCache,
        getCurrentConvViewMode: () => currentConvViewMode,
      };
    `;
    vm.runInContext(code + exportSnippet, context);
    const api = context.__test;

    (async () => {
      // 1. Mid-flight SSE updating sig does NOT poison loadedSubagentsCache under newer sig and refetches
      let firstResolve = null;
      let subFetchCount = 0;
      fetchImpl = (url) => {
        if (url.includes('/api/conversations/root-race/subagents')) {
          subFetchCount++;
          if (subFetchCount === 1) {
            return new Promise(res => { firstResolve = res; });
          }
          return Promise.resolve({ ok: true, status: 200, json: async () => [{ id: 'sub-fresh', title: 'Fresh' }] });
        }
        return Promise.resolve({ ok: true, status: 200, json: async () => [] });
      };

      const oldRoot = {
        id: 'root-race', title: 'Race', subagent_count: 1, fleet_steps: 10,
        fleet_cost: 1.0, fleet_tokens: 100, fleet_agent_seconds: 5, fleet_compaction_count: 0,
        subagents_loaded: false, subagents: []
      };
      api.renderConversations([oldRoot]);
      const p1 = api.loadConversationSubagents('root-race');

      // Mid-flight SSE updates only fleet_tokens (must invalidate sig!)
      const newRoot = {
        id: 'root-race', title: 'Race', subagent_count: 1, fleet_steps: 10,
        fleet_cost: 1.0, fleet_tokens: 250, fleet_agent_seconds: 5, fleet_compaction_count: 0,
        subagents_loaded: false, subagents: []
      };
      api.renderConversations([newRoot]);
      firstResolve({ ok: true, status: 200, json: async () => [{ id: 'sub-stale', title: 'Stale' }] });
      await p1;
      await new Promise(r => setImmediate(r));
      assert.strictEqual(subFetchCount, 2, 'sig change mid-flight must trigger clean refetch');
      const cached = api.getLoadedSubagentsCache().get('root-race');
      assert.ok(cached && cached.subagents[0].id === 'sub-fresh', 'cache must hold fresh subagents, not stale');

      // 2. Switching hierarchy -> flat mid-flight must NOT mutate flat row
      let flatResolve = null;
      fetchImpl = (url) => {
        if (url.includes('/api/conversations/root-mode/subagents')) {
          return new Promise(res => { flatResolve = res; });
        }
        if (url.includes('view=flat')) {
          return Promise.resolve({
            ok: true, status: 200,
            json: async () => [{ id: 'root-mode', title: 'ModeFlat', subagent_count: 1, subagents_loaded: false, subagents: [] }]
          });
        }
        return Promise.resolve({ ok: true, status: 200, json: async () => [] });
      };
      api.renderConversations([{
        id: 'root-mode', title: 'ModeHier', subagent_count: 1, fleet_steps: 2, fleet_cost: 0.1,
        fleet_tokens: 10, fleet_agent_seconds: 1, fleet_compaction_count: 0, subagents_loaded: false, subagents: []
      }]);
      const pMode = api.loadConversationSubagents('root-mode');
      await api.setConvViewMode('flat');
      flatResolve({ ok: true, status: 200, json: async () => [{ id: 'sub-wrong-mode', title: 'Wrong' }] });
      await pMode;
      assert.strictEqual(api.getAllConversations()[0].subagents_loaded, false, 'stale hierarchy subagent fetch must not mutate flat row');

      // 3. setConvViewMode race guard: slow flat then fast hierarchy ignores stale flat response
      let resolveSlowFlat = null;
      fetchImpl = (url) => {
        if (url.includes('view=flat')) {
          return new Promise(res => { resolveSlowFlat = res; });
        }
        if (url.includes('view=hierarchy')) {
          return Promise.resolve({ ok: true, status: 200, json: async () => [{ id: 'hier-win', title: 'HierWin' }] });
        }
        return Promise.resolve({ ok: true, status: 200, json: async () => [] });
      };
      const pSlowFlat = api.setConvViewMode('flat');
      const pFastHier = api.setConvViewMode('hierarchy');
      await pFastHier;
      resolveSlowFlat({ ok: true, status: 200, json: async () => [{ id: 'flat-lose', title: 'FlatLose' }] });
      await pSlowFlat;
      assert.strictEqual(api.getAllConversations()[0].id, 'hier-win', 'stale flat view response must be ignored');

      // 4. Storm cap: searching 8 unloaded matching campaigns caps auto-expand fetches at 4
      fetchCalls.length = 0;
      fetchImpl = () => new Promise(() => {}); // keep in-flight
      const eightConvs = Array.from({ length: 8 }, (_, i) => ({
        id: `storm-${i}`, title: `Campaign ${i}`, subagent_count: 2,
        subagents_loaded: false, subagents: [], subagent_search_index: 'needle-token'
      }));
      api.renderConversations(eightConvs);
      mockElements.convSearch.value = 'needle-token';
      api.filterConversations();
      const subagentCalls = fetchCalls.filter(c => c.url.includes('/subagents'));
      assert.strictEqual(subagentCalls.length, 4, `expected storm cap of 4 auto-expand fetches, got ${subagentCalls.length}`);
      const allHtml = mockElements.convTableBody.children.map(tr => tr.innerHTML).join('\n');
      assert.ok(allHtml.includes('Load 2 sub-agents'), 'overflow rows must render clickable Load N sub-agents button');

      // 5. XSS fix: retry button with id="bad'id" uses data-conv-id and escapes quotes
      api.renderConversations([{
        id: "bad'id", title: 'BadId', subagent_count: 1,
        subagents_loaded: false, subagents_load_error: true, subagents: [],
        subagent_search_index: 'badneedle'
      }]);
      mockElements.convSearch.value = 'badneedle';
      api.filterConversations();
      const xssHtml = mockElements.convTableBody.children.map(tr => tr.innerHTML).join('\n');
      assert.ok(xssHtml.includes('data-conv-id="bad&#39;id"'), 'retry button must escape id in data-conv-id');
      assert.ok(xssHtml.includes('onclick="retryConversationSubagents(this.dataset.convId)"'), 'retry button must pass this.dataset.convId');
      assert.ok(!xssHtml.includes("retryConversationSubagents('bad'id')"), 'must never interpolate raw conv id inside inline JS quotes');

      // 6. onConvSearchInput exists as a function
      assert.strictEqual(typeof api.onConvSearchInput, 'function', 'window.onConvSearchInput must be defined');

      console.log('OK');
    })().catch((err) => {
      console.error(err);
      process.exit(1);
    });
    """

    proc = subprocess.run(
        ["node", "-e", node_script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"node failed:\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}"


def test_query_summary_re_read_rate_clamped(tmp_path: Path):
    """Verifies query_summary_data clamps re_read_rate to [0.0, 100.0] even when re-reads exceed views."""
    db_file = tmp_path / "test_re_read_clamp.db"
    init_db(db_file)
    with get_db_connection(db_file) as conn:
        conn.execute(
            "INSERT INTO conversations (id, title, project, total_steps, total_tokens, redundant_file_reads) "
            "VALUES ('c1', 'HighReRead', 'proj-one-view', 2, 1000, 10)"
        )
        conn.execute(
            "INSERT INTO tool_executions (conversation_id, step_index, tool_name, target_path) "
            "VALUES ('c1', 1, 'read_file', '/repo/a.py')"
        )
        conn.execute(
            "INSERT INTO conversations (id, title, project, total_steps, total_tokens, redundant_file_reads) "
            "VALUES ('c2', 'ZeroViews', 'proj-zero-views', 1, 500, 5)"
        )
        conn.commit()

        summary_one = api_routes.query_summary_data(conn, project="proj-one-view")
        assert summary_one["re_read_rate"] == 100.0

        summary_zero = api_routes.query_summary_data(conn, project="proj-zero-views")
        assert summary_zero["re_read_rate"] == 100.0


def test_query_hot_files_dir_classification_and_listings(tmp_path: Path):
    """Verifies query_hot_files_data classifies dirs vs files accurately and separates searches from listings."""
    db_file = tmp_path / "test_hot_files_dir_class.db"
    init_db(db_file)
    with get_db_connection(db_file) as conn:
        conn.execute(
            "INSERT INTO conversations (id, title, project, total_steps, total_tokens) "
            "VALUES ('c1', 'DirTest', 'proj-dir', 6, 1000)"
        )
        conn.executemany(
            "INSERT INTO tool_executions (conversation_id, step_index, tool_name, target_path) VALUES (?, ?, ?, ?)",
            [
                ("c1", 1, "grep_search", "/repo/only_searched.py"),
                ("c1", 2, "mcp:sourcebot:read_file", "/repo/Makefile"),
                ("c1", 3, "grep_search", "/repo/src"),
                ("c1", 4, "list_dir", "/repo/src"),
                ("c1", 5, "list_dir", "/repo/src"),
                ("c1", 6, "list_dir", "/repo/.github"),
            ],
        )
        conn.commit()

        hot = api_routes.query_hot_files_data(conn, project="proj-dir")
        by_path = {h["path"]: h for h in hot}

        searched_py = by_path["/repo/only_searched.py"]
        assert searched_py["is_dir"] is False
        assert searched_py["type"] == ".py"
        assert searched_py["searches"] == 1
        assert searched_py["listings"] == 0

        makefile = by_path["/repo/Makefile"]
        assert makefile["is_dir"] is False
        assert makefile["type"] == "file"
        assert makefile["searches"] == 0
        assert makefile["listings"] == 0

        src_dir = by_path["/repo/src"]
        assert src_dir["is_dir"] is True
        assert src_dir["type"] == "dir"
        assert src_dir["searches"] == 1
        assert src_dir["listings"] == 2

        github_dir = by_path["/repo/.github"]
        assert github_dir["is_dir"] is True
        assert github_dir["type"] == "dir"
        assert github_dir["listings"] == 1


def test_hot_files_frontend_escaping_and_listings():
    """Verifies Hot Files rendering escapes HTML/quotes via escapeModelText and displays listings on dirs tab."""
    node_script = r"""
    const assert = require('assert');
    const fs = require('fs');
    const vm = require('vm');
    const code = fs.readFileSync('src/context_monitor/dashboard/static/script.js', 'utf8');

    function createMockElement(value = '') {
      let _html = '';
      return {
        value,
        className: '',
        textContent: '',
        title: '',
        style: {},
        children: [],
        appendChild(child) { this.children.push(child); },
        get innerHTML() { return _html; },
        set innerHTML(val) {
          _html = val;
          if (val === '') this.children = [];
        },
        classList: { add() {}, remove() {} }
      };
    }

    const mockElements = {
      hfBtnFiles: createMockElement(),
      hfBtnDirs: createMockElement(),
      hfBtnAll: createMockElement(),
      hfColViews: createMockElement(),
      hfColEdits: createMockElement(),
      hotFilesSearch: createMockElement(''),
      hotFilesTableBody: createMockElement(),
    };

    const escapeMatch = code.match(/function escapeModelText\([\s\S]*?\n    \}/);
    const renderMatch = code.match(/function renderHotFiles\([\s\S]*?\n    \}/);
    const setFilterMatch = code.match(/function setHotFilesTypeFilter\([\s\S]*?\n    \}/);
    const filterMatch = code.match(/function filterHotFiles\([\s\S]*?\n    \}/);
    assert.ok(escapeMatch && renderMatch && setFilterMatch && filterMatch, 'expected hot files functions in script.js');

    const ctx = {
      allHotFiles: [],
      currentHotFilesFilter: 'all',
      document: {
        getElementById(id) { return mockElements[id] || createMockElement(); },
        createElement() { return createMockElement(); },
      },
      lucide: undefined,
    };
    vm.runInNewContext(
      `${escapeMatch[0]}\n${renderMatch[0]}\n${setFilterMatch[0]}\n${filterMatch[0]}`,
      ctx
    );

    const xssPayload = 'a"b<img src=x onerror=alert(1)>';
    const items = [
      {
        name: xssPayload,
        path: `/repo/${xssPayload}`,
        is_dir: false,
        type: '"><img src=x>',
        touches: 2,
        views: 1,
        edits: 1,
        searches: 0,
        listings: 0,
        sessions: 1,
      },
      {
        name: 'src',
        path: '/repo/src',
        is_dir: true,
        type: 'dir',
        touches: 5,
        views: 0,
        edits: 0,
        searches: 2,
        listings: 3,
        sessions: 1,
      },
    ];

    ctx.renderHotFiles(items);
    ctx.setHotFilesTypeFilter('all');
    const allRows = mockElements.hotFilesTableBody.children;
    assert.strictEqual(allRows.length, 2);
    const xssHtml = allRows[0].innerHTML;
    assert.ok(!xssHtml.includes('<img'), `raw <img leaked into innerHTML: ${xssHtml}`);
    assert.ok(xssHtml.includes('&lt;img src=x onerror=alert(1)&gt;'), 'filename/path must escape HTML');
    assert.ok(xssHtml.includes('&quot;'), 'quotes must be escaped');
    assert.ok(xssHtml.includes('&quot;&gt;&lt;img src=x&gt;'), 'type badge must escape HTML');

    const allDirCells = allRows[1].innerHTML.match(/<td[\s\S]*?<\/td>/g);
    assert.ok(allDirCells && allDirCells.length === 6, 'expected 6 td cells for dir row');
    assert.ok(allDirCells[4].includes('>-<'), `all tab must render '-' for dir col 5, got: ${allDirCells[4]}`);

    ctx.setHotFilesTypeFilter('dirs');
    const dirRows = mockElements.hotFilesTableBody.children;
    assert.strictEqual(dirRows.length, 1);
    const dirsTabCells = dirRows[0].innerHTML.match(/<td[\s\S]*?<\/td>/g);
    assert.ok(dirsTabCells && dirsTabCells.length === 6, 'expected 6 td cells on dirs tab');
    assert.ok(dirsTabCells[4].includes('>3<'), `dirs tab must render '3' for listings in col 5, got: ${dirsTabCells[4]}`);
    console.log('OK');
    """

    proc = subprocess.run(
        ["node", "-e", node_script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"node failed:\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}"


def test_dashboard_workflow_roi_html_elements():
    """Verify index.html contains all Task 7 DOM anchors."""
    html_path = (
        Path(__file__).resolve().parent.parent
        / "src"
        / "context_monitor"
        / "dashboard"
        / "templates"
        / "index.html"
    )
    html = html_path.read_text(encoding="utf-8")
    required_ids = [
        "kpiForceMultiplier30d",
        "btnTmLeverage",
        "diagCmdPassRow",
        "workflowRoiSection",
        "cardWorkflowCohorts",
        "wfBucketSmall",
        "wfBucketMedium",
        "wfBucketLarge",
        "wfBucketZero",
        "wfBucketAll",
        "wfDays30",
        "wfDays90",
        "wfDaysAll",
        "wfAllBucketHint",
        "workflowCohortTableBody",
        "cardWorkMixChart",
        "wfGoldfishRuns",
        "wfGoldfishShare",
        "wfGoldfishCatchRate",
        "workMixChart",
        "modalWorkflowBadge",
        "modalEditSplit",
        "modalVerifyPassCard",
        "modalVerifyPass",
        "modalSteeringCard",
        "modalSteering",
        "modalGitCard",
        "modalGit",
    ]
    for el_id in required_ids:
        assert f'id="{el_id}"' in html, f"Missing id={el_id!r} in index.html"


def test_dashboard_frontend_leverage_resilience_and_workflow_roi():
    """Verify rolling FM, leverage timeline, honest resilience, Section 3d, and modal badges in script.js."""
    script_path = (
        Path(__file__).resolve().parent.parent
        / "src"
        / "context_monitor"
        / "dashboard"
        / "static"
        / "script.js"
    )

    node_script = r"""
    const assert = require('assert');
    const fs = require('fs');
    const code = fs.readFileSync(process.argv[1], 'utf8');

    function createMockEl(id) {
      return {
        id: id || '',
        textContent: '',
        innerHTML: '',
        title: '',
        className: '',
        style: {},
        children: [],
        options: [],
        value: '',
        dataset: {},
        classList: {
          _set: new Set(),
          add(...cls) { cls.forEach(c => this._set.add(c)); },
          remove(...cls) { cls.forEach(c => this._set.delete(c)); },
          contains(c) { return this._set.has(c); },
          toggle(c, force) {
            if (force === undefined) {
              if (this._set.has(c)) { this._set.delete(c); return false; }
              this._set.add(c); return true;
            }
            if (force) this._set.add(c); else this._set.delete(c);
            return !!force;
          }
        },
        appendChild(child) { this.children.push(child); return child; },
        addEventListener() {},
        setAttribute(k, v) { this[k] = v; },
        getContext() { return {}; },
        closest() { return this; },
        querySelector() { return null; },
        querySelectorAll() { return []; }
      };
    }

    const mockElements = {};
    const getEl = (id) => {
      if (!mockElements[id]) mockElements[id] = createMockEl(id);
      return mockElements[id];
    };

    const chartConfigs = {};
    class MockChart {
      constructor(ctx, config) {
        this.ctx = ctx;
        this.config = config;
        this.data = config.data;
        this.options = config.options;
        this._destroyed = false;
        this._updatedMode = null;
        if (ctx && ctx._id) chartConfigs[ctx._id] = this;
      }
      update(mode) { this._updatedMode = mode; }
      destroy() { this._destroyed = true; }
      static register() {}
    }
    const origGetEl = (id) => {
      const el = getEl(id);
      el.getContext = () => ({ _id: id });
      return el;
    };

    const mockDocument = {
      getElementById: origGetEl,
      createElement: (tag) => createMockEl(tag),
      querySelector: () => null,
      querySelectorAll: () => [],
      addEventListener: () => {}
    };

    const mockWindow = {
      location: { search: '', href: 'http://localhost:8765/', pathname: '/', hash: '' },
      addEventListener: () => {},
      history: { pushState: () => {} }
    };

    const fetchCalls = [];
    let mockSessionPayload = null;
    const mockWorkflowPayloads = {
      '30:large': {
        bucket: 'large',
        days: 30,
        project: 'all',
        has_backfilled_metrics: true,
        has_git_correlations: true,
        cohorts: [
          {
            cohort: 'goldfish',
            trees: 4,
            avg_lines: 2500,
            avg_prompts: 12,
            avg_pairing_min: 30.0,
            pre_edit_pairing_min: 8.5,
            post_edit_pairing_min: 21.5,
            goldfish_runs_per_tree: 2.0,
            agent_per_pairing: 1.8,
            tools_per_prompt: 9.2,
            tool_err_pct: 3.1,
            cmd_fail_pct: 5.0,
            verify_pass_rate: 91.2,
            first_pass_verify_rate: 75.0,
            edits_per_file: 2.4,
            cost_per_1k_lines: 1.45,
            overhead_cost_pct: 22.0,
            overhead_time_pct: 18.0,
            post_edit_approval_rate: 40.0,
            post_edit_defect_rate: 10.0,
            post_edit_rework_rate: 5.0,
            git_matched_trees: 3,
            git_survival_7d_rate: 88.5,
            git_followup_fix_rate: 12.0,
            git_revert_rate: 0.0
          }
        ],
        goldfish_summary: {
          trees: 4, total_runs: 8, runs_per_tree: 2.0,
          cost_share_pct: 22.0, time_share_pct: 18.0,
          pass_count: 5, minor_only_count: 1, major_count: 1, blocked_count: 1, aborted_count: 0,
          round1_pass_rate: 62.5, catch_rate: 25.0, total_blockers: 1, total_majors: 2
        },
        work_mix_weekly: [
          { week: '2026-W48', zero_edit_trees: 2, exec_trees: 6, zero_edit_pct: 25.0, goldfish_cost_pct: 19.5, goldfish_runs: 5 }
        ]
      },
      '90:large': {
        bucket: 'large',
        days: 90,
        project: 'all',
        has_backfilled_metrics: true,
        has_git_correlations: false,
        cohorts: [
          {
            cohort: 'direct<script>x</script>',
            trees: 2,
            avg_lines: 3000,
            avg_prompts: 10,
            avg_pairing_min: 20.0,
            pre_edit_pairing_min: 5.0,
            post_edit_pairing_min: 15.0,
            goldfish_runs_per_tree: 0.0,
            agent_per_pairing: 1.1,
            tools_per_prompt: 6.0,
            tool_err_pct: 2.0,
            cmd_fail_pct: null,
            verify_pass_rate: null,
            first_pass_verify_rate: null,
            edits_per_file: 1.5,
            cost_per_1k_lines: 0.9,
            overhead_cost_pct: 0.0,
            overhead_time_pct: 0.0,
            post_edit_approval_rate: null,
            post_edit_defect_rate: null,
            post_edit_rework_rate: null,
            git_matched_trees: 0,
            git_survival_7d_rate: null,
            git_followup_fix_rate: null,
            git_revert_rate: null
          }
        ],
        goldfish_summary: {
          trees: 0, total_runs: 0, runs_per_tree: 0.0,
          cost_share_pct: 0.0, time_share_pct: 0.0,
          pass_count: 0, minor_only_count: 0, major_count: 0, blocked_count: 0, aborted_count: 0,
          round1_pass_rate: null, catch_rate: null, total_blockers: 0, total_majors: 0
        },
        work_mix_weekly: []
      },
      '90:all': {
        bucket: 'all',
        days: 90,
        project: 'all',
        has_backfilled_metrics: true,
        has_git_correlations: false,
        cohorts: [],
        goldfish_summary: {
          trees: 0, total_runs: 0, runs_per_tree: 0.0,
          cost_share_pct: 0.0, time_share_pct: 0.0,
          pass_count: 0, minor_only_count: 0, major_count: 0, blocked_count: 0, aborted_count: 0,
          round1_pass_rate: null, catch_rate: null, total_blockers: 0, total_majors: 0
        },
        work_mix_weekly: []
      }
    };

    const mockFetch = async (url) => {
      const u = String(url || '');
      fetchCalls.push(u);
      if (u.includes('/api/workflow-roi')) {
        const qs = u.split('?')[1] || '';
        const params = new URLSearchParams(qs);
        const key = `${params.get('days') || '30'}:${params.get('bucket') || 'medium'}`;
        return { ok: true, status: 200, json: async () => mockWorkflowPayloads[key] || mockWorkflowPayloads['30:large'] };
      }
      if (u.includes('/api/session/')) {
        return { ok: true, status: 200, json: async () => mockSessionPayload };
      }
      return { ok: true, status: 200, json: async () => ({}) };
    };

    const codeHasOrder = code.includes("'workflowRoi'") && code.includes('tier2Order');
    const api = new Function('window', 'document', 'Chart', 'lucide', 'fetch', 'IS_STATIC_EXPORT', 'STATIC_DATA', 'code_has_order', `
      ${code}
      return {
        renderKPIs,
        renderTimelineChart,
        setTimelineViewMode: window.setTimelineViewMode,
        setWorkflowBucket: window.setWorkflowBucket,
        setWorkflowDays: window.setWorkflowDays,
        renderWorkflowRoi: typeof renderWorkflowRoi === 'function' ? renderWorkflowRoi : null,
        inspectSession: typeof inspectSession === 'function' ? inspectSession : null,
        hasWorkflowRoiInTier2: typeof TIER2_SECTIONS !== 'undefined' && Boolean(TIER2_SECTIONS.workflowRoi),
        tier2HasWorkflowRoiInOrder: code_has_order,
        getWorkMixChart: () => (typeof workMixChart !== 'undefined' ? workMixChart : null)
      };
    `)(mockWindow, mockDocument, MockChart, { createIcons: () => {} }, mockFetch, true, {}, codeHasOrder);

    (async () => {
      // 1. renderKPIs: rolling FM + honest resilience
      api.renderKPIs({
        force_multiplier: 3.5,
        force_multiplier_30d: 4.2,
        agent_ratio_all_time: 1.5,
        saved_ratio_all_time: 1.0,
        total_pairing_work: 3600,
        total_agent_work: 1800,
        saved_seconds: 9000,
        saved_hours: 3,
        resilience_rate: 97.5,
        failed_tool_calls: 2,
        total_tools: 80,
        cmd_pass_rate: 88.4,
        cmd_total: 43,
        cmd_failed: 5,
        verify_pass_rate: 81.2,
        verify_total: 16,
        verify_passed: 13,
        verify_failed: 3,
        first_pass_verify_rate: 66.7
      });
      assert.strictEqual(mockElements.kpiForceMultiplierSub.textContent, '~4.0h output / 1h 0m');
      assert.ok(mockElements.kpiForceMultiplier30d.textContent.includes('4.2x'));
      assert.ok(mockElements.kpiForceMultiplier30d.textContent.includes('Agent 1.5x'));
      assert.ok(mockElements.kpiForceMultiplier30d.textContent.includes('Saved 1x') || mockElements.kpiForceMultiplier30d.textContent.includes('Saved 1.0x'));
      assert.ok(mockElements.cardForceMultiplier.title.includes('Agent') && mockElements.cardForceMultiplier.title.includes('Saved'));
      assert.ok(mockElements.diagCmdPassRow.textContent.includes('Cmd Pass: 88.4%'));
      assert.ok(mockElements.diagCmdPassRow.textContent.includes('Verify: 81.2%'));
      assert.ok(mockElements.cardDiagResilience.title.includes('66.7%'));

      // Fallback when cmd_pass_rate and force_multiplier_30d are null
      api.renderKPIs({
        force_multiplier: 2.0,
        force_multiplier_30d: null,
        total_pairing_work: 3600,
        total_agent_work: 1800,
        saved_seconds: 1800,
        saved_hours: 0.5,
        cmd_pass_rate: null,
        verify_pass_rate: null
      });
      assert.ok(mockElements.kpiForceMultiplier30d.className.includes('hidden'));
      assert.ok(mockElements.diagCmdPassRow.className.includes('hidden'));

      // 2. Leverage timeline mode
      api.setTimelineViewMode('leverage');
      api.renderTimelineChart([
        {
          day: '2026-12-01',
          label: 'Dec 1',
          pairing_seconds: 3600,
          output_tok_per_pairing_hr: 120000,
          uncached_input_per_pairing_hr: 45000,
          force_multiplier: 3.4,
          agent_per_pairing: 1.65,
          blended_cost_per_mtok: 2.345,
          top_model_family: 'Claude'
        },
        {
          day: '2026-12-02',
          label: 'Dec 2',
          pairing_seconds: 0,
          output_tok_per_pairing_hr: null,
          uncached_input_per_pairing_hr: null,
          force_multiplier: null,
          agent_per_pairing: null,
          blended_cost_per_mtok: null,
          top_model_family: null
        }
      ]);
      const tlChart = chartConfigs.timelineChart;
      assert.ok(tlChart, 'timelineChart should be created');
      assert.strictEqual(tlChart.options.animation, false);
      assert.strictEqual(tlChart.options.animations, false);
      assert.strictEqual(tlChart.options.scales.y.title.text, 'Tokens / Pairing Hr');
      assert.strictEqual(tlChart.options.scales.y.beginAtZero, true);
      assert.strictEqual(tlChart.options.scales.yMult.title.text, 'Multiplier (x)');
      const fmDs = tlChart.data.datasets.find(d => d.label.includes('Force Multiplier'));
      const agpDs = tlChart.data.datasets.find(d => d.label.includes('ag/p'));
      assert.ok(fmDs && agpDs, 'expected both FM and ag/p line datasets');
      assert.deepStrictEqual(agpDs.borderDash, [6, 4]);
      assert.strictEqual(agpDs.pointStyle, 'triangle');
      assert.strictEqual(fmDs.pointStyle, 'circle');
      assert.strictEqual(fmDs.data[1], null);
      const footerLines = tlChart.options.plugins.tooltip.callbacks.footer([{ dataIndex: 0 }]);
      assert.ok(String(footerLines).includes('$2.345/M tok'));
      assert.ok(String(footerLines).includes('Claude'));

      // 3. Section 3d TIER2 registration & static-export-safe toggles
      assert.strictEqual(api.hasWorkflowRoiInTier2, true);
      assert.strictEqual(api.tier2HasWorkflowRoiInOrder, true);
      assert.ok(api.setWorkflowBucket && api.setWorkflowDays, 'expected workflow toggle functions');
      fetchCalls.length = 0;
      await api.setWorkflowBucket('large');
      assert.ok(fetchCalls.some(u => u.includes('/api/workflow-roi') && u.includes('bucket=large')));
      assert.ok(mockElements.wfGoldfishRuns.textContent.includes('2.0 runs/tree'));
      assert.ok(mockElements.wfGoldfishShare.textContent.includes('22.0% cost'));
      assert.ok(mockElements.wfGoldfishCatchRate.textContent.includes('25.0% catch'));
      assert.ok(mockElements.wfAllBucketHint.className.includes('hidden'));
      const wmChart = chartConfigs.workMixChart;
      assert.ok(wmChart, 'workMixChart should be created');
      assert.strictEqual(wmChart.options.animation, false);
      assert.strictEqual(wmChart.options.animations, false);
      assert.strictEqual(wmChart.options.scales.y.beginAtZero, true);

      // XSS escape check + days toggle + all-bucket hint
      await api.setWorkflowDays('90');
      assert.ok(fetchCalls.some(u => u.includes('/api/workflow-roi') && u.includes('days=90') && u.includes('bucket=large')));
      assert.ok(!mockElements.workflowCohortTableBody.innerHTML.includes('<script>'));
      assert.ok(mockElements.workflowCohortTableBody.innerHTML.includes('&lt;script&gt;'));

      await api.setWorkflowBucket('all');
      assert.ok(!mockElements.wfAllBucketHint.className.includes('hidden'));

      // 4. Session modal enrichment (standalone + Goldfish fleet)
      mockSessionPayload = {
        conversation: { id: 'solo-1', title: 'Solo Task', active_agent_seconds: 120, active_pairing_seconds: 300, total_steps: 4, tokens: 1000 },
        steps: [],
        top_consumers: [],
        fleet_summary: {
          subagent_count: 0,
          total_tokens: 1000,
          total_steps: 4,
          total_agent_seconds: 120,
          workflow_cohort: 'direct',
          goldfish_runs: 0,
          goldfish_cost_pct: 0.0,
          goldfish_verdicts: [],
          pre_edit_pairing_seconds: 120,
          post_edit_pairing_seconds: 180,
          verify_cmds: 0,
          verify_passed: 0,
          verify_pass_rate: null,
          post_edit_steering: { total_turns: 0, approvals: 0, defects: 0, reworks: 0, gates: 0, neutrals: 0 },
          git_correlation: null
        }
      };
      await api.inspectSession('solo-1');
      assert.ok(mockElements.modalWorkflowBadge.textContent.includes('direct'));
      assert.ok(mockElements.modalEditSplit.textContent.includes('Pre-edit 2m') && mockElements.modalEditSplit.textContent.includes('Post-edit 3m'));
      assert.strictEqual(mockElements.modalGit.textContent, '—');

      mockSessionPayload = {
        conversation: { id: 'gf-root', title: 'GF Task', active_agent_seconds: 600, active_pairing_seconds: 900, total_steps: 20, tokens: 50000 },
        steps: [],
        top_consumers: [],
        fleet_summary: {
          subagent_count: 2,
          total_tokens: 90000,
          total_steps: 40,
          total_agent_seconds: 1200,
          workflow_cohort: 'goldfish',
          goldfish_runs: 2,
          goldfish_cost_pct: 24.5,
          goldfish_verdicts: [
            { conversation_id: 'gf-1', subagent_type: 'codebase-reality-goldfish', verdict: 'blocked', blockers: 1, majors: 0, minors: 0 }
          ],
          pre_edit_pairing_seconds: 300,
          post_edit_pairing_seconds: 600,
          verify_cmds: 4,
          verify_passed: 3,
          verify_pass_rate: 75.0,
          post_edit_steering: { total_turns: 5, approvals: 2, defects: 1, reworks: 1, gates: 0, neutrals: 1 },
          git_correlation: {
            repo_root: '/repo',
            matched_commits: 2,
            net_lines_added: 120,
            net_lines_deleted: 30,
            revert_commits_48h: 1,
            followup_fix_commits_48h: 0,
            lines_authored_7d: 100,
            lines_survived_7d: 85,
            survival_7d_rate: 85.0
          }
        }
      };
      await api.inspectSession('gf-root');
      assert.ok(mockElements.modalWorkflowBadge.textContent.includes('goldfish'));
      assert.ok(mockElements.modalWorkflowBadge.textContent.includes('24.5%'));
      assert.ok(mockElements.modalWorkflowBadge.title.includes('blocked'));
      assert.ok(mockElements.modalVerifyPass.textContent.includes('75.0%'));
      assert.ok(mockElements.modalSteering.textContent.includes('2') && mockElements.modalSteering.textContent.includes('1'));
      assert.ok(mockElements.modalGit.textContent.includes('85.0%'));
      console.log('OK');
    })().catch(err => {
      console.error(err);
      process.exit(1);
    });
    """

    proc = subprocess.run(
        ["node", "-e", node_script, str(script_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"node failed:\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}"


def test_dashboard_workflow_roi_no_transitions_and_title_escaping():
    """Verify #btnTmLeverage and #wfBucket*/#wfDays* omit transition and #btnTmLeverage escapes '&'."""
    import re

    root = Path(__file__).resolve().parent.parent
    html = (
        root / "src" / "context_monitor" / "dashboard" / "templates" / "index.html"
    ).read_text(encoding="utf-8")
    js = (
        root / "src" / "context_monitor" / "dashboard" / "static" / "script.js"
    ).read_text(encoding="utf-8")

    # #btnTmLeverage title must escape raw '&'
    btn_leverage_match = re.search(r'<button[^>]*id="btnTmLeverage"[^>]*>', html)
    assert btn_leverage_match, "Missing #btnTmLeverage button in index.html"
    btn_leverage_tag = btn_leverage_match.group(0)
    assert "&amp;" in btn_leverage_tag, "#btnTmLeverage title must use &amp;"
    assert not re.search(r"\btransition\b", btn_leverage_tag), (
        "#btnTmLeverage must not include Tailwind transition class"
    )

    for btn_id in (
        "wfBucketSmall",
        "wfBucketMedium",
        "wfBucketLarge",
        "wfBucketZero",
        "wfBucketAll",
        "wfDays30",
        "wfDays90",
        "wfDaysAll",
    ):
        m = re.search(rf'<button[^>]*id="{btn_id}"[^>]*>', html)
        assert m, f"Missing #{btn_id} button in index.html"
        assert not re.search(r"\btransition\b", m.group(0)), (
            f"#{btn_id} must not include Tailwind transition class"
        )

    fn_match = re.search(
        r"function updateWorkflowToggleButtons\(\)\s*\{.*?\n    \}", js, re.S
    )
    assert fn_match, "Missing updateWorkflowToggleButtons() in script.js"
    assert not re.search(r"\btransition\b", fn_match.group(0)), (
        "updateWorkflowToggleButtons() must not include transition class"
    )


def test_dashboard_workflow_roi_race_guards_null_ratios_and_escaping():
    """Verify fetch race guards, null ratios, verify_resolved denom, plain badge text, and XSS escaping."""
    script_path = (
        Path(__file__).resolve().parent.parent
        / "src"
        / "context_monitor"
        / "dashboard"
        / "static"
        / "script.js"
    )

    node_script = r"""
    const assert = require('assert');
    const fs = require('fs');
    const code = fs.readFileSync(process.argv[1], 'utf8');

    function createMockEl(id) {
      return {
        id: id || '',
        textContent: '',
        innerHTML: '',
        title: '',
        className: '',
        style: {},
        children: [],
        options: [],
        value: '',
        dataset: {},
        classList: {
          _set: new Set(),
          add(...cls) { cls.forEach(c => this._set.add(c)); },
          remove(...cls) { cls.forEach(c => this._set.delete(c)); },
          contains(c) { return this._set.has(c); },
          toggle(c, force) {
            if (force === undefined) {
              if (this._set.has(c)) { this._set.delete(c); return false; }
              this._set.add(c); return true;
            }
            if (force) this._set.add(c); else this._set.delete(c);
            return !!force;
          }
        },
        appendChild(child) { this.children.push(child); return child; },
        addEventListener() {},
        setAttribute(k, v) { this[k] = v; },
        getContext() { return { _id: id }; },
        closest() { return this; },
        querySelector() { return null; },
        querySelectorAll() { return []; }
      };
    }

    const mockElements = {};
    const getEl = (id) => {
      if (!mockElements[id]) mockElements[id] = createMockEl(id);
      return mockElements[id];
    };

    class MockChart {
      constructor(ctx, config) {
        this.ctx = ctx;
        this.config = config;
        this.data = config.data;
        this.options = config.options;
      }
      update() {}
      destroy() {}
      static register() {}
    }

    const mockDocument = {
      getElementById: getEl,
      createElement: (tag) => createMockEl(tag),
      querySelector: () => null,
      querySelectorAll: () => [],
      addEventListener: () => {}
    };

    const mockWindow = {
      location: { search: '', href: 'http://localhost:8765/', pathname: '/', hash: '' },
      addEventListener: () => {},
      history: { pushState: () => {}, replaceState: () => {} }
    };

    const deferredQueue = [];
    let mockFetchImpl = null;
    const mockFetch = (url, opts) => {
      if (mockFetchImpl) return mockFetchImpl(url, opts);
      return new Promise((resolve, reject) => {
        deferredQueue.push({ url: String(url || ''), opts, resolve, reject });
      });
    };

    function makeWfPayload(days, bucket, cohortName, overrides) {
      return {
        bucket,
        days: days === 'all' ? null : Number(days),
        project: 'all',
        has_backfilled_metrics: true,
        has_git_correlations: false,
        cohorts: [Object.assign({
          cohort: cohortName,
          trees: 1,
          agent_per_pairing: 1.5,
          tools_per_prompt: 4.0,
          pre_edit_pairing_min: 1.0,
          post_edit_pairing_min: 2.0,
          verify_pass_rate: 100.0,
          edits_per_file: 1.2,
          cost_per_1k_lines: 0.5,
          overhead_cost_pct: 10.0,
          post_edit_defect_rate: 0.0,
          post_edit_rework_rate: 0.0,
          git_survival_7d_rate: null
        }, overrides || {})],
        goldfish_summary: { runs_per_tree: 0, cost_share_pct: 0, catch_rate: null },
        work_mix_weekly: []
      };
    }

    const api = new Function('window', 'document', 'Chart', 'lucide', 'fetch', 'IS_STATIC_EXPORT', 'STATIC_DATA', `
      ${code}
      return {
        renderKPIs,
        renderWorkflowRoi,
        inspectSession,
        refreshTier2Endpoint,
        fetchAndRenderWorkflowRoi,
        setTimelineViewMode: window.setTimelineViewMode,
        setWorkflowBucket: window.setWorkflowBucket,
        setWorkflowDays: window.setWorkflowDays,
        handleProjectChange: window.handleProjectChange,
        getCurrentWorkflowDays: () => currentWorkflowDays,
        getCurrentWorkflowBucket: () => currentWorkflowBucket,
        getCurrentProject: () => currentProject
      };
    `)(mockWindow, mockDocument, MockChart, { createIcons: () => {} }, mockFetch, false, {});

    (async () => {
      // 1. setTimelineViewMode('leverage') must NOT re-add 'transition' to #btnTmLeverage
      api.setTimelineViewMode('leverage');
      assert.ok(
        !/\btransition\b/.test(mockElements.btnTmLeverage.className),
        `#btnTmLeverage should not have transition class, got: ${mockElements.btnTmLeverage.className}`
      );
      api.setTimelineViewMode('stacked');
      assert.ok(
        !/\btransition\b/.test(mockElements.btnTmLeverage.className),
        `#btnTmLeverage should stay transition-free when inactive, got: ${mockElements.btnTmLeverage.className}`
      );

      // 2. Out-of-order response race: setWorkflowDays('all') (late) vs setWorkflowDays('30') (fast)
      deferredQueue.length = 0;
      const pAll = api.setWorkflowDays('all');
      const p30 = api.setWorkflowDays('30');
      const reqAll = deferredQueue.find(r => r.url.includes('days=all'));
      const req30 = deferredQueue.find(r => r.url.includes('days=30'));
      assert.ok(reqAll && req30, 'expected both workflow-roi requests');
      req30.resolve({ ok: true, status: 200, json: async () => makeWfPayload('30', 'medium', 'cohort-30d') });
      await p30;
      assert.strictEqual(api.getCurrentWorkflowDays(), '30');
      assert.ok(mockElements.workflowCohortTableBody.innerHTML.includes('cohort-30d'));
      reqAll.resolve({ ok: true, status: 200, json: async () => makeWfPayload('all', 'medium', 'cohort-all-STALE') });
      await pAll;
      assert.strictEqual(api.getCurrentWorkflowDays(), '30', 'stale all response must not snap days back');
      assert.ok(mockElements.workflowCohortTableBody.innerHTML.includes('cohort-30d'));
      assert.ok(!mockElements.workflowCohortTableBody.innerHTML.includes('cohort-all-STALE'));

      // 3. In-flight refreshTier2Endpoint('workflowRoi') resolving after setWorkflowDays('30') is dropped
      deferredQueue.length = 0;
      const pTier2 = api.refreshTier2Endpoint('workflowRoi');
      const reqTier2 = deferredQueue[0];
      assert.ok(reqTier2 && reqTier2.url.includes('/api/workflow-roi'));
      const pUser30 = api.setWorkflowDays('30');
      const reqUser30 = deferredQueue[1];
      assert.ok(reqUser30 && reqUser30.url.includes('days=30'));
      reqUser30.resolve({ ok: true, status: 200, json: async () => makeWfPayload('30', 'medium', 'user-30d-win') });
      await pUser30;
      reqTier2.resolve({ ok: true, status: 200, json: async () => makeWfPayload('all', 'medium', 'tier2-stale-overwrite') });
      await pTier2;
      assert.ok(mockElements.workflowCohortTableBody.innerHTML.includes('user-30d-win'));
      assert.ok(!mockElements.workflowCohortTableBody.innerHTML.includes('tier2-stale-overwrite'));

      // 4. handleProjectChange('projB') invalidates in-flight fetchAndRenderWorkflowRoi() from 'projA'
      mockFetchImpl = (url) => {
        const u = String(url || '');
        if (u.includes('/api/workflow-roi')) {
          return new Promise((resolve, reject) => {
            deferredQueue.push({ url: u, resolve, reject });
          });
        }
        return Promise.resolve({ ok: true, status: 200, json: async () => ({}) });
      };
      deferredQueue.length = 0;
      api.handleProjectChange('projA', false);
      const projAReqs = deferredQueue.filter(r => r.url.includes('project=projA'));
      assert.ok(projAReqs.length >= 1, 'expected workflow-roi fetch for projA');
      const pProjAWf = api.fetchAndRenderWorkflowRoi();
      const latestProjAReq = deferredQueue[deferredQueue.length - 1];
      api.handleProjectChange('projB', false);
      latestProjAReq.resolve({ ok: true, status: 200, json: async () => makeWfPayload('30', 'medium', 'projA-STALE') });
      await pProjAWf;
      assert.strictEqual(api.getCurrentProject(), 'projB');
      assert.ok(!mockElements.workflowCohortTableBody.innerHTML.includes('projA-STALE'));

      // 5. Null agent_per_pairing / edits_per_file render '—' instead of '0.00x' / '0.00'
      api.renderWorkflowRoi(makeWfPayload('30', 'medium', 'null-ratios', {
        agent_per_pairing: null,
        edits_per_file: null
      }));
      const wfHtml = mockElements.workflowCohortTableBody.innerHTML;
      assert.ok(!wfHtml.includes('0.00x'), `null agent_per_pairing rendered 0.00x: ${wfHtml}`);
      assert.ok(!wfHtml.includes('>0.00<'), `null edits_per_file rendered 0.00: ${wfHtml}`);
      assert.ok((wfHtml.match(/>—</g) || []).length >= 2, `expected '—' cells for null ratios: ${wfHtml}`);

      // 6. inspectSession: verify_resolved denom + plain-text modalWorkflowBadge + XSS escaping
      const xss = '<img src=x onerror=alert(1)>';
      mockFetchImpl = async (url) => {
        if (String(url).includes('/api/session/s-resolved')) {
          return {
            ok: true, status: 200, json: async () => ({
              conversation: { id: 's-resolved', title: 'Test', active_agent_seconds: 10, active_pairing_seconds: 20, total_steps: 1, tokens: 100 },
              steps: [{ step_index: 1, activity: xss, tool_or_source: xss, est_tokens: 100, detail: xss }],
              top_consumers: [{ step_index: 1, activity: xss, tool_or_source: xss, est_tokens: 100, detail: xss }],
              fleet_summary: {
                workflow_cohort: 'plan & exec',
                goldfish_runs: 1,
                goldfish_cost_pct: 12.5,
                goldfish_verdicts: [{ subagent_type: 'plan & spec', verdict: 'pass', blockers: 0, majors: 0, minors: 0 }],
                verify_cmds: 3,
                verify_passed: 2,
                verify_resolved: 2,
                verify_pass_rate: 100.0
              }
            })
          };
        }
        return {
          ok: true, status: 200, json: async () => ({
            conversation: { id: 's-legacy', title: 'Legacy', active_agent_seconds: 10, active_pairing_seconds: 20, total_steps: 1, tokens: 100 },
            steps: [],
            top_consumers: [],
            fleet_summary: {
              verify_cmds: 4,
              verify_passed: 3,
              verify_pass_rate: 75.0
            }
          })
        };
      };

      await api.inspectSession('s-resolved');
      assert.strictEqual(mockElements.modalVerifyPass.textContent, '100.0% (2/2)');
      assert.ok(mockElements.modalWorkflowBadge.textContent.includes('plan & exec'));
      assert.ok(!mockElements.modalWorkflowBadge.textContent.includes('&amp;'));
      assert.ok(mockElements.modalWorkflowBadge.title.includes('plan & spec'));
      assert.ok(!mockElements.modalWorkflowBadge.title.includes('&amp;'));

      const tcHtml = mockElements.modalTopConsumers.children.map(tr => tr.innerHTML).join('');
      const stHtml = mockElements.modalStepList.children.map(tr => tr.innerHTML).join('');
      assert.ok(!tcHtml.includes('<img'), `modalTopConsumers did not escape HTML: ${tcHtml}`);
      assert.ok(tcHtml.includes('&lt;img'), `modalTopConsumers missing escaped tag: ${tcHtml}`);
      assert.ok(!stHtml.includes('<img'), `modalStepList did not escape HTML: ${stHtml}`);
      assert.ok(stHtml.includes('&lt;img'), `modalStepList missing escaped tag: ${stHtml}`);

      await api.inspectSession('s-legacy');
      assert.strictEqual(mockElements.modalVerifyPass.textContent, '75.0% (3/4)');

      // 7. bloatTableBody escapes phase & detail
      api.renderKPIs({
        bloat_steps: [{ step_index: 7, phase: xss, est_tokens: 500, detail: xss }]
      });
      const bloatHtml = mockElements.bloatTableBody.children.map(tr => tr.innerHTML).join('');
      assert.ok(!bloatHtml.includes('<img'), `bloatTableBody did not escape HTML: ${bloatHtml}`);
      assert.ok(bloatHtml.includes('&lt;img'), `bloatTableBody missing escaped tag: ${bloatHtml}`);

      console.log('OK');
    })().catch(err => {
      console.error(err);
      process.exit(1);
    });
    """

    proc = subprocess.run(
        ["node", "-e", node_script, str(script_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"node failed:\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}"


def test_dashboard_export_standalone_html_workflow_roi_shim(tmp_path, monkeypatch):
    """Verify exported standalone HTML escapes </script> and executes /api/workflow-roi shim in Node.js."""
    import re
    import context_monitor.dashboard.server as server_mod
    from context_monitor.db import init_db

    db_file = tmp_path / "analytics.db"
    init_db(db_file)
    conn = _get_ro_conn(db_file)
    conn.execute(
        "INSERT INTO conversations (id, title, project, created_at, updated_at, duration_seconds, total_steps) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            "xss-conv-1",
            "Bad </script><img onerror=alert(1)> Title",
            "demo",
            "2026-12-01T10:00:00Z",
            "2026-12-01T10:10:00Z",
            600.0,
            5,
        ),
    )
    conn.commit()
    conn.close()

    monkeypatch.setattr(server_mod, "init_db", lambda: init_db(db_file))
    monkeypatch.setattr(
        server_mod, "get_db_connection", lambda: _get_ro_conn(db_file)
    )
    out_html = tmp_path / "dashboard.html"
    server_mod.export_standalone_html(out_html)
    html = out_html.read_text(encoding="utf-8")
    assert "</script><img onerror=alert(1)>" not in html
    assert "\\u003c/script\\u003e" in html
    assert '"workflow_roi"' in html
    assert '"90:small"' in html
    assert "/api/workflow-roi" in html

    # Extract the embedded STATIC_DATA + window.fetch shim <script> block and execute in Node.js
    script_blocks = re.findall(r"<script>(.*?)</script>", html, re.S)
    shim_script = next((s for s in script_blocks if "const STATIC_DATA =" in s), None)
    assert shim_script is not None, "Could not find embedded STATIC_DATA <script> block"

    shim_file = tmp_path / "embedded_shim.js"
    shim_file.write_text(shim_script, encoding="utf-8")

    node_script = r"""
    const assert = require('assert');
    const fs = require('fs');
    const shimCode = fs.readFileSync(process.argv[1], 'utf8');
    const windowObj = {};
    const staticData = new Function('window', `${shimCode}\nreturn STATIC_DATA;`)(windowObj);
    assert.ok(staticData && staticData.workflow_roi, 'expected STATIC_DATA.workflow_roi');
    assert.ok(typeof windowObj.fetch === 'function', 'expected window.fetch shim');

    (async () => {
      const r90 = await (await windowObj.fetch('/api/workflow-roi?days=90&bucket=small')).json();
      assert.deepStrictEqual(r90, staticData.workflow_roi['90:small']);
      assert.strictEqual(r90.days, 90);
      assert.strictEqual(r90.bucket, 'small');

      const rAllZero = await (await windowObj.fetch('/api/workflow-roi?days=all&bucket=zero_edit')).json();
      assert.deepStrictEqual(rAllZero, staticData.workflow_roi['all:zero_edit']);
      assert.strictEqual(rAllZero.days, null);
      assert.strictEqual(rAllZero.bucket, 'zero_edit');

      const rEmptyTrim = await (await windowObj.fetch('/api/workflow-roi?days=&bucket=%20small%20')).json();
      assert.deepStrictEqual(rEmptyTrim, staticData.workflow_roi['all:small']);
      assert.strictEqual(rEmptyTrim.days, null);
      assert.strictEqual(rEmptyTrim.bucket, 'small');

      console.log('OK');
    })().catch(err => {
      console.error(err);
      process.exit(1);
    });
    """

    proc = subprocess.run(
        ["node", "-e", node_script, str(shim_file)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"node failed:\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}"


def _get_ro_conn(db_file):
    import sqlite3

    conn = sqlite3.connect(str(db_file))
    conn.row_factory = sqlite3.Row
    return conn


















