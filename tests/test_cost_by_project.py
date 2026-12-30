from context_monitor.db import get_db_connection, init_db
from context_monitor.dashboard.api_routes import (
    query_cost_by_project,
    query_summary_data,
)


def test_query_cost_by_project_empty(tmp_path):
    db_file = tmp_path / "test_empty.db"
    init_db(db_file)
    conn = get_db_connection(db_file)

    res = query_cost_by_project(conn)
    conn.close()

    assert res["total_cost"] == 0.0
    assert res["projects"] == []


def test_query_cost_by_project_aggregation(tmp_path):
    db_file = tmp_path / "test_cost_proj.db"
    init_db(db_file)
    conn = get_db_connection(db_file)

    # Insert conversations with various projects and costs
    convs = [
        (
            "c1",
            "Conv 1",
            "agy-context-monitor",
            "Gemini Flash",
            "2026-08-20T10:00:00Z",
            10,
            50000,
            1.50,
            40000,
            10000,
        ),
        (
            "c2",
            "Conv 2",
            "agy-context-monitor",
            "Gemini Pro",
            "2026-08-21T10:00:00Z",
            5,
            25000,
            2.50,
            20000,
            5000,
        ),
        (
            "c3",
            "Conv 3",
            "ledger",
            "Gemini Flash",
            "2026-08-22T10:00:00Z",
            20,
            100000,
            6.00,
            80000,
            20000,
        ),
        (
            "c4",
            "Conv 4",
            None,
            "Gemini Flash",
            "2026-08-23T10:00:00Z",
            2,
            10000,
            0.50,
            8000,
            2000,
        ),
        (
            "c5",
            "Conv 5",
            "",
            "Gemini Flash",
            "2026-08-24T10:00:00Z",
            2,
            10000,
            0.50,
            8000,
            2000,
        ),
    ]

    conn.executemany(
        """
        INSERT INTO conversations (
            id, title, project, model_name, created_at, total_steps, total_tokens,
            billed_cost, billed_input_tokens, billed_output_tokens
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """,
        convs,
    )
    conn.commit()

    res = query_cost_by_project(conn)
    conn.close()

    assert res["total_cost"] == 11.0
    projects = res["projects"]
    assert len(projects) == 3  # ledger, agy-context-monitor, (unassigned)

    # Should be sorted by cost DESC
    assert projects[0]["project"] == "ledger"
    assert projects[0]["cost"] == 6.0
    assert projects[0]["sessions"] == 1
    assert projects[0]["percentage"] == round(6.0 / 11.0 * 100, 1)

    assert projects[1]["project"] == "agy-context-monitor"
    assert projects[1]["cost"] == 4.0
    assert projects[1]["sessions"] == 2
    assert projects[1]["tokens"] == 75000
    assert projects[1]["percentage"] == round(4.0 / 11.0 * 100, 1)

    assert projects[2]["project"] == "(unassigned)"
    assert projects[2]["cost"] == 1.0
    assert projects[2]["sessions"] == 2
    assert projects[2]["percentage"] == round(1.0 / 11.0 * 100, 1)

    # Top sessions globally
    top_sessions = res["top_sessions"]
    assert len(top_sessions) == 5
    assert top_sessions[0]["id"] == "c3"
    assert top_sessions[0]["billed_cost"] == 6.0
    assert top_sessions[0]["project"] == "ledger"
    assert top_sessions[1]["id"] == "c2"
    assert top_sessions[1]["billed_cost"] == 2.50


def test_query_cost_by_project_top_sessions_filtered(tmp_path):
    db_file = tmp_path / "test_cost_proj_filter.db"
    init_db(db_file)
    conn = get_db_connection(db_file)

    convs = [
        (
            "c1",
            "Conv 1",
            "agy-context-monitor",
            "Gemini Flash",
            "2026-08-20T10:00:00Z",
            10,
            50000,
            1.50,
            40000,
            10000,
        ),
        (
            "c2",
            "Conv 2",
            "agy-context-monitor",
            "Gemini Pro",
            "2026-08-21T10:00:00Z",
            5,
            25000,
            2.50,
            20000,
            5000,
        ),
        (
            "c3",
            "Conv 3",
            "ledger",
            "Gemini Flash",
            "2026-08-22T10:00:00Z",
            20,
            100000,
            6.00,
            80000,
            20000,
        ),
        (
            "c4",
            "Conv 4",
            None,
            "Gemini Flash",
            "2026-08-23T10:00:00Z",
            2,
            10000,
            0.50,
            8000,
            2000,
        ),
    ]
    conn.executemany(
        """
        INSERT INTO conversations (
            id, title, project, model_name, created_at, total_steps, total_tokens,
            billed_cost, billed_input_tokens, billed_output_tokens
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """,
        convs,
    )
    conn.commit()

    # When filtered to agy-context-monitor
    res_agy = query_cost_by_project(conn, project="agy-context-monitor")
    assert len(res_agy["projects"]) == 3  # All projects still returned for the chart!
    assert len(res_agy["top_sessions"]) == 2  # Only agy-context-monitor sessions!
    assert res_agy["top_sessions"][0]["id"] == "c2"
    assert res_agy["top_sessions"][1]["id"] == "c1"

    # When filtered to (unassigned)
    res_unassigned = query_cost_by_project(conn, project="(unassigned)")
    assert len(res_unassigned["top_sessions"]) == 1
    assert res_unassigned["top_sessions"][0]["id"] == "c4"
    conn.close()


def test_query_summary_data_with_unassigned_filter(tmp_path):
    db_file = tmp_path / "test_unassigned_filter.db"
    init_db(db_file)
    conn = get_db_connection(db_file)

    conn.execute("""
        INSERT INTO conversations (id, title, project, model_name, created_at, total_steps, total_tokens, billed_cost)
        VALUES ('c1', 'Conv 1', 'ledger', 'Gemini Flash', '2026-08-20T10:00:00Z', 10, 50000, 5.00)
    """)
    conn.execute("""
        INSERT INTO conversations (id, title, project, model_name, created_at, total_steps, total_tokens, billed_cost)
        VALUES ('c2', 'Conv 2', NULL, 'Gemini Flash', '2026-08-21T10:00:00Z', 4, 20000, 1.00)
    """)
    conn.commit()

    summary_all = query_summary_data(conn)
    summary_ledger = query_summary_data(conn, project="ledger")
    summary_unassigned = query_summary_data(conn, project="(unassigned)")
    conn.close()

    assert summary_all["total_convs"] == 2
    assert summary_all["total_billed_cost"] == 6.0

    assert summary_ledger["total_convs"] == 1
    assert summary_ledger["total_billed_cost"] == 5.0

    assert summary_unassigned["total_convs"] == 1
    assert summary_unassigned["total_billed_cost"] == 1.0


def test_export_standalone_html_includes_cost_by_project(tmp_path, monkeypatch):
    from context_monitor.dashboard.server import export_standalone_html

    db_file = tmp_path / "test_export.db"
    init_db(db_file)
    conn = get_db_connection(db_file)
    conn.execute("""
        INSERT INTO conversations (id, title, project, model_name, created_at, total_steps, total_tokens, billed_cost)
        VALUES ('c1', 'Conv 1', 'agy-context-monitor', 'Gemini Flash', '2026-08-20T10:00:00Z', 10, 50000, 3.50)
    """)
    conn.commit()
    conn.close()

    monkeypatch.setattr(
        "context_monitor.dashboard.server.get_db_connection",
        lambda: get_db_connection(db_file),
    )
    out_html = tmp_path / "report.html"
    export_standalone_html(out_html)

    assert out_html.exists()
    content = out_html.read_text(encoding="utf-8")
    assert "cost_by_project" in content
    assert "agy-context-monitor" in content
    assert "/api/cost-by-project" in content
    assert 'id="cardTimeSaved"' in content
    assert "Calculated from automated developer actions" in content
    assert 'id="cardForceMultiplier"' in content
    assert "Pairing Force Multiplier" in content
    assert 'id="cardAutonomy"' in content
    assert "Autonomous leverage ratio" in content
    assert 'id="cardThinking"' in content
    assert "Internal chain-of-thought volume" in content
    assert 'id="cardCodeLines"' in content
    assert "Total code authored" in content
    assert 'id="cardDiagReRead"' in content
    assert "Measures file inspection efficiency" in content
    assert 'id="cardDiagCacheRate"' in content
    assert 'id="btnTmCache"' in content
    assert 'id="cardDiagResilience"' in content
    assert "First-attempt execution success rate" in content
    assert "Context Bloat Culprits" in content
    assert "High-watermark threshold" in content

    out_html_convs = tmp_path / "report_with_convs.html"
    export_standalone_html(out_html_convs, include_conversations=True)
    content_convs = out_html_convs.read_text(encoding="utf-8")
    assert 'id="modalCacheRateCard"' in content_convs
    assert "File re-read health" in content_convs


def test_query_summary_dev_time_saved_breakdown(tmp_path):
    db_file = tmp_path / "test_summary_saved.db"
    init_db(db_file)
    conn = get_db_connection(db_file)

    conn.execute("""
        INSERT INTO conversations (id, title, project, model_name, created_at, total_steps, total_tokens, billed_cost)
        VALUES ('c1', 'Conv 1', 'test_proj', 'Gemini Flash', '2026-08-20T10:00:00Z', 5, 10000, 0.50)
    """)
    # Insert tool executions: 2 reads (30s each = 60s), 1 cmd (45s), 1 edit (120s) -> total 225s
    conn.execute(
        "INSERT INTO tool_executions (conversation_id, step_index, tool_name) VALUES ('c1', 1, 'view_file')"
    )
    conn.execute(
        "INSERT INTO tool_executions (conversation_id, step_index, tool_name) VALUES ('c1', 2, 'grep_search')"
    )
    conn.execute(
        "INSERT INTO tool_executions (conversation_id, step_index, tool_name) VALUES ('c1', 3, 'run_command')"
    )
    conn.execute(
        "INSERT INTO tool_executions (conversation_id, step_index, tool_name) VALUES ('c1', 4, 'replace_file_content')"
    )
    conn.commit()

    summary = query_summary_data(conn)
    conn.close()

    assert summary["saved_reads"] == 2
    assert summary["saved_cmds"] == 1
    assert summary["saved_edits"] == 1
    assert "saved_hours" in summary


def test_query_summary_dev_time_saved_renamed_tools(tmp_path):
    db_file = tmp_path / "test_summary_saved_renamed.db"
    init_db(db_file)
    conn = get_db_connection(db_file)

    conn.execute("""
        INSERT INTO conversations (id, title, project, model_name, created_at, total_steps, total_tokens, billed_cost)
        VALUES ('c1', 'Conv 1', 'test_proj', 'Gemini Flash', '2026-08-20T10:00:00Z', 4, 10000, 0.50)
    """)
    conn.executemany(
        "INSERT INTO tool_executions (conversation_id, step_index, tool_name) VALUES ('c1', ?, ?)",
        [
            (1, "read_file"),
            (2, "write_file"),
            (3, "edit_file"),
            (4, "run_command"),
        ],
    )
    conn.commit()

    summary = query_summary_data(conn)
    conn.close()

    assert summary["saved_reads"] == 1
    assert summary["saved_cmds"] == 1
    assert summary["saved_edits"] == 2
    assert summary["saved_seconds"] == 315


def test_query_cost_by_project_tokens_reflects_actual_api_consumption(tmp_path):
    """
    Verifies that query_cost_by_project returns actual API tokens (billed_input_tokens + billed_output_tokens)
    for projects and top_sessions while retaining disk_tokens.
    """
    db_file = tmp_path / "test_proj_actual_tokens.db"
    init_db(db_file)
    conn = get_db_connection(db_file)

    # In this conversation:
    # total_tokens (on-disk) = 15,000
    # billed_input_tokens = 80,000, billed_output_tokens = 2,000 -> actual API tokens = 82,000
    conn.execute("""
        INSERT INTO conversations (
            id, title, project, model_name, created_at, total_steps, total_tokens,
            billed_cost, billed_input_tokens, billed_output_tokens
        )
        VALUES ('c-act', 'Session Actual', 'my-repo', 'Gemini Pro', '2026-08-25T10:00:00Z', 5, 15000, 1.25, 80000, 2000)
    """)
    conn.commit()

    res = query_cost_by_project(conn)
    conn.close()

    assert len(res["projects"]) == 1
    proj = res["projects"][0]
    assert proj["project"] == "my-repo"
    assert proj["tokens"] == 82000
    assert proj["disk_tokens"] == 15000

    top_sess = res["top_sessions"][0]
    assert top_sess["id"] == "c-act"
    assert top_sess["tokens"] == 82000
    assert top_sess["disk_tokens"] == 15000


def test_query_cost_by_project_campaign_grouping_and_subagent_rollup(tmp_path):
    """
    Verifies that query_cost_by_project groups top_sessions by Campaign:
    - Rolls up billed_cost, billed_input_tokens, billed_output_tokens, total_tokens, total_steps
    - Computes local_cost (root session cost) and subagent_count
    - Retains root metadata (id, title, project, model_name)
    - Standalone sessions retain subagent_count = 0 and exact original values
    - Project filtering applies to the campaign
    """
    db_file = tmp_path / "test_campaign_rollup.db"
    init_db(db_file)
    conn = get_db_connection(db_file)

    conn.execute("""
        INSERT INTO conversations (
            id, root_id, parent_id, title, project, model_name, created_at,
            total_steps, total_tokens, billed_cost, billed_input_tokens, billed_output_tokens
        ) VALUES 
        ('camp-root', NULL, NULL, 'Root Campaign', 'apollo', 'Gemini Pro', '2026-08-26T10:00:00Z',
         10, 20000, 5.00, 15000, 5000),
        ('sub-1', 'camp-root', 'camp-root', 'Child Worker 1', 'apollo', 'Gemini Flash', '2026-08-26T10:05:00Z',
         6, 10000, 3.00, 8000, 2000),
        ('sub-2', 'camp-root', 'sub-1', 'Child Worker 2', 'apollo', 'Gemini Flash', '2026-08-26T10:10:00Z',
         4, 5000, 1.50, 4000, 1000),
        ('solo', NULL, NULL, 'Solo Task', 'artemis', 'Gemini Flash', '2026-08-26T11:00:00Z',
         5, 8000, 2.00, 6000, 2000)
    """)
    conn.commit()

    res = query_cost_by_project(conn)
    top = res["top_sessions"]
    assert len(top) == 2  # camp-root (campaign) and solo

    # First session: rolled-up campaign
    camp = top[0]
    assert camp["id"] == "camp-root"
    assert camp["title"] == "Root Campaign"
    assert camp["project"] == "apollo"
    assert camp["model_name"] == "Gemini Pro"
    assert camp["subagent_count"] == 2
    assert camp["local_cost"] == 5.00
    assert camp["billed_cost"] == 9.50
    assert camp["tokens"] == 35000  # (15k+5k) + (8k+2k) + (4k+1k)
    assert camp["disk_tokens"] == 35000  # 20k + 10k + 5k
    assert camp["total_steps"] == 20  # 10 + 6 + 4

    # Second session: standalone
    solo = top[1]
    assert solo["id"] == "solo"
    assert solo["title"] == "Solo Task"
    assert solo["project"] == "artemis"
    assert solo["subagent_count"] == 0
    assert solo["local_cost"] == 2.00
    assert solo["billed_cost"] == 2.00
    assert solo["tokens"] == 8000
    assert solo["disk_tokens"] == 8000
    assert solo["total_steps"] == 5

    # Filter to apollo
    res_apollo = query_cost_by_project(conn, project="apollo")
    assert len(res_apollo["top_sessions"]) == 1
    assert res_apollo["top_sessions"][0]["id"] == "camp-root"
    assert res_apollo["top_sessions"][0]["subagent_count"] == 2
    assert res_apollo["top_sessions"][0]["billed_cost"] == 9.50

    conn.close()


def test_query_cost_by_project_campaign_fallback_max_created_at(tmp_path):
    """
    Verifies that when a root conversation's created_at is NULL or missing,
    query_cost_by_project falls back to MAX(created_at) across the campaign.
    """
    db_file = tmp_path / "test_campaign_fallback_date.db"
    init_db(db_file)
    conn = get_db_connection(db_file)

    conn.execute("""
        INSERT INTO conversations (
            id, root_id, parent_id, title, project, model_name, created_at,
            total_steps, total_tokens, billed_cost, billed_input_tokens, billed_output_tokens
        ) VALUES 
        ('root-no-date', NULL, NULL, 'Root No Date', 'apollo', 'Gemini Pro', NULL,
         5, 5000, 1.00, 4000, 1000),
        ('sub-dated', 'root-no-date', 'root-no-date', 'Sub Dated', 'apollo', 'Gemini Flash', '2026-10-20T15:30:00Z',
         3, 3000, 0.50, 2000, 1000)
    """)
    conn.commit()

    res = query_cost_by_project(conn)
    conn.close()

    assert len(res["top_sessions"]) == 1
    top = res["top_sessions"][0]
    assert top["id"] == "root-no-date"
    assert top["created_at"] != "--"
    assert "2026-10-20" in top["created_at"]
    assert top["subagent_count"] == 1
    assert top["billed_cost"] == 1.50


def test_query_cost_by_project_all_zero_cost_and_tokens(tmp_path):
    """
    Verifies query_cost_by_project handles swarms where all subagents and root have $0.0 cost
    and 0 tokens without division by zero.
    """
    db_file = tmp_path / "test_campaign_zero.db"
    init_db(db_file)
    conn = get_db_connection(db_file)

    conn.execute("""
        INSERT INTO conversations (
            id, root_id, parent_id, title, project, model_name, created_at,
            total_steps, total_tokens, billed_cost, billed_input_tokens, billed_output_tokens
        ) VALUES 
        ('zero-root', NULL, NULL, 'Zero Root', 'beta', 'Gemini Pro', '2026-10-20T10:00:00Z',
         0, 0, 0.0, 0, 0),
        ('zero-sub', 'zero-root', 'zero-root', 'Zero Sub', 'beta', 'Gemini Flash', '2026-10-20T10:01:00Z',
         0, 0, 0.0, 0, 0)
    """)
    conn.commit()

    res = query_cost_by_project(conn)
    conn.close()

    assert len(res["top_sessions"]) == 1
    top = res["top_sessions"][0]
    assert top["id"] == "zero-root"
    assert top["billed_cost"] == 0.0
    assert top["local_cost"] == 0.0
    assert top["tokens"] == 0
    assert top["subagent_count"] == 1


def test_model_family_and_legacy_classification():
    from context_monitor.pricing import get_model_family, is_legacy_model

    assert get_model_family("Gemini 4 Hydrogen (High)") == "Gemini 4 Hydrogen"
    assert get_model_family("Gemini 4 Hydrogen (Medium)") == "Gemini 4 Hydrogen"
    assert get_model_family("Gemini 4 Neon (High)") == "Gemini 4 Neon"
    assert get_model_family("Gemini 3.8 Flash (Tiered)") == "Gemini 3.8 Flash"
    assert get_model_family("Orchestrator (Carbon)") == "Gemini 4 Carbon"
    assert get_model_family("Orchestrator (Neon)") == "Gemini 4 Neon"
    assert get_model_family("gemini-pro-orchestrator-neon") == "Gemini 4 Neon"
    assert get_model_family("Orchestrator (Argon)") == "Gemini 4 Argon"
    assert get_model_family("Gemini 4 Hydrogen (Orchestrator)") == "Gemini 4 Hydrogen"
    assert get_model_family("Gemini 3.1 Pro (High)") == "Gemini 3.1 Pro"

    assert is_legacy_model("Gemini 4 Hydrogen (High)") is False
    assert is_legacy_model("Gemini 4 Neon (High)") is False
    assert is_legacy_model("Gemini 4 Carbon (Medium)") is False
    assert is_legacy_model("Orchestrator (Neon)") is False
    assert is_legacy_model("Orchestrator (Argon)") is False
    assert is_legacy_model("Gemini 4 Hydrogen (Orchestrator)") is False
    assert is_legacy_model("Gemini 3.8 Flash (High)") is False
    assert is_legacy_model("Gemini Flash") is False
    assert is_legacy_model("Gemini 3.1 Pro (High)") is True
    assert is_legacy_model("Gemini 3.6 Flash (High)") is True
    assert is_legacy_model("Gemini 3.7 Flash") is True
    assert is_legacy_model("Gemini 2.5 Pro") is True
    assert is_legacy_model("Gemini Pro") is True


def test_query_summary_data_includes_model_metadata(tmp_path):
    db_file = tmp_path / "test_model_meta.db"
    init_db(db_file)
    conn = get_db_connection(db_file)
    conn.execute(
        "INSERT INTO conversations (id, title, project, model_name, created_at) "
        "VALUES ('c1', 'T1', 'p1', 'Gemini 4 Hydrogen (High)', '2026-11-01T10:00:00Z')"
    )
    conn.execute(
        "INSERT INTO steps (conversation_id, step_index, model_name, billed_input_tokens, billed_output_tokens) "
        "VALUES ('c1', 0, 'Gemini 4 Hydrogen (High)', 1000, 500)"
    )
    conn.execute(
        "INSERT INTO steps (conversation_id, step_index, model_name, billed_input_tokens, billed_output_tokens) "
        "VALUES ('c1', 1, 'Gemini 3.1 Pro (High)', 200, 100)"
    )
    conn.commit()

    summary = query_summary_data(conn)
    conn.close()

    by_name = {m["model_name"]: m for m in summary["models"]}
    assert by_name["Gemini 4 Hydrogen (High)"]["model_family"] == "Gemini 4 Hydrogen"
    assert by_name["Gemini 4 Hydrogen (High)"]["is_legacy"] is False
    assert by_name["Gemini 3.1 Pro (High)"]["model_family"] == "Gemini 3.1 Pro"
    assert by_name["Gemini 3.1 Pro (High)"]["is_legacy"] is True


