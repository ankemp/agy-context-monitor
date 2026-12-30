import sqlite3
import json
from datetime import datetime, timezone

import pytest

from context_monitor.db import get_db_connection, init_db
from context_monitor.dashboard import api_routes
from context_monitor.dashboard.server import get_cached_api_response, _API_CACHE


def test_sqlite_pragmas_configured(tmp_path):
    db_file = tmp_path / "test_pragmas.db"
    init_db(db_file)
    conn = get_db_connection(db_file)
    cur = conn.cursor()

    cache_size = cur.execute("PRAGMA cache_size;").fetchone()[0]
    assert cache_size == -64000

    mmap_size = cur.execute("PRAGMA mmap_size;").fetchone()[0]
    assert mmap_size == 268435456

    temp_store = cur.execute("PRAGMA temp_store;").fetchone()[0]
    # 2 corresponds to MEMORY in SQLite
    assert temp_store == 2
    conn.close()


def test_query_parity_and_correctness(tmp_path):
    db_file = tmp_path / "test_parity.db"
    init_db(db_file)
    conn = get_db_connection(db_file)
    cur = conn.cursor()

    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    # Insert sample conversation
    cur.execute(f"""
        INSERT INTO conversations (id, title, project, model_name, created_at, total_steps, total_tokens, lines_written, lines_edited)
        VALUES ('conv-1', 'Test Conv', 'test-project', 'Gemini Pro', '{today_str}T10:00:00Z', 3, 1500, 50, 20)
    """)

    # Insert sample steps across two distinct hours
    cur.execute(f"""
        INSERT INTO steps (conversation_id, step_index, created_at, source, est_tokens, phase, model_name, category, billed_cost, billed_input_tokens, billed_output_tokens)
        VALUES 
        ('conv-1', 1, '{today_str}T10:15:00Z', 'USER_INPUT', 500, 'discovery', 'Gemini Pro', 'input', 0.001, 0, 0),
        ('conv-1', 2, '{today_str}T10:30:00Z', 'MODEL', 600, 'execution', 'Gemini Pro', 'code', 0.002, 500, 100),
        ('conv-1', 3, '{today_str}T11:05:00Z', 'MODEL', 400, 'execution', 'Gemini Pro', 'code', 0.001, 800, 100)
    """)

    # Insert sample tool executions
    cur.execute("""
        INSERT INTO tool_executions (conversation_id, step_index, tool_name, target_path)
        VALUES
        ('conv-1', 2, 'view_file', '/test/foo.py'),
        ('conv-1', 3, 'run_command', 'echo hi')
    """)
    conn.commit()

    # 1. Test query_summary_data
    summary = api_routes.query_summary_data(conn)
    assert summary["total_convs"] == 1
    assert summary["total_steps"] == 3
    assert summary["total_tokens"] == 1500
    assert summary["total_code_lines"] == 70
    assert summary["saved_reads"] == 1
    assert summary["saved_cmds"] == 1
    assert len(summary["phases"]) == 2
    assert summary["models"][0]["model_name"] == "Gemini Pro"
    assert summary["models"][0]["steps"] == 3
    assert summary["models"][0]["tokens"] == 1500

    # 2. Test query_timeline_data
    timeline = api_routes.query_timeline_data(conn, days=7, tz="UTC")
    assert len(timeline) == 7
    active_days = [d for d in timeline if d["steps"] > 0]
    assert len(active_days) == 1
    assert active_days[0]["steps"] == 3
    assert active_days[0]["tokens"] == 1500
    assert active_days[0]["sessions"] == 1
    assert "test-project" in active_days[0]["projects"]

    # 3. Test query_activity_matrix
    matrix = api_routes.query_activity_matrix(conn, tz="UTC")
    assert matrix["streak"]["total_active_days"] == 1
    total_matrix_steps = sum(sum(row) for row in matrix["hourly_aggregate"])
    assert total_matrix_steps == 3

    conn.close()


def test_pragma_data_version_cache_invalidation(tmp_path):
    db_file = tmp_path / "test_cache.db"
    init_db(db_file)
    conn = get_db_connection(db_file)
    cur = conn.cursor()

    cur.execute("""
        INSERT INTO conversations (id, title, project, model_name, created_at, total_steps, total_tokens)
        VALUES ('c1', 'Title 1', 'proj', 'Gemini Flash', '2026-08-01T12:00:00Z', 1, 100)
    """)
    conn.commit()

    compute_call_count = 0

    def compute_summary():
        nonlocal compute_call_count
        compute_call_count += 1
        return api_routes.query_summary_data(conn)

    # First call: computes
    res1 = get_cached_api_response(conn, "/api/summary", compute_summary)
    assert compute_call_count == 1
    data1 = json.loads(res1.decode("utf-8"))
    assert data1["total_convs"] == 1

    # Second call without DB modification: served from cache
    res2 = get_cached_api_response(conn, "/api/summary", compute_summary)
    assert compute_call_count == 1
    assert res1 == res2

    # Modify database from another connection (simulating ingest.py commit)
    conn2 = get_db_connection(db_file)
    conn2.execute("""
        INSERT INTO conversations (id, title, project, model_name, created_at, total_steps, total_tokens)
        VALUES ('c2', 'Title 2', 'proj', 'Gemini Flash', '2026-08-01T13:00:00Z', 1, 200)
    """)
    conn2.commit()
    conn2.close()

    # Third call: cache is invalidated automatically via PRAGMA data_version!
    res3 = get_cached_api_response(conn, "/api/summary", compute_summary)
    assert compute_call_count == 2
    data3 = json.loads(res3.decode("utf-8"))
    assert data3["total_convs"] == 2

    conn.close()


def test_project_filter_url_sync_and_chip_removal(tmp_path):
    from jinja2 import Environment, FileSystemLoader
    from context_monitor.dashboard.server import DASHBOARD_DIR, export_standalone_html

    # 1. Verify template rendering
    env = Environment(loader=FileSystemLoader(str(DASHBOARD_DIR / "templates")))
    template = env.get_template("index.html")
    html = template.render(IS_STATIC_EXPORT=False)

    assert "costProjectFilterBadge" not in html
    assert "costProjectFilterText" not in html
    assert "Cost by Project" in html
    assert "costProjectSub" in html
    assert 'id="liveSyncBadge"' in html
    assert 'id="syncText"' in html
    assert 'id="liveStatus2"' not in html

    # 2. Verify script.js contents
    with open(DASHBOARD_DIR / "static" / "script.js", "r", encoding="utf-8") as f:
        js = f.read()
    assert "costProjectFilterBadge" not in js
    assert "getProjectFromUrl" in js
    assert "syncProjectToUrl" in js
    assert "popstate" in js

    # 3. Verify static export generation
    out_html = tmp_path / "export.html"
    export_standalone_html(out_html, include_conversations=False, tz="UTC")
    assert out_html.exists()
    content = out_html.read_text(encoding="utf-8")
    assert "costProjectFilterBadge" not in content
    assert "Cost by Project" in content
    assert "getProjectFromUrl" in content


def test_dashboard_compaction_and_modal_metrics(tmp_path):
    from context_monitor.dashboard.server import DASHBOARD_DIR
    from jinja2 import Environment, FileSystemLoader

    db_file = tmp_path / "test_compaction.db"
    init_db(db_file)
    conn = get_db_connection(db_file)
    cur = conn.cursor()

    # Insert root conversation with compaction
    cur.execute("""
        INSERT INTO conversations (
            id, title, project, model_name, created_at, total_steps, total_tokens,
            billed_cost, billed_input_tokens, billed_output_tokens, compaction_count, pruned_tokens
        )
        VALUES ('conv-root', 'Root Campaign', 'my-proj', 'Gemini Pro', '2026-10-07T10:00:00Z', 5, 25000, 0.05, 20000, 5000, 2, 45000)
    """)

    # Insert subagent conversation
    cur.execute("""
        INSERT INTO conversations (
            id, title, project, model_name, created_at, total_steps, total_tokens,
            billed_cost, billed_input_tokens, billed_output_tokens, parent_id, root_id, depth,
            subagent_role, subagent_type, invoking_step_index, compaction_count, pruned_tokens
        )
        VALUES ('conv-child', 'Sub Worker', 'my-proj', 'Gemini Flash', '2026-10-07T10:05:00Z', 3, 10000, 0.01, 8000, 2000, 'conv-root', 'conv-root', 1, 'Coder', 'self', 2, 1, 15000)
    """)

    # Insert sample steps
    cur.execute("""
        INSERT INTO steps (conversation_id, step_index, created_at, source, est_tokens, phase, model_name, category, billed_cost)
        VALUES
        ('conv-root', 1, '2026-10-07T10:01:00Z', 'USER_INPUT', 500, 'discovery', 'Gemini Pro', 'input', 0.001),
        ('conv-root', 2, '2026-10-07T10:02:00Z', 'SYSTEM', 20000, 'execution', 'Gemini Pro', 'System: Ephemeral Injections', 0.04),
        ('conv-root', 3, '2026-10-07T10:03:00Z', 'SYSTEM', 500, 'reasoning', 'Gemini Pro', 'System: Checkpoint', 0.001)
    """)
    conn.commit()

    # 1. Verify query_conversations_list returns compaction fields and fleet rollups
    convs = api_routes.query_conversations_list(conn, tz="UTC", view_mode="hierarchy")
    assert len(convs) == 1
    root = convs[0]
    assert root["id"] == "conv-root"
    assert root["compaction_count"] == 2
    assert root["pruned_tokens"] == 45000
    assert root["fleet_compaction_count"] == 3  # 2 root + 1 child
    assert root["fleet_pruned_tokens"] == 60000  # 45k root + 15k child
    assert len(root["subagents"]) == 1
    assert root["subagents"][0]["compaction_count"] == 1
    assert root["subagents"][0]["pruned_tokens"] == 15000

    # 2. Verify query_session_details returns tokens, total_steps, and compaction metadata
    details = api_routes.query_session_details(conn, "conv-root", tz="UTC")
    assert details is not None
    assert details["conversation"]["tokens"] == 25000
    assert details["conversation"]["total_steps"] == 5
    assert details["conversation"]["compaction_count"] == 2
    assert details["conversation"]["pruned_tokens"] == 45000
    assert details["compaction"]["has_compaction"] is True
    assert details["compaction"]["count"] == 2
    assert details["compaction"]["pruned_tokens"] == 45000

    # 3. Verify index.html template has modalCompactionBanner and modalCompactionCard
    env = Environment(loader=FileSystemLoader(str(DASHBOARD_DIR / "templates")))
    template = env.get_template("index.html")
    html_rendered = template.render(IS_STATIC_EXPORT=False)
    assert 'id="modalCompactionBanner"' in html_rendered
    assert 'id="modalCompactionCard"' in html_rendered
    assert 'id="modalCompactionScore"' in html_rendered

    # 4. Verify script.js handles modalTokens, modalSteps, and compaction
    with open(DASHBOARD_DIR / "static" / "script.js", "r", encoding="utf-8") as f:
        js_code = f.read()
    assert "modalTokensEl" in js_code
    assert "modalStepsEl" in js_code
    assert "modalCompactionBanner" in js_code
    assert "modalCompactionScore" in js_code

    conn.close()


def test_cache_invalidation_across_separate_request_connections(tmp_path):
    db_file = tmp_path / "test_multi_conn.db"
    init_db(db_file)

    conn_w1 = get_db_connection(db_file)
    conn_w1.execute(
        "INSERT INTO conversations (id, title, created_at, total_steps, total_tokens) VALUES ('c1', 'T1', '2026-08-01T12:00:00Z', 1, 100)"
    )
    conn_w1.commit()
    conn_w1.close()

    call_count = 0

    def compute(c):
        nonlocal call_count
        call_count += 1
        return api_routes.query_summary_data(c)

    # Request 1: Fresh connection
    conn_r1 = get_db_connection(db_file)
    res1 = get_cached_api_response(conn_r1, "/api/summary", lambda: compute(conn_r1))
    conn_r1.close()
    data1 = json.loads(res1.decode("utf-8"))
    assert data1["total_convs"] == 1
    assert call_count == 1

    # Request 1.5: Another fresh connection WITHOUT external write -> must hit cache!
    conn_r1b = get_db_connection(db_file)
    res1b = get_cached_api_response(conn_r1b, "/api/summary", lambda: compute(conn_r1b))
    conn_r1b.close()
    assert res1b == res1
    assert call_count == 1, (
        "Fresh connection without DB writes must be served from cache!"
    )

    # External write (e.g. ingest.py)
    conn_w2 = get_db_connection(db_file)
    conn_w2.execute(
        "INSERT INTO conversations (id, title, created_at, total_steps, total_tokens) VALUES ('c2', 'T2', '2026-08-01T13:00:00Z', 1, 200)"
    )
    conn_w2.commit()
    conn_w2.close()

    # Request 2: Another fresh connection (simulating HTTP request) -> must invalidate and recompute!
    conn_r2 = get_db_connection(db_file)
    res2 = get_cached_api_response(conn_r2, "/api/summary", lambda: compute(conn_r2))
    conn_r2.close()
    data2 = json.loads(res2.decode("utf-8"))
    assert data2["total_convs"] == 2
    assert call_count == 2, (
        "Fresh connection after DB write must invalidate cache and recompute!"
    )


def test_broadcast_sse_clears_api_cache(tmp_path):
    from context_monitor.dashboard.sse_stream import broadcast_sse

    db_file = tmp_path / "test_sse_cache.db"
    init_db(db_file)
    conn = get_db_connection(db_file)

    res = get_cached_api_response(conn, "/api/summary", lambda: {"total_convs": 42})
    assert b"42" in res
    assert "/api/summary" in _API_CACHE

    broadcast_sse("db_update", {"timestamp": "2026-10-14T00:00:00Z"})
    assert "/api/summary" not in _API_CACHE
    conn.close()


def test_clear_api_cache_directly(tmp_path):
    from context_monitor.dashboard.server import clear_api_cache

    db_file = tmp_path / "test_clear_cache.db"
    init_db(db_file)
    conn = get_db_connection(db_file)

    res = get_cached_api_response(conn, "/api/test", lambda: {"status": "ok"})
    assert b"ok" in res
    assert "/api/test" in _API_CACHE

    clear_api_cache()
    assert len(_API_CACHE) == 0
    conn.close()


def test_multithreaded_cache_access(tmp_path):
    import concurrent.futures

    db_file = tmp_path / "test_threaded_cache.db"
    init_db(db_file)

    def worker(i):
        conn = get_db_connection(db_file)
        res = get_cached_api_response(
            conn, "/api/summary", lambda: api_routes.query_summary_data(conn)
        )
        conn.close()
        return json.loads(res.decode("utf-8"))

    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as executor:
        futures = [executor.submit(worker, i) for i in range(10)]
        for f in concurrent.futures.as_completed(futures):
            res = f.result()
            assert res["total_convs"] == 0

    # Write from another connection
    conn_w = get_db_connection(db_file)
    conn_w.execute(
        "INSERT INTO conversations (id, title, created_at, total_steps, total_tokens) VALUES ('c1', 'T1', '2026-08-01T12:00:00Z', 1, 100)"
    )
    conn_w.commit()
    conn_w.close()

    # Re-query across threads
    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as executor:
        futures = [executor.submit(worker, i) for i in range(10)]
        for f in concurrent.futures.as_completed(futures):
            res = f.result()
            assert res["total_convs"] == 1


def test_cache_with_in_memory_db():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE t (x int);")

    count = 0

    def compute():
        nonlocal count
        count += 1
        return {"count": count}

    res1 = get_cached_api_response(conn, "/api/mem", compute)
    assert count == 1

    res2 = get_cached_api_response(conn, "/api/mem", compute)
    assert count == 1
    assert res1 == res2

    # In-memory database modification must invalidate cache
    conn.execute("INSERT INTO t VALUES (42);")
    conn.commit()
    res3 = get_cached_api_response(conn, "/api/mem", compute)
    assert count == 2
    assert res3 != res2

    # In-memory schema change must also invalidate cache
    conn.execute("CREATE TABLE t2 (y text);")
    conn.commit()
    res4 = get_cached_api_response(conn, "/api/mem", compute)
    assert count == 3
    assert res4 != res3

    conn.close()


def test_db_change_watcher_string_path_and_lifecycle(tmp_path):
    from context_monitor.dashboard.sse_stream import (
        DbChangeWatcher,
        register_change_callback,
        unregister_change_callback,
    )
    import time

    db_file = tmp_path / "test_watcher.db"
    init_db(db_file)

    # Verify string path does not raise AttributeError
    watcher = DbChangeWatcher(str(db_file), check_interval=0.1)
    triggered = []

    def on_change():
        triggered.append(time.time())

    register_change_callback(on_change)
    try:
        watcher.start()
        time.sleep(0.15)

        # Modify database
        conn = get_db_connection(db_file)
        conn.execute(
            "INSERT INTO conversations (id, title, created_at, total_steps, total_tokens) VALUES ('cw1', 'W', '2026-08-01T12:00:00Z', 1, 10)"
        )
        conn.commit()
        conn.close()

        # Wait for watcher to detect change
        deadline = time.time() + 2.0
        while not triggered and time.time() < deadline:
            time.sleep(0.05)

        assert len(triggered) > 0, (
            "DbChangeWatcher must fire callback when DB file changes"
        )
    finally:
        watcher.stop()
        unregister_change_callback(on_change)


def test_monitor_connection_refreshes_on_file_recreation(tmp_path):
    db_file = tmp_path / "test_recreate.db"
    init_db(db_file)

    conn = get_db_connection(db_file)
    conn.execute(
        "INSERT INTO conversations (id, title, created_at, total_steps, total_tokens) VALUES ('c1', 'T1', '2026-08-01T12:00:00Z', 1, 100)"
    )
    conn.commit()
    conn.close()

    conn_r1 = get_db_connection(db_file)
    res1 = get_cached_api_response(
        conn_r1, "/api/summary", lambda: api_routes.query_summary_data(conn_r1)
    )
    conn_r1.close()
    assert json.loads(res1)["total_convs"] == 1

    # Remove file and recreate at exact same path
    db_file.unlink()
    init_db(db_file)
    conn_w = get_db_connection(db_file)
    conn_w.execute(
        "INSERT INTO conversations (id, title, created_at, total_steps, total_tokens) VALUES ('c2', 'T2', '2026-08-01T13:00:00Z', 1, 200)"
    )
    conn_w.execute(
        "INSERT INTO conversations (id, title, created_at, total_steps, total_tokens) VALUES ('c3', 'T3', '2026-08-01T14:00:00Z', 1, 300)"
    )
    conn_w.commit()
    conn_w.close()

    # Re-querying must detect the replaced inode, refresh monitor, and return fresh count
    conn_r2 = get_db_connection(db_file)
    res2 = get_cached_api_response(
        conn_r2, "/api/summary", lambda: api_routes.query_summary_data(conn_r2)
    )
    conn_r2.close()
    assert json.loads(res2)["total_convs"] == 2


def test_concurrent_multi_db_cache_isolation(tmp_path):
    db1 = tmp_path / "iso1.db"
    db2 = tmp_path / "iso2.db"
    init_db(db1)
    init_db(db2)

    c1 = get_db_connection(db1)
    c2 = get_db_connection(db2)

    def slow_compute_db1():
        # While computing DB1, query DB2
        res_db2 = get_cached_api_response(c2, "/api/iso", lambda: {"db": "db2"})
        assert json.loads(res_db2)["db"] == "db2"
        return {"db": "db1"}

    res_db1 = get_cached_api_response(c1, "/api/iso", slow_compute_db1)
    assert json.loads(res_db1)["db"] == "db1"

    # Query DB2 again — must NOT return DB1's payload
    res_db2_again = get_cached_api_response(c2, "/api/iso", lambda: {"db": "db2_fresh"})
    assert json.loads(res_db2_again)["db"] != "db1", (
        "DB2 must not receive DB1's response"
    )

    c1.close()
    c2.close()


def test_hourly_step_rollups_and_indexes(tmp_path):
    from context_monitor.db import refresh_conversation_rollups, ensure_rollups_synced

    db_file = tmp_path / "test_rollups.db"
    init_db(db_file)
    conn = get_db_connection(db_file)
    cur = conn.cursor()

    # 1. Verify table and indexes exist
    tables = [r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
    assert "hourly_step_rollups" in tables

    indexes = [r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()]
    assert "idx_steps_model_billed" in indexes
    assert "idx_steps_created_cost" in indexes
    assert "idx_rollups_conv" in indexes

    # 2. Insert sample steps across hours
    cur.execute("""
        INSERT INTO conversations (id, title, model_name, created_at, total_steps, total_tokens)
        VALUES ('c1', 'Rollup Conv', 'Gemini Pro', '2026-10-18T10:00:00Z', 3, 1500)
    """)
    cur.execute("""
        INSERT INTO steps (conversation_id, step_index, created_at, model_name, est_tokens, billed_cost, billed_input_tokens, billed_output_tokens)
        VALUES
        ('c1', 1, '2026-10-18T10:15:00Z', 'Gemini Pro', 500, 0.001, 100, 50),
        ('c1', 2, '2026-10-18T10:45:00Z', 'Gemini Pro', 400, 0.002, 200, 100),
        ('c1', 3, '2026-10-18T11:10:00Z', 'Gemini Pro', 600, 0.003, 300, 150)
    """)
    conn.commit()

    # 3. Test refresh_conversation_rollups
    refresh_conversation_rollups(conn, "c1")
    rows = cur.execute("SELECT hour_key, step_count, est_tokens, billed_tokens, billed_cost FROM hourly_step_rollups WHERE conversation_id = 'c1' ORDER BY hour_key ASC").fetchall()
    assert len(rows) == 2
    assert rows[0]["hour_key"] == "2026-10-18T10"
    assert rows[0]["step_count"] == 2
    assert rows[0]["est_tokens"] == 900
    assert rows[0]["billed_tokens"] == 450
    assert abs(rows[0]["billed_cost"] - 0.003) < 1e-6

    assert rows[1]["hour_key"] == "2026-10-18T11"
    assert rows[1]["step_count"] == 1
    assert rows[1]["est_tokens"] == 600
    assert rows[1]["billed_tokens"] == 450
    assert abs(rows[1]["billed_cost"] - 0.003) < 1e-6

    # 4. Insert steps directly into steps table (simulating direct insert in tests)
    cur.execute("""
        INSERT INTO steps (conversation_id, step_index, created_at, model_name, est_tokens, billed_cost, billed_input_tokens, billed_output_tokens)
        VALUES ('c1', 4, '2026-10-18T12:00:00Z', 'Gemini Pro', 300, 0.001, 50, 50)
    """)
    conn.commit()

    # Rollups should be out of date
    rollup_cnt = cur.execute("SELECT COALESCE(SUM(step_count), 0) FROM hourly_step_rollups").fetchone()[0]
    step_cnt = cur.execute("SELECT COUNT(*) FROM steps WHERE created_at IS NOT NULL AND created_at != ''").fetchone()[0]
    assert rollup_cnt == 3
    assert step_cnt == 4

    # ensure_rollups_synced brings it back into sync and commits
    ensure_rollups_synced(conn)
    conn.close()

    # Verify a new connection sees the synced rollups (not rolled back on close)
    conn2 = get_db_connection(db_file)
    rollup_cnt2 = conn2.execute("SELECT COALESCE(SUM(step_count), 0) FROM hourly_step_rollups").fetchone()[0]
    assert rollup_cnt2 == 4
    conn2.close()


def test_legacy_tools_blocks_cleanup(tmp_path):
    db_file = tmp_path / "test_cleanup.db"
    init_db(db_file)
    conn = get_db_connection(db_file)

    # Insert fake legacy tools block
    conn.execute("""
        INSERT INTO conversations (id, title) VALUES ('conv-legacy', 'Legacy Conv')
    """)
    conn.execute("""
        INSERT INTO transcript_blocks (conversation_id, step_index, block_type, content, block_hash)
        VALUES ('conv-legacy', 0, 'tools', '{"some": "schema"}', 'hash-123')
    """)
    conn.commit()

    cnt = conn.execute("SELECT COUNT(*) FROM transcript_blocks WHERE block_type = 'tools'").fetchone()[0]
    assert cnt == 1

    # Running init_db must clean up legacy tools blocks
    init_db(conn)
    cnt_after = conn.execute("SELECT COUNT(*) FROM transcript_blocks WHERE block_type = 'tools'").fetchone()[0]
    assert cnt_after == 0

    conn.close()


def test_rollup_query_plans_and_calibrate_capacity(tmp_path):
    from context_monitor.quota import calibrate_capacity, get_hourly_activity_profile
    from context_monitor.dashboard import api_routes

    db_file = tmp_path / "test_rollup_queries.db"
    init_db(db_file)
    conn = get_db_connection(db_file)
    cur = conn.cursor()

    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    # 1. Insert conversations and steps
    cur.execute(f"""
        INSERT INTO conversations (id, title, project, model_name, created_at, total_steps, total_tokens)
        VALUES ('conv-1', 'Conv 1', 'project-a', 'Gemini Pro', '{today_str}T10:00:00Z', 2, 1000)
    """)
    cur.execute(f"""
        INSERT INTO steps (conversation_id, step_index, created_at, model_name, est_tokens, billed_cost, billed_input_tokens, billed_output_tokens)
        VALUES 
        ('conv-1', 1, '{today_str}T10:15:00Z', 'Gemini Pro', 400, 0.05, 200, 100),
        ('conv-1', 2, '{today_str}T10:45:00Z', 'Gemini Pro', 600, 0.07, 400, 150)
    """)
    conn.commit()

    # 2. Test calibrate_capacity with GROUP BY model_name
    # Verify EXPLAIN QUERY PLAN uses idx_steps_created_cost
    eqp = cur.execute(
        "EXPLAIN QUERY PLAN SELECT model_name, SUM(billed_cost) FROM steps INDEXED BY idx_steps_created_cost WHERE created_at >= ? GROUP BY model_name",
        (f"{today_str}T00:00:00",)
    ).fetchall()
    eqp_str = " ".join([str(tuple(r)) for r in eqp])
    assert "idx_steps_created_cost" in eqp_str, f"Query plan did not use idx_steps_created_cost: {eqp_str}"

    # Verify calibrate_capacity works with GROUP BY model_name
    # (used_fraction = 1 - 0.90 = 0.10, cost = 0.12, 0.12 / 0.10 = 1.20 -> clamped to min bounds for gemini-weekly: 350.0)
    calibrated = calibrate_capacity(
        conn=conn,
        bucket_id="gemini-weekly",
        remaining_fraction=0.90,
        reset_time="2026-10-21T02:00:00Z",
        fallback_capacity=672.0,
    )
    assert calibrated >= 350.0

    # 3. Test query_timeline_data and query_activity_matrix auto-sync and query hourly_step_rollups
    executed_queries: list[tuple[str, tuple]] = []

    class SpyCursor:
        def __init__(self, r):
            self._r = r

        def execute(self, s, p=()):
            executed_queries.append((s, p))
            return self._r.execute(s, p)

        def fetchall(self):
            return self._r.fetchall()

        def fetchone(self):
            return self._r.fetchone()

        def __getattr__(self, n):
            return getattr(self._r, n)

    class SpyConn:
        def __init__(self, r):
            self._r = r

        def cursor(self):
            return SpyCursor(self._r.cursor())

        def execute(self, s, p=()):
            executed_queries.append((s, p))
            return self._r.execute(s, p)

        def __getattr__(self, n):
            return getattr(self._r, n)

    spy = SpyConn(conn)
    timeline = api_routes.query_timeline_data(spy, days=7, tz="UTC")
    assert any(d["steps"] == 2 for d in timeline)
    assert any("FROM hourly_step_rollups" in s for s, _ in executed_queries)

    # Verify query plan for bounded timeline query uses index
    tl_sql, tl_params = next((s, p) for s, p in executed_queries if "FROM hourly_step_rollups" in s and "hour_key >= ?" in s)
    tl_plan = cur.execute(f"EXPLAIN QUERY PLAN {tl_sql}", tl_params).fetchall()
    assert any("SEARCH" in r["detail"] and "hourly_step_rollups" in r["detail"] for r in tl_plan)

    executed_queries.clear()
    matrix = api_routes.query_activity_matrix(spy, tz="UTC")
    total_steps = sum(sum(r) for r in matrix["hourly_aggregate"])
    assert total_steps == 2
    assert any("FROM hourly_step_rollups" in s for s, _ in executed_queries)

    # 4. Test get_hourly_activity_profile reads from rollups
    executed_queries.clear()
    profile = get_hourly_activity_profile(spy, force_refresh=True)
    assert profile["total_steps"] == 2
    assert any("FROM hourly_step_rollups" in s for s, _ in executed_queries)

    # 5. Test fallback when hourly_step_rollups table is dropped (verifies sqlite3.OperationalError handling & no NameError)
    conn.execute("DROP TABLE hourly_step_rollups")
    conn.commit()

    matrix_fallback = api_routes.query_activity_matrix(conn, tz="UTC")
    total_steps_fallback = sum(sum(r) for r in matrix_fallback["hourly_aggregate"])
    assert total_steps_fallback == 2

    timeline_fallback = api_routes.query_timeline_data(conn, days=7, tz="UTC")
    assert any(d["steps"] == 2 for d in timeline_fallback)

    profile_fallback = get_hourly_activity_profile(conn, force_refresh=True)
    assert profile_fallback["total_steps"] == 2

    conn.close()


def test_single_flight_api_cache(tmp_path):
    import time
    import threading
    from concurrent.futures import ThreadPoolExecutor

    db_file = tmp_path / "test_single_flight.db"
    init_db(db_file)
    conn = get_db_connection(db_file)

    call_count = 0
    lock = threading.Lock()

    def slow_compute():
        nonlocal call_count
        with lock:
            call_count += 1
        time.sleep(0.05)
        return {"result": 42}

    # Launch 8 concurrent threads requesting the exact same cache_key simultaneously
    def worker(worker_id):
        c = get_db_connection(db_file)
        try:
            res = get_cached_api_response(c, "/api/heavy-endpoint", slow_compute)
            data = json.loads(res.decode("utf-8"))
            assert data["result"] == 42
        finally:
            c.close()

    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(worker, i) for i in range(8)]
        for f in futures:
            f.result()

    # With single-flight coalescing, slow_compute must be invoked exactly ONCE
    assert call_count == 1, f"Expected single-flight compute_fn to be called 1 time, but called {call_count} times"

    conn.close()


def test_server_transparent_gzip(tmp_path):
    import io
    import gzip
    from context_monitor.dashboard.server import DashboardHTTPHandler

    db_file = tmp_path / "test_gzip.db"
    init_db(db_file)

    # Subclass handler to capture response without running a real socket server
    class DummyHandler(DashboardHTTPHandler):
        def __init__(self, request_headers):
            self.headers = request_headers
            self.wfile = io.BytesIO()
            self._headers_sent = {}
            self.status_code = None

        def send_response(self, code, message=None):
            self.status_code = code

        def send_header(self, keyword, value):
            self._headers_sent[keyword.lower()] = value

        def end_headers(self):
            pass

    # 1. Payload >= 1024 bytes with Accept-Encoding: gzip -> must compress
    large_payload = b'{"data": "' + (b'x' * 2000) + b'"}'
    handler_gzip = DummyHandler({"Accept-Encoding": "gzip, deflate, br"})
    handler_gzip._send_bytes(large_payload, "application/json")

    assert handler_gzip.status_code == 200
    assert handler_gzip._headers_sent.get("content-encoding") == "gzip"
    compressed_bytes = handler_gzip.wfile.getvalue()
    assert len(compressed_bytes) < len(large_payload)
    decompressed = gzip.decompress(compressed_bytes)
    assert decompressed == large_payload

    # 2. Payload >= 1024 bytes without Accept-Encoding: gzip -> no compression
    handler_nogzip = DummyHandler({})
    handler_nogzip._send_bytes(large_payload, "application/json")
    assert handler_nogzip.status_code == 200
    assert "content-encoding" not in handler_nogzip._headers_sent
    assert handler_nogzip.wfile.getvalue() == large_payload

    # 3. Payload < 1024 bytes even with Accept-Encoding: gzip -> no compression
    small_payload = b'{"status": "ok"}'
    handler_small = DummyHandler({"Accept-Encoding": "gzip"})
    handler_small._send_bytes(small_payload, "application/json")
    assert "content-encoding" not in handler_small._headers_sent
    assert handler_small.wfile.getvalue() == small_payload


def test_quota_write_suppression_and_ls_cache(tmp_path):
    from context_monitor.quota import sync_and_get_quota_state

    db_file = tmp_path / "test_suppression.db"
    init_db(db_file)
    conn = get_db_connection(db_file)
    observer = get_db_connection(db_file)

    fake_raw = {
        "groups": [
            {
                "displayName": "Gemini Models",
                "buckets": [
                    {
                        "bucketId": "gemini-weekly",
                        "window": "weekly",
                        "remainingFraction": 0.85,
                        "resetTime": "2026-10-25T02:00:00Z",
                    }
                ],
            }
        ]
    }

    # First fetch: empty DB -> must write into DB
    q1 = sync_and_get_quota_state(conn=conn, force_refresh=True, ls_fetcher=lambda: fake_raw)
    assert len(q1) >= 1
    tc1 = conn.total_changes
    dv1 = observer.execute("PRAGMA data_version;").fetchone()[0]

    # Second fetch with identical values and force_refresh=True: must suppress write!
    q2 = sync_and_get_quota_state(conn=conn, force_refresh=True, ls_fetcher=lambda: fake_raw)
    assert len(q2) >= 1
    tc2 = conn.total_changes
    dv2 = observer.execute("PRAGMA data_version;").fetchone()[0]
    # Data version must NOT change because write was suppressed
    assert tc1 == tc2, "Expected conn.total_changes to remain unchanged on identical quota state"
    assert dv1 == dv2, "Expected PRAGMA data_version to remain unchanged on identical quota state"

    # Third fetch with changed remaining_fraction: must write into DB
    fake_changed = {
        "groups": [
            {
                "displayName": "Gemini Models",
                "buckets": [
                    {
                        "bucketId": "gemini-weekly",
                        "window": "weekly",
                        "remainingFraction": 0.80,  # Changed!
                        "resetTime": "2026-10-25T02:00:00Z",
                    }
                ],
            }
        ]
    }
    q3 = sync_and_get_quota_state(conn=conn, force_refresh=True, ls_fetcher=lambda: fake_changed)
    assert len(q3) >= 1
    tc3 = conn.total_changes
    dv3 = observer.execute("PRAGMA data_version;").fetchone()[0]
    assert tc3 > tc2, "Expected conn.total_changes to increase when quota state changed"
    assert dv3 > dv2, "Expected PRAGMA data_version to change when quota state changed"

    observer.close()
    conn.close()


def test_cycle_mode_uses_hourly_step_rollups_and_fallback(tmp_path):
    from datetime import datetime, timezone, timedelta
    from context_monitor.dashboard import api_routes
    from context_monitor.db import upsert_quota_state, refresh_conversation_rollups

    db_file = tmp_path / "test_cycle_rollups.db"
    init_db(db_file)
    conn = get_db_connection(db_file)

    now_utc = datetime.now(timezone.utc).replace(microsecond=0)
    reset_utc = now_utc + timedelta(days=3)
    start_utc = reset_utc - timedelta(days=7)

    upsert_quota_state(
        conn,
        [
            {
                "bucket_id": "gemini-weekly",
                "group_name": "Gemini Models",
                "window": "weekly",
                "remaining_fraction": 0.5,
                "reset_time": reset_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "calibrated_capacity": 672.0,
                "fetched_at": now_utc.isoformat(),
            }
        ],
    )
    conn.execute(
        "INSERT INTO conversations (id, title, model_name, created_at) VALUES ('c1', 'Conv 1', 'Gemini Flash', ?)",
        (now_utc.isoformat(),),
    )
    step_ts = (start_utc + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    conn.execute(
        """
        INSERT INTO steps (
            conversation_id, step_index, phase, category, activity,
            tool_or_source, model_name, est_tokens, detail, created_at,
            billed_cost, billed_input_tokens, billed_output_tokens
        ) VALUES ('c1', 1, 'exec', 'cat', 'act', 't', 'm', 100, '', ?, 0.05, 500, 200)
        """,
        (step_ts,),
    )
    conn.commit()
    refresh_conversation_rollups(conn, "c1")

    executed_queries: list[tuple[str, tuple]] = []

    class SpyCursor:
        def __init__(self, r):
            self._r = r

        def execute(self, s, p=()):
            executed_queries.append((s, p))
            return self._r.execute(s, p)

        def fetchall(self):
            return self._r.fetchall()

        def fetchone(self):
            return self._r.fetchone()

        def __getattr__(self, n):
            return getattr(self._r, n)

    class SpyConn:
        def __init__(self, r):
            self._r = r

        def cursor(self):
            return SpyCursor(self._r.cursor())

        def execute(self, s, p=()):
            executed_queries.append((s, p))
            return self._r.execute(s, p)

        def __getattr__(self, n):
            return getattr(self._r, n)

    spy = SpyConn(conn)
    timeline = api_routes.query_timeline_data(spy, days="cycle", tz="UTC")
    assert len(timeline) > 0

    # 1. Verify hourly_step_rollups was queried with hour_key >= ? and hour_key < ?
    rollup_query = next(
        (s, p) for s, p in executed_queries if "FROM hourly_step_rollups" in s and "hour_key >= ?" in s
    )
    assert "hour_key >= ?" in rollup_query[0]
    assert "hour_key < ?" in rollup_query[0]
    # Check start_hour and end_hour formatting '%Y-%m-%dT%H'
    expected_start_hour = start_utc.strftime("%Y-%m-%dT%H")
    expected_end_hour = reset_utc.strftime("%Y-%m-%dT%H")
    assert expected_start_hour in rollup_query[1]
    assert expected_end_hour in rollup_query[1]

    # 2. Verify fallback to steps on OperationalError
    conn.execute("DROP TABLE hourly_step_rollups")
    conn.commit()
    executed_queries.clear()

    timeline_fb = api_routes.query_timeline_data(spy, days="cycle", tz="UTC")
    assert len(timeline_fb) > 0
    fallback_query = next(
        (s, p) for s, p in executed_queries if "FROM steps" in s and "GROUP BY hour_key" in s
    )
    assert fallback_query is not None

    conn.close()


def test_ensure_rollups_synced_o1_check_and_cache(tmp_path):
    from context_monitor.db import ensure_rollups_synced

    db_file = tmp_path / "test_o1_sync.db"
    init_db(db_file)
    conn = get_db_connection(db_file)

    # Insert a conversation and step
    conn.execute(
        "INSERT INTO conversations (id, title, created_at) VALUES ('c1', 'Conv 1', '2026-10-18T10:00:00Z')"
    )
    conn.execute(
        """
        INSERT INTO steps (conversation_id, step_index, created_at, model_name, est_tokens, billed_cost)
        VALUES ('c1', 1, '2026-10-18T10:15:00Z', 'Gemini Pro', 100, 0.01)
        """
    )
    conn.commit()

    # Rollups table is empty initially (simulate new migration with data in steps)
    conn.execute("DELETE FROM hourly_step_rollups")
    conn.commit()
    assert conn.execute("SELECT COUNT(*) FROM hourly_step_rollups").fetchone()[0] == 0

    # ensure_rollups_synced does the initial build
    ensure_rollups_synced(conn)
    assert conn.execute("SELECT COUNT(*) FROM hourly_step_rollups").fetchone()[0] == 1

    # Call it again without any DB changes: must hit the O(1) cache check without queries to steps
    executed_queries = []

    class SpyCursor:
        def __init__(self, r):
            self._r = r

        def execute(self, s, p=()):
            executed_queries.append(s)
            return self._r.execute(s, p)

        def fetchall(self):
            return self._r.fetchall()

        def fetchone(self):
            return self._r.fetchone()

        def __getattr__(self, n):
            return getattr(self._r, n)

    class SpyConn:
        def __init__(self, r):
            self._r = r

        def cursor(self):
            return SpyCursor(self._r.cursor())

        def execute(self, s, p=()):
            executed_queries.append(s)
            return self._r.execute(s, p)

        def __getattr__(self, n):
            return getattr(self._r, n)

    spy = SpyConn(conn)
    ensure_rollups_synced(spy)

    # Verify no full scan of steps table occurred
    assert not any("FROM steps" in q for q in executed_queries)
    conn.close()

    # Verify a brand new connection also hits the O(1) cache check without scanning steps
    conn2 = get_db_connection(db_file)
    executed_queries.clear()
    spy2 = SpyConn(conn2)
    ensure_rollups_synced(spy2)
    assert not any("FROM steps" in q for q in executed_queries)
    conn2.close()


def test_init_db_user_version_avoids_blocks_scan(tmp_path):
    db_file = tmp_path / "test_user_ver.db"
    init_db(db_file)
    conn = get_db_connection(db_file)

    # Insert a block so transcript_blocks is not empty
    conn.execute("INSERT INTO conversations (id, title) VALUES ('c1', 'Conv 1')")
    conn.execute(
        "INSERT INTO transcript_blocks (conversation_id, step_index, block_type, content, block_hash) "
        "VALUES ('c1', 0, 'user', 'hello', 'hash1')"
    )
    conn.commit()

    # Run init_db to set user_version = 2
    init_db(conn)
    ver = conn.execute("PRAGMA user_version;").fetchone()[0]
    assert ver >= 2

    # Spy on subsequent init_db to verify it skips transcript_blocks scan
    executed_queries = []

    class SpyCursor:
        def __init__(self, r):
            self._r = r

        def execute(self, s, p=()):
            executed_queries.append(s)
            return self._r.execute(s, p)

        def fetchall(self):
            return self._r.fetchall()

        def fetchone(self):
            return self._r.fetchone()

        def __getattr__(self, n):
            return getattr(self._r, n)

    class SpyConn:
        def __init__(self, r):
            self._r = r

        def cursor(self):
            return SpyCursor(self._r.cursor())

        def execute(self, s, p=()):
            executed_queries.append(s)
            return self._r.execute(s, p)

        def __getattr__(self, n):
            return getattr(self._r, n)

    spy = SpyConn(conn)
    init_db(spy)

    # No query should search transcript_blocks for tools
    assert not any("block_type = 'tools'" in q for q in executed_queries)
    conn.close()


def test_clear_api_cache_cleans_inflight_keys(tmp_path):
    import threading
    from context_monitor.dashboard.server import _INFLIGHT_KEYS, _INFLIGHT_LOCK, clear_api_cache

    with _INFLIGHT_LOCK:
        _INFLIGHT_KEYS["dummy:key"] = threading.Lock()
        assert len(_INFLIGHT_KEYS) > 0

    clear_api_cache()

    with _INFLIGHT_LOCK:
        assert len(_INFLIGHT_KEYS) == 0


def test_tool_execution_covering_indexes_and_plans(tmp_path):
    from context_monitor.dashboard.api_routes import (
        query_tools_data,
        query_hot_files_data,
        query_mcp_data,
    )

    db_file = tmp_path / "test_tool_cov.db"
    init_db(db_file)
    conn = get_db_connection(db_file)
    cur = conn.cursor()

    # 1. Verify idx_tool_exec_name_cov, idx_tool_exec_path_cov, and idx_tool_exec_mcp_cov are created in init_db
    indexes = [
        r[0]
        for r in cur.execute(
            "SELECT name FROM sqlite_master WHERE type='index'"
        ).fetchall()
    ]
    assert "idx_tool_exec_name_cov" in indexes
    assert "idx_tool_exec_path_cov" in indexes
    assert "idx_tool_exec_mcp_cov" in indexes

    # 2. Insert sample tool_executions rows including NULL and empty target_paths
    # to test partial covering index boundaries (idx_tool_exec_path_cov and idx_tool_exec_mcp_cov)
    cur.execute(
        "INSERT INTO conversations (id, title, created_at) VALUES ('c1', 'Conv 1', '2026-10-18T10:00:00Z')"
    )
    for i in range(1, 51):
        is_mcp = i % 2 == 0
        server = "filesystem" if is_mcp else None
        tool = "read_file" if is_mcp else "view_file"
        full_tool = f"mcp__{server}__{tool}" if is_mcp else tool
        # Every 5th row has NULL or empty target_path (e.g. non-file tools)
        if i % 5 == 0:
            target_path = None if i % 10 == 0 else ""
        else:
            target_path = f"/src/module_{i % 5}.py"

        cur.execute(
            """
            INSERT INTO tool_executions (
                conversation_id, step_index, tool_name, target_path,
                mcp_server, mcp_tool, is_error
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "c1",
                i,
                full_tool,
                target_path,
                server,
                tool if is_mcp else None,
                1 if (is_mcp and i % 4 == 0) else 0,
            ),
        )
    conn.commit()

    # 3. Spy on queries and verify EXPLAIN QUERY PLAN for query_tools_data, query_hot_files_data, and query_mcp_data
    executed_queries: list[tuple[str, tuple]] = []

    class SpyCursor:
        def __init__(self, r):
            self._r = r

        def execute(self, s, p=()):
            executed_queries.append((s, p))
            return self._r.execute(s, p)

        def fetchall(self):
            return self._r.fetchall()

        def fetchone(self):
            return self._r.fetchone()

        def __getattr__(self, n):
            return getattr(self._r, n)

    class SpyConn:
        def __init__(self, r):
            self._r = r

        def cursor(self):
            return SpyCursor(self._r.cursor())

        def execute(self, s, p=()):
            executed_queries.append((s, p))
            return self._r.execute(s, p)

        def __getattr__(self, n):
            return getattr(self._r, n)

    spy = SpyConn(conn)

    # Test query_tools_data uses idx_tool_exec_name_cov
    executed_queries.clear()
    tools = query_tools_data(spy)
    assert len(tools) > 0
    tools_sql, tools_params = next(
        (s, p) for s, p in executed_queries if "FROM tool_executions" in s and "GROUP BY tool_name" in s
    )
    tools_plan = cur.execute(f"EXPLAIN QUERY PLAN {tools_sql}", tools_params).fetchall()
    tools_plan_str = " ".join(r["detail"] for r in tools_plan)
    assert "idx_tool_exec_name_cov" in tools_plan_str
    assert "COVERING INDEX" in tools_plan_str
    assert any(t["tool_name"] == "view_file" and t["total_calls"] == 25 for t in tools)
    assert any(t["tool_name"] == "mcp__filesystem__read_file" and t["total_calls"] == 25 for t in tools)

    # Test query_hot_files_data uses partial covering index idx_tool_exec_path_cov
    executed_queries.clear()
    hot_files = query_hot_files_data(spy)
    assert len(hot_files) > 0
    hot_sql, hot_params = next(
        (s, p) for s, p in executed_queries if "FROM tool_executions" in s and "GROUP BY target_path" in s
    )
    hot_plan = cur.execute(f"EXPLAIN QUERY PLAN {hot_sql}", hot_params).fetchall()
    hot_plan_str = " ".join(r["detail"] for r in hot_plan)
    assert "idx_tool_exec_path_cov" in hot_plan_str
    assert "COVERING INDEX" in hot_plan_str
    # Verify NULL and empty paths were excluded
    assert not any(hf["path"] == "" or hf["path"] is None for hf in hot_files)
    assert sum(hf["touches"] for hf in hot_files) == 40  # 50 total minus 10 null/empty rows

    # Test query_mcp_data uses idx_tool_exec_mcp_cov
    executed_queries.clear()
    mcp_servers = query_mcp_data(spy)
    assert len(mcp_servers) == 1
    assert mcp_servers[0]["server"] == "filesystem"
    assert mcp_servers[0]["calls"] == 25
    assert len(mcp_servers[0]["tools"]) == 1
    assert mcp_servers[0]["tools"][0]["tool"] == "read_file"

    mcp_server_sql, mcp_server_params = next(
        (s, p) for s, p in executed_queries if "FROM tool_executions" in s and "GROUP BY mcp_server" in s
    )
    mcp_server_plan = cur.execute(f"EXPLAIN QUERY PLAN {mcp_server_sql}", mcp_server_params).fetchall()
    mcp_server_plan_str = " ".join(r["detail"] for r in mcp_server_plan)
    assert "idx_tool_exec_mcp_cov" in mcp_server_plan_str or "idx_tool_exec_server" in mcp_server_plan_str
    assert "COVERING INDEX" in mcp_server_plan_str

    mcp_tool_sql, mcp_tool_params = next(
        (s, p) for s, p in executed_queries if "FROM tool_executions" in s and "GROUP BY mcp_tool" in s
    )
    mcp_tool_plan = cur.execute(f"EXPLAIN QUERY PLAN {mcp_tool_sql}", mcp_tool_params).fetchall()
    mcp_tool_plan_str = " ".join(r["detail"] for r in mcp_tool_plan)
    assert "idx_tool_exec_mcp_cov" in mcp_tool_plan_str
    assert "COVERING INDEX" in mcp_tool_plan_str

    conn.close()


def test_summary_models_query_plan_avoids_temp_btree(tmp_path):
    from context_monitor.dashboard.api_routes import query_summary_data

    db_file = tmp_path / "test_summary_models.db"
    init_db(db_file)
    conn = get_db_connection(db_file)
    cur = conn.cursor()

    cur.execute(
        "INSERT INTO conversations (id, title, created_at, total_steps) VALUES ('c1', 'Conv 1', '2026-10-18T10:00:00Z', 10)"
    )
    # Insert a mix of explicit model names, NULL model_names, and empty strings
    for i in range(10):
        if i < 4:
            model = "Gemini Pro"
        elif i < 7:
            model = "Gemini Flash"
        elif i < 9:
            model = None
        else:
            model = ""
        cur.execute(
            """
            INSERT INTO steps (
                conversation_id, step_index, model_name, billed_input_tokens,
                billed_output_tokens, est_tokens, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, '2026-10-18T10:10:00Z')
            """,
            ("c1", i, model, 100, 50, 150),
        )
    conn.commit()

    executed_queries: list[tuple[str, tuple]] = []

    class SpyCursor:
        def __init__(self, r):
            self._r = r

        def execute(self, s, p=()):
            executed_queries.append((s, p))
            return self._r.execute(s, p)

        def fetchall(self):
            return self._r.fetchall()

        def fetchone(self):
            return self._r.fetchone()

        def __getattr__(self, n):
            return getattr(self._r, n)

    class SpyConn:
        def __init__(self, r):
            self._r = r

        def cursor(self):
            return SpyCursor(self._r.cursor())

        def execute(self, s, p=()):
            executed_queries.append((s, p))
            return self._r.execute(s, p)

        def commit(self):
            return self._r.commit()

        def __enter__(self):
            self._r.__enter__()
            return self

        def __exit__(self, exc_type, exc_val, exc_tb):
            return self._r.__exit__(exc_type, exc_val, exc_tb)

        def __getattr__(self, n):
            return getattr(self._r, n)

    spy = SpyConn(conn)
    summary = query_summary_data(spy)
    assert summary["total_steps"] == 10
    # In Python, NULL and empty strings coalesce into 'Gemini Flash'
    assert len(summary["models"]) == 2
    pro_model = next((m for m in summary["models"] if m["model_name"] == "Gemini Pro"), None)
    flash_model = next((m for m in summary["models"] if m["model_name"] == "Gemini Flash"), None)
    assert pro_model is not None and pro_model["steps"] == 4
    assert flash_model is not None and flash_model["steps"] == 6

    model_query, model_params = next(
        (s, p) for s, p in executed_queries if "SELECT model_name as mname" in s and "GROUP BY model_name" in s
    )
    plan_rows = cur.execute(f"EXPLAIN QUERY PLAN {model_query}", model_params).fetchall()
    plan_details = [r["detail"] for r in plan_rows]
    plan_str = " ".join(plan_details)

    assert "SCAN steps USING COVERING INDEX idx_steps_model_billed" in plan_str
    assert not any("USE TEMP B-TREE FOR GROUP BY" in d for d in plan_details)

    conn.close()


def test_cycle_timeline_boundary_hour_bounded_seek(tmp_path):
    from datetime import datetime, timezone, timedelta
    from context_monitor.dashboard import api_routes
    from context_monitor.db import upsert_quota_state, refresh_conversation_rollups

    db_file = tmp_path / "test_boundary_seek.db"
    init_db(db_file)
    conn = get_db_connection(db_file)
    cur = conn.cursor()

    now_utc = datetime.now(timezone.utc).replace(microsecond=0)
    reset_utc = (now_utc + timedelta(days=3)).replace(minute=35, second=42)
    start_utc = reset_utc - timedelta(days=7)

    upsert_quota_state(
        conn,
        [
            {
                "bucket_id": "gemini-weekly",
                "group_name": "Gemini Models",
                "window": "weekly",
                "remaining_fraction": 0.6,
                "reset_time": reset_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "calibrated_capacity": 672.0,
                "fetched_at": now_utc.isoformat(),
            }
        ],
    )
    conn.execute(
        "INSERT INTO conversations (id, title, model_name, created_at) VALUES ('c1', 'Conv 1', 'Gemini Flash', ?)",
        (now_utc.isoformat(),),
    )
    step_ts_before = (start_utc - timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
    step_ts_after = (start_utc + timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")

    cur.execute(
        """
        INSERT INTO steps (
            conversation_id, step_index, phase, category, activity,
            tool_or_source, model_name, est_tokens, detail, created_at,
            billed_cost, billed_input_tokens, billed_output_tokens
        ) VALUES 
        ('c1', 1, 'exec', 'cat', 'act', 't', 'm', 100, '', ?, 0.01, 100, 50),
        ('c1', 2, 'exec', 'cat', 'act', 't', 'm', 200, '', ?, 0.02, 200, 100)
        """,
        (step_ts_before, step_ts_after),
    )
    conn.commit()
    refresh_conversation_rollups(conn, "c1")

    executed_queries: list[tuple[str, tuple]] = []

    class SpyCursor:
        def __init__(self, r):
            self._r = r

        def execute(self, s, p=()):
            executed_queries.append((s, p))
            return self._r.execute(s, p)

        def fetchall(self):
            return self._r.fetchall()

        def fetchone(self):
            return self._r.fetchone()

        def __getattr__(self, n):
            return getattr(self._r, n)

    class SpyConn:
        def __init__(self, r):
            self._r = r

        def cursor(self):
            return SpyCursor(self._r.cursor())

        def execute(self, s, p=()):
            executed_queries.append((s, p))
            return self._r.execute(s, p)

        def __getattr__(self, n):
            return getattr(self._r, n)

    spy = SpyConn(conn)
    timeline = api_routes.query_timeline_data(spy, days="cycle", tz="UTC")
    assert len(timeline) > 0

    # 1. Verify functional boundary exclusion:
    # step_ts_before (10 minutes before cycle reset) is excluded
    # step_ts_after (5 minutes after cycle reset) is included
    start_item = next(d for d in timeline if d.get("is_start"))
    assert start_item["steps"] == 1
    assert start_item["tokens"] == 300
    assert abs(start_item["cost"] - 0.02) < 1e-6
    total_timeline_steps = sum(d.get("steps", 0) for d in timeline)
    assert total_timeline_steps == 1

    # 2. Verify bounded boundary SQL query and plan
    boundary_query, boundary_params = next(
        (s, p) for s, p in executed_queries if "FROM steps" in s and "created_at >= ?" in s
    )

    assert "created_at >= ?" in boundary_query
    assert "created_at < ?" in boundary_query

    plan_rows = cur.execute(f"EXPLAIN QUERY PLAN {boundary_query}", boundary_params).fetchall()
    plan_details = [r["detail"] for r in plan_rows]
    plan_str = " ".join(plan_details)

    assert "idx_steps_created" in plan_str
    assert "SEARCH steps USING INDEX idx_steps_created" in plan_str
    assert not any("SCAN steps" in d for d in plan_details)

    # 3. Verify that when reset is exactly on the hour, boundary hour seek on steps is skipped
    reset_on_hour = (now_utc + timedelta(days=3)).replace(minute=0, second=0, microsecond=0)
    upsert_quota_state(
        conn,
        [
            {
                "bucket_id": "gemini-weekly",
                "group_name": "Gemini Models",
                "window": "weekly",
                "remaining_fraction": 0.6,
                "reset_time": reset_on_hour.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "calibrated_capacity": 672.0,
                "fetched_at": now_utc.isoformat(),
            }
        ],
    )
    executed_queries.clear()
    timeline_on_hour = api_routes.query_timeline_data(spy, days="cycle", tz="UTC")
    assert len(timeline_on_hour) > 0
    assert not any("substr(replace(created_at" in s and "FROM steps" in s for s, _ in executed_queries), (
        "Cycle timeline with exact on-the-hour reset must not query steps table for boundary hour adjustment!"
    )

    conn.close()


def test_rollup_sync_latest_conv_heuristic_fast_path(tmp_path):
    from context_monitor.db import (
        ensure_rollups_synced,
        invalidate_rollups_sync_cache,
    )

    db_file = tmp_path / "test_heuristic_sync.db"
    init_db(db_file)
    conn = get_db_connection(db_file)
    cur = conn.cursor()

    # 1. Seed conversation c0 and step with id=1
    cur.execute(
        "INSERT INTO conversations (id, title, created_at) VALUES ('c0', 'Older Conv', '2026-10-18T09:00:00Z')"
    )
    cur.execute(
        """
        INSERT INTO steps (id, conversation_id, step_index, created_at, est_tokens, billed_cost)
        VALUES (1, 'c0', 1, '2026-10-18T09:10:00Z', 100, 0.01)
        """
    )
    conn.commit()

    ensure_rollups_synced(conn)
    c0_rollups = cur.execute(
        "SELECT COUNT(*) FROM hourly_step_rollups WHERE conversation_id = 'c0'"
    ).fetchone()[0]
    assert c0_rollups == 1

    # 2. Insert new conversation c_latest with step id=6000 (> 5000)
    cur.execute(
        "INSERT INTO conversations (id, title, created_at) VALUES ('c_latest', 'Latest Conv', '2026-10-18T10:00:00Z')"
    )
    cur.execute(
        """
        INSERT INTO steps (id, conversation_id, step_index, created_at, est_tokens, billed_cost, billed_input_tokens, billed_output_tokens)
        VALUES (6000, 'c_latest', 1, '2026-10-18T10:15:00Z', 500, 0.05, 300, 200)
        """
    )
    conn.commit()

    pre_cnt = cur.execute(
        "SELECT COUNT(*) FROM hourly_step_rollups WHERE conversation_id = 'c_latest'"
    ).fetchone()[0]
    assert pre_cnt == 0

    invalidate_rollups_sync_cache()

    executed_queries: list[str] = []

    class SpyCursor:
        def __init__(self, r):
            self._r = r

        def execute(self, s, p=()):
            executed_queries.append(s)
            return self._r.execute(s, p)

        def fetchall(self):
            return self._r.fetchall()

        def fetchone(self):
            return self._r.fetchone()

        def __getattr__(self, n):
            return getattr(self._r, n)

    class SpyConn:
        def __init__(self, r):
            self._r = r

        def cursor(self):
            return SpyCursor(self._r.cursor())

        def execute(self, s, p=()):
            executed_queries.append(s)
            return self._r.execute(s, p)

        def commit(self):
            return self._r.commit()

        def __getattr__(self, n):
            return getattr(self._r, n)

    spy = SpyConn(conn)
    ensure_rollups_synced(spy)

    # 3. Verify max_id was checked, latest cid was fetched, and conversation was synchronized
    assert any("SELECT MAX(id) FROM steps" in q for q in executed_queries)
    assert any("SELECT conversation_id FROM steps WHERE id = ?" in q for q in executed_queries)
    assert not any(
        "SELECT COUNT(*), COALESCE(SUM(est_tokens), 0)" in q
        and "WHERE created_at IS NOT NULL AND created_at != ''" in q
        and "conversation_id = ?" not in q
        for q in executed_queries
    )

    # 4. Verify c_latest rollups are cleanly synchronized
    post_row = cur.execute(
        """
        SELECT step_count, est_tokens, billed_tokens, billed_cost
        FROM hourly_step_rollups
        WHERE conversation_id = 'c_latest'
        """
    ).fetchone()
    assert post_row is not None
    assert post_row["step_count"] == 1
    assert post_row["est_tokens"] == 500
    assert post_row["billed_tokens"] == 500
    assert abs(post_row["billed_cost"] - 0.05) < 1e-6

    # 5. Incremental Turn Append: add step 6001 to existing c_latest
    cur.execute(
        """
        INSERT INTO steps (id, conversation_id, step_index, created_at, est_tokens, billed_cost, billed_input_tokens, billed_output_tokens)
        VALUES (6001, 'c_latest', 2, '2026-10-18T10:20:00Z', 700, 0.07, 400, 300)
        """
    )
    conn.commit()

    invalidate_rollups_sync_cache()
    executed_queries.clear()
    ensure_rollups_synced(spy)

    post_row_turn2 = cur.execute(
        """
        SELECT step_count, est_tokens, billed_tokens, billed_cost
        FROM hourly_step_rollups
        WHERE conversation_id = 'c_latest'
        """
    ).fetchone()
    assert post_row_turn2 is not None
    assert post_row_turn2["step_count"] == 2
    assert post_row_turn2["est_tokens"] == 1200
    assert post_row_turn2["billed_tokens"] == 1200
    assert abs(post_row_turn2["billed_cost"] - 0.12) < 1e-6

    # 6. In-Memory Fast Path: subsequent call with warm cache executes 0 queries against steps/rollups
    executed_queries.clear()
    ensure_rollups_synced(spy)
    assert not any("steps" in q.lower() for q in executed_queries), (
        f"Warm cache should hit O(1) in-memory check without querying steps, but executed: {executed_queries}"
    )

    # 7. Already-synced path with invalidated cache verifies rollups match and avoids rebuild
    invalidate_rollups_sync_cache()
    executed_queries.clear()
    ensure_rollups_synced(spy)
    assert not any("DELETE FROM hourly_step_rollups" in q for q in executed_queries)

    conn.close()


def test_hourly_model_rollups_sync_and_upgrade(tmp_path):
    from context_monitor.db import (
        ensure_rollups_synced,
        invalidate_rollups_sync_cache,
        refresh_conversation_rollups,
    )

    db_file = tmp_path / "test_model_rollups.db"
    init_db(db_file)
    conn = get_db_connection(db_file)
    cur = conn.cursor()

    tables = [r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
    assert "hourly_model_rollups" in tables
    indexes = [r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()]
    assert "idx_model_rollups_conv" in indexes

    # Seed conversation with NULL step model fallback + explicit model switch + raw alias
    cur.execute(
        """
        INSERT INTO conversations (id, title, project, model_name, created_at, total_steps, total_tokens)
        VALUES ('c_m1', 'Model Rollup Conv', 'proj-a', 'Gemini 4 Carbon (Medium)', '2026-10-18T10:00:00Z', 3, 1500)
        """
    )
    cur.execute(
        """
        INSERT INTO steps (conversation_id, step_index, created_at, model_name, est_tokens, billed_cost, billed_input_tokens, billed_output_tokens)
        VALUES
        ('c_m1', 1, '2026-10-18T10:15:00Z', NULL, 500, 0.12, 100, 50),
        ('c_m1', 2, '2026-10-18T10:45:00Z', 'model_placeholder_m525', 400, 0.25, 200, 100),
        ('c_m1', 3, '2026-10-18T10:50:00Z', 'Gemini 4 Hydrogen (High)', 600, 0.30, 300, 100)
        """
    )
    conn.commit()

    refresh_conversation_rollups(conn, "c_m1")
    rows = cur.execute(
        """
        SELECT hour_key, model_name, step_count, billed_tokens, billed_cost
        FROM hourly_model_rollups
        WHERE conversation_id = 'c_m1'
        ORDER BY model_name ASC
        """
    ).fetchall()
    by_model = {r["model_name"]: dict(r) for r in rows}
    assert by_model["Gemini 4 Carbon (Medium)"]["billed_tokens"] == 150
    assert abs(by_model["Gemini 4 Carbon (Medium)"]["billed_cost"] - 0.12) < 1e-6
    assert by_model["Gemini 4 Hydrogen (High)"]["billed_tokens"] == 400
    assert by_model["model_placeholder_m525"]["billed_tokens"] == 300

    # Simulate upgraded DB: hourly_step_rollups populated, hourly_model_rollups empty
    conn.execute("DELETE FROM hourly_model_rollups")
    conn.commit()
    invalidate_rollups_sync_cache()

    ensure_rollups_synced(conn)
    rebuilt_cnt = cur.execute("SELECT COUNT(*) FROM hourly_model_rollups").fetchone()[0]
    assert rebuilt_cnt == 3

    # Warm-cache O(1) check executes 0 queries against steps
    executed = []
    class SpyConn:
        def __init__(self, real): self._r = real
        def cursor(self):
            real_c = self._r.cursor()
            return type("C", (), {
                "execute": lambda _, s, p=(): (executed.append(s), real_c.execute(s, p))[1],
                "fetchall": lambda _: real_c.fetchall(),
                "fetchone": lambda _: real_c.fetchone(),
                "__getattr__": lambda _, n: getattr(real_c, n),
            })()
        def execute(self, s, p=()):
            executed.append(s)
            return self._r.execute(s, p)
        def __getattr__(self, n): return getattr(self._r, n)

    ensure_rollups_synced(SpyConn(conn))
    assert not any("steps" in q.lower() for q in executed)
    conn.close()


def test_hourly_step_rollups_aggregate_and_detect_cache_drift(tmp_path):
    from context_monitor.db import (
        _stats_differ,
        ensure_rollups_synced,
        invalidate_rollups_sync_cache,
        refresh_conversation_rollups,
    )

    # Existing 6-arg callers of _stats_differ must remain compatible
    assert not _stats_differ(1, 500, 0.10, 1, 500, 0.10)
    assert _stats_differ(1, 500, 0.10, 2, 500, 0.10)

    db_file = tmp_path / "rollup_cache.db"
    init_db(db_file)
    conn = get_db_connection(db_file)
    try:
        conn.execute(
            "INSERT INTO conversations (id, model_name, created_at) VALUES ('c1', 'Gemini 4 Carbon', '2026-12-02T10:00:00Z')"
        )
        conn.execute(
            """INSERT INTO steps (conversation_id, step_index, created_at, est_tokens, billed_cost, billed_input_tokens, billed_output_tokens, cache_read_tokens, cache_savings_cost)
               VALUES ('c1', 1, '2026-12-02T10:05:00Z', 500, 0.10, 100000, 1000, 80000, 0.304)"""
        )
        conn.commit()
        refresh_conversation_rollups(conn, "c1")

        row = conn.execute(
            "SELECT billed_input_tokens, cache_read_tokens, cache_savings_cost FROM hourly_step_rollups WHERE conversation_id = 'c1'"
        ).fetchone()
        assert row["billed_input_tokens"] == 100000
        assert row["cache_read_tokens"] == 80000
        assert row["cache_savings_cost"] == pytest.approx(0.304, rel=1e-6)

        # Mutate only cache_read_tokens/cache_savings_cost on step; ensure_rollups_synced must detect drift
        conn.execute(
            "UPDATE steps SET cache_read_tokens = 90000, cache_savings_cost = 0.342 WHERE conversation_id = 'c1'"
        )
        conn.commit()
        invalidate_rollups_sync_cache()
        ensure_rollups_synced(conn)

        row2 = conn.execute(
            "SELECT cache_read_tokens, cache_savings_cost FROM hourly_step_rollups WHERE conversation_id = 'c1'"
        ).fetchone()
        assert row2["cache_read_tokens"] == 90000
        assert row2["cache_savings_cost"] == pytest.approx(0.342, rel=1e-6)

        # Large-DB (> MAX_ID_FULL_SYNC_THRESHOLD) latest-conversation path must also detect cache/billed_input_tokens drift
        conn.execute(
            "INSERT INTO conversations (id, model_name, created_at) VALUES ('c_large', 'Gemini 4 Carbon', '2026-12-02T11:00:00Z')"
        )
        conn.execute(
            """INSERT INTO steps (id, conversation_id, step_index, created_at, est_tokens, billed_cost, billed_input_tokens, billed_output_tokens, cache_read_tokens, cache_savings_cost)
               VALUES (6000, 'c_large', 1, '2026-12-02T11:05:00Z', 500, 0.10, 100000, 1000, 50000, 0.19)"""
        )
        conn.commit()
        refresh_conversation_rollups(conn, "c_large")

        conn.execute(
            "UPDATE steps SET billed_input_tokens = 120000, cache_read_tokens = 70000, cache_savings_cost = 0.266 WHERE id = 6000"
        )
        conn.commit()
        invalidate_rollups_sync_cache()
        ensure_rollups_synced(conn)

        row_large = conn.execute(
            "SELECT billed_input_tokens, cache_read_tokens, cache_savings_cost FROM hourly_step_rollups WHERE conversation_id = 'c_large'"
        ).fetchone()
        assert row_large["billed_input_tokens"] == 120000
        assert row_large["cache_read_tokens"] == 70000
        assert row_large["cache_savings_cost"] == pytest.approx(0.266, rel=1e-6)
    finally:
        conn.close()


def test_timeline_cache_metrics_cycle_subhour_boundary_and_rollup_fallback_parity(tmp_path):
    from datetime import datetime, timedelta, timezone
    from context_monitor.dashboard import api_routes
    from context_monitor.db import refresh_conversation_rollups, upsert_quota_state

    db_file = tmp_path / "cycle_cache_fallback.db"
    init_db(db_file)
    conn = get_db_connection(db_file)
    try:
        now_utc = datetime.now(timezone.utc).replace(microsecond=0)
        reset_utc = (now_utc + timedelta(days=3)).replace(minute=30, second=0)
        start_utc = reset_utc - timedelta(days=7)

        upsert_quota_state(
            conn,
            [
                {
                    "bucket_id": "gemini-weekly",
                    "group_name": "Gemini Models",
                    "window": "weekly",
                    "remaining_fraction": 0.7,
                    "reset_time": reset_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "calibrated_capacity": 672.0,
                    "fetched_at": now_utc.isoformat(),
                }
            ],
        )

        conn.execute(
            "INSERT INTO conversations (id, title, project, model_name, created_at) VALUES ('c1', 'Cycle Cache Conv', 'proj-a', 'Gemini 4 Carbon', ?)",
            (start_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),),
        )

        # Boundary hour: step 1 BEFORE reset minute (excluded), step 2 AFTER reset minute (included)
        ts_before_boundary = (start_utc - timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M:%SZ")
        ts_after_boundary = (start_utc + timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ")
        ts_mid_cycle = (start_utc + timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")

        conn.executemany(
            """
            INSERT INTO steps (
                conversation_id, step_index, phase, category, activity,
                tool_or_source, model_name, est_tokens, detail, created_at,
                billed_cost, billed_input_tokens, billed_output_tokens,
                cache_read_tokens, cache_savings_cost
            ) VALUES (?, ?, 'execution', 'code', 'act', 'Planner', 'Gemini 4 Carbon', 500, '', ?, ?, ?, ?, ?, ?)
            """,
            [
                ("c1", 1, ts_before_boundary, 0.05, 50_000, 500, 50_000, 0.19),
                ("c1", 2, ts_after_boundary, 0.10, 100_000, 1_000, 80_000, 0.304),
                ("c1", 3, ts_mid_cycle, 0.12, 40_000, 500, 10_000, 0.038),
            ],
        )
        conn.commit()
        refresh_conversation_rollups(conn, "c1")

        timeline_cycle_rollup = api_routes.query_timeline_data(conn, days="cycle", tz="UTC")
        start_item = next(d for d in timeline_cycle_rollup if d.get("is_start"))
        assert start_item["billed_input_tokens"] == 100_000
        assert start_item["cache_read_tokens"] == 80_000
        assert start_item["uncached_input_tokens"] == 20_000
        assert start_item["cache_hit_rate"] == 80.0
        assert start_item["cache_savings_cost"] == pytest.approx(0.304, abs=1e-4)

        future_item = next(d for d in timeline_cycle_rollup if d.get("is_future"))
        assert future_item["billed_input_tokens"] == 0
        assert future_item["cache_read_tokens"] == 0
        assert future_item["uncached_input_tokens"] == 0
        assert future_item["cache_hit_rate"] == 0.0
        assert future_item["cache_savings_cost"] == 0.0

        timeline_7d_rollup = api_routes.query_timeline_data(conn, days=7, tz="UTC")

        # Drop hourly_step_rollups and verify fallback steps query produces identical cache fields
        conn.execute("DROP TABLE hourly_step_rollups")
        conn.commit()

        timeline_cycle_fallback = api_routes.query_timeline_data(conn, days="cycle", tz="UTC")
        assert timeline_cycle_fallback == timeline_cycle_rollup

        timeline_7d_fallback = api_routes.query_timeline_data(conn, days=7, tz="UTC")
        assert timeline_7d_fallback == timeline_7d_rollup
    finally:
        conn.close()


def test_rollup_stats_named_tuple_and_differ():
    from context_monitor.db import RollupStats, _rollup_stats_differ, _stats_differ

    s_default = RollupStats(1, 500, 0.10)
    assert s_default.step_count == 1
    assert s_default.est_tokens == 500
    assert s_default.billed_cost == 0.10
    assert s_default.billed_input_tokens == 0
    assert s_default.cache_read_tokens == 0
    assert s_default.cache_savings_cost == 0.0

    s1 = RollupStats(2, 1000, 0.25, 800, 400, 0.05)
    s2 = RollupStats(2, 1000, 0.25005, 800, 400, 0.05005)
    assert not _rollup_stats_differ(s1, s2)

    assert _rollup_stats_differ(s1, RollupStats(3, 1000, 0.25, 800, 400, 0.05))
    assert _rollup_stats_differ(s1, RollupStats(2, 1001, 0.25, 800, 400, 0.05))
    assert _rollup_stats_differ(s1, RollupStats(2, 1000, 0.251, 800, 400, 0.05))
    assert _rollup_stats_differ(s1, RollupStats(2, 1000, 0.25, 801, 400, 0.05))
    assert _rollup_stats_differ(s1, RollupStats(2, 1000, 0.25, 800, 401, 0.05))
    assert _rollup_stats_differ(s1, RollupStats(2, 1000, 0.25, 800, 400, 0.051))

    # Backwards-compatible 6-arg and 12-arg _stats_differ callers
    assert not _stats_differ(1, 500, 0.10, 1, 500, 0.10)
    assert _stats_differ(1, 500, 0.10, 2, 500, 0.10)
    assert _stats_differ(1, 500, 0.10, 1, 500, 0.10, 100, 50, 0.01, 100, 60, 0.01)
    assert _stats_differ(1, 500, 0.10, 1, 500, 0.10, 100, 50, 0.01, 100, 50, 0.02)


def test_steps_covering_indexes_include_is_inherited_and_self_heal(tmp_path):
    db_path = tmp_path / "covering_indexes.db"
    init_db(db_path)

    # Simulate an upgraded legacy DB whose covering indexes lack is_inherited
    with get_db_connection(db_path) as conn:
        conn.executescript("""
            DROP INDEX IF EXISTS idx_steps_cat_tokens;
            DROP INDEX IF EXISTS idx_steps_phase_tokens;
            DROP INDEX IF EXISTS idx_steps_est_tokens;
            DROP INDEX IF EXISTS idx_steps_created_cost;
            CREATE INDEX idx_steps_cat_tokens ON steps(category, est_tokens);
            CREATE INDEX idx_steps_phase_tokens ON steps(phase, est_tokens);
            CREATE INDEX idx_steps_est_tokens ON steps(est_tokens DESC);
            CREATE INDEX idx_steps_created_cost ON steps(created_at, model_name, billed_cost);
            PRAGMA user_version = 4;
        """)
        conn.commit()

    # Re-run init_db and confirm self-healing without bumping user_version
    init_db(db_path)

    with get_db_connection(db_path) as conn:
        user_ver = conn.execute("PRAGMA user_version;").fetchone()[0]
        assert user_ver == 4

        expected_indexes = (
            "idx_steps_cat_tokens",
            "idx_steps_phase_tokens",
            "idx_steps_est_tokens",
            "idx_steps_created_cost",
        )
        for idx_name in expected_indexes:
            cols = [r[2] for r in conn.execute(f"PRAGMA index_info({idx_name})").fetchall()]
            assert "is_inherited" in cols, f"{idx_name} missing is_inherited: {cols}"

        plans = [
            (
                "SELECT category, SUM(est_tokens) FROM steps WHERE category IS NOT NULL AND COALESCE(is_inherited, 0) = 0 GROUP BY category",
                (),
            ),
            (
                "SELECT phase, COUNT(*), SUM(est_tokens) FROM steps WHERE phase IS NOT NULL AND COALESCE(is_inherited, 0) = 0 GROUP BY phase",
                (),
            ),
            (
                "SELECT model_name, SUM(billed_cost) FROM steps INDEXED BY idx_steps_created_cost WHERE created_at >= ? AND created_at <= ? AND substr(replace(created_at, ' ', 'T'), 1, 19) >= ? AND replace(created_at, ' ', 'T') <= ? AND COALESCE(is_inherited, 0) = 0 GROUP BY model_name",
                ("2026-01-01", "2026-12-31", "2026-01-01T00:00:00", "2026-12-31T23:59:59"),
            ),
        ]
        for sql, params in plans:
            plan_text = "\n".join(
                str(row[3])
                for row in conn.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()
            )
            assert "COVERING INDEX" in plan_text, f"Expected COVERING INDEX in plan for:\n{sql}\nGot:\n{plan_text}"








