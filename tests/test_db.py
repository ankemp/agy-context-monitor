import sqlite3
import pytest

from context_monitor.db import (
    checkpoint_wal_if_needed,
    get_db_connection,
    init_db,
    upsert_quota_state,
    get_quota_state,
)
from context_monitor.settings import (
    DEFAULT_GEMINI_WEEKLY_CAPACITY,
    DEFAULT_GEMINI_5H_CAPACITY,
    DEFAULT_3P_WEEKLY_CAPACITY,
    DEFAULT_3P_5H_CAPACITY,
    QUOTA_CACHE_TTL_SECONDS,
    QUOTA_REQUEST_TIMEOUT_SECONDS,
    get_settings,
    get_gemini_weekly_capacity,
    get_gemini_5h_capacity,
    get_3p_weekly_capacity,
    get_3p_5h_capacity,
    get_quota_cache_ttl,
    get_quota_request_timeout,
)


def test_init_db_creates_quota_state_table(tmp_path):
    db_file = tmp_path / "test_init.db"
    init_db(db_file)

    with get_db_connection(db_file) as conn:
        cur = conn.cursor()
        cols = {
            c[1]: c[2] for c in cur.execute("PRAGMA table_info(quota_state)").fetchall()
        }

    expected_cols = {
        "bucket_id": "TEXT",
        "group_name": "TEXT",
        "window": "TEXT",
        "remaining_fraction": "REAL",
        "reset_time": "TEXT",
        "calibrated_capacity": "REAL",
        "fetched_at": "TEXT",
    }
    for col, col_type in expected_cols.items():
        assert col in cols, f"Column '{col}' missing in quota_state"
        assert cols[col].upper() == col_type, (
            f"Column '{col}' type mismatch: {cols[col]} != {col_type}"
        )


def test_init_db_accepts_connection_directly():
    conn = sqlite3.connect(":memory:")
    init_db(conn)

    cur = conn.cursor()
    tables = [
        r[0]
        for r in cur.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    ]
    assert "quota_state" in tables
    assert "conversations" in tables
    assert "steps" in tables
    conn.close()


def test_init_db_idempotent():
    conn = sqlite3.connect(":memory:")
    init_db(conn)
    # Calling init_db second time should be completely safe and idempotent
    init_db(conn)
    cur = conn.cursor()
    tables = [
        r[0]
        for r in cur.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    ]
    assert "quota_state" in tables
    conn.close()


def test_quota_state_schema_migration():
    conn = sqlite3.connect(":memory:")
    # Simulate an older schema without calibrated_capacity and fetched_at
    conn.execute("""
        CREATE TABLE quota_state (
            bucket_id TEXT PRIMARY KEY,
            group_name TEXT NOT NULL,
            window TEXT NOT NULL,
            remaining_fraction REAL NOT NULL,
            reset_time TEXT NOT NULL
        );
    """)
    conn.commit()

    # Run init_db which should perform migration
    init_db(conn)

    cols = [c[1] for c in conn.execute("PRAGMA table_info(quota_state)").fetchall()]
    assert "calibrated_capacity" in cols
    assert "fetched_at" in cols
    conn.close()


def test_upsert_and_get_quota_state():
    conn = sqlite3.connect(":memory:")
    init_db(conn)

    rows = [
        {
            "bucket_id": "gemini-weekly",
            "group_name": "Gemini Models",
            "window": "weekly",
            "remaining_fraction": 0.9348,
            "reset_time": "2026-10-21T02:27:22Z",
            "calibrated_capacity": 672.0,
            "fetched_at": "2026-10-14T12:00:00Z",
        },
        {
            "bucket_id": "gemini-5h",
            "group_name": "Gemini Models",
            "window": "5h",
            "remaining_fraction": 0.9591,
            "reset_time": "2026-10-14T14:00:00Z",
            "calibrated_capacity": 236.7,
            "fetched_at": "2026-10-14T12:00:00Z",
        },
    ]

    upsert_quota_state(conn, rows)

    stored = get_quota_state(conn)
    assert len(stored) == 2

    # Check ordering by bucket_id
    assert stored[0]["bucket_id"] == "gemini-5h"
    assert stored[0]["window"] == "5h"
    assert pytest.approx(stored[0]["calibrated_capacity"]) == 236.7

    assert stored[1]["bucket_id"] == "gemini-weekly"
    assert stored[1]["window"] == "weekly"
    assert pytest.approx(stored[1]["calibrated_capacity"]) == 672.0
    conn.close()


def test_upsert_quota_state_on_conflict_update():
    conn = sqlite3.connect(":memory:")
    init_db(conn)

    initial = [
        {
            "bucket_id": "gemini-weekly",
            "group_name": "Gemini Models",
            "window": "weekly",
            "remaining_fraction": 0.9348,
            "reset_time": "2026-10-21T02:27:22Z",
            "calibrated_capacity": 672.0,
            "fetched_at": "2026-10-14T12:00:00Z",
        }
    ]
    upsert_quota_state(conn, initial)

    updated = [
        {
            "bucket_id": "gemini-weekly",
            "group_name": "Gemini Models Updated",
            "window": "weekly",
            "remaining_fraction": 0.8812,
            "reset_time": "2026-10-21T02:27:22Z",
            "calibrated_capacity": 675.5,
            "fetched_at": "2026-10-14T12:05:00Z",
        }
    ]
    upsert_quota_state(conn, updated)

    stored = get_quota_state(conn)
    assert len(stored) == 1
    assert stored[0]["group_name"] == "Gemini Models Updated"
    assert pytest.approx(stored[0]["remaining_fraction"]) == 0.8812
    assert pytest.approx(stored[0]["calibrated_capacity"]) == 675.5
    assert stored[0]["fetched_at"] == "2026-10-14T12:05:00Z"
    conn.close()


def test_upsert_quota_state_edge_cases():
    conn = sqlite3.connect(":memory:")
    init_db(conn)

    # Empty list
    upsert_quota_state(conn, [])
    assert get_quota_state(conn) == []

    # Single dict instead of list
    upsert_quota_state(
        conn,
        {
            "bucket_id": "3p-weekly",
            "group_name": "Third Party Models",
            "window": "weekly",
            "remaining_fraction": 1.0,
            "reset_time": "2026-10-21T00:00:00Z",
            "calibrated_capacity": 200.0,
            "fetched_at": "2026-10-14T12:00:00Z",
        },
    )
    res = get_quota_state(conn)
    assert len(res) == 1
    assert res[0]["bucket_id"] == "3p-weekly"

    # Specific bucket_id retrieval
    res_3p = get_quota_state(conn, bucket_id="3p-weekly")
    assert len(res_3p) == 1
    assert res_3p[0]["bucket_id"] == "3p-weekly"

    res_none = get_quota_state(conn, bucket_id="non-existent")
    assert res_none == []
    conn.close()


def test_settings_quota_defaults():
    assert DEFAULT_GEMINI_WEEKLY_CAPACITY == 672.0
    assert DEFAULT_GEMINI_5H_CAPACITY == 236.7
    assert DEFAULT_3P_WEEKLY_CAPACITY == 200.0
    assert DEFAULT_3P_5H_CAPACITY == 70.0
    assert QUOTA_CACHE_TTL_SECONDS == 60
    assert QUOTA_REQUEST_TIMEOUT_SECONDS == 1.5

    settings = get_settings()
    assert settings["default_weekly_capacity_gemini"] == 672.0
    assert settings["default_5h_capacity_gemini"] == 236.7
    assert settings["default_weekly_capacity_3p"] == 200.0
    assert settings["default_5h_capacity_3p"] == 70.0
    assert settings["quota_cache_ttl_seconds"] == 60
    assert settings["quota_request_timeout_seconds"] == 1.5
    assert settings["subscription_monthly_price"] == 200.0


def test_settings_quota_environment_overrides(monkeypatch):
    monkeypatch.setenv("AGY_GEMINI_WEEKLY_CAPACITY", "750.0")
    monkeypatch.setenv("AGY_GEMINI_5H_CAPACITY", "250.0")
    monkeypatch.setenv("AGY_3P_WEEKLY_CAPACITY", "220.0")
    monkeypatch.setenv("AGY_3P_5H_CAPACITY", "80.0")
    monkeypatch.setenv("AGY_QUOTA_CACHE_TTL_SECONDS", "120")
    monkeypatch.setenv("AGY_QUOTA_REQUEST_TIMEOUT_SECONDS", "3.0")

    assert get_gemini_weekly_capacity() == 750.0
    assert get_gemini_5h_capacity() == 250.0
    assert get_3p_weekly_capacity() == 220.0
    assert get_3p_5h_capacity() == 80.0
    assert get_quota_cache_ttl() == 120
    assert get_quota_request_timeout() == 3.0

    settings = get_settings()
    assert settings["default_weekly_capacity_gemini"] == 750.0
    assert settings["default_5h_capacity_gemini"] == 250.0
    assert settings["default_weekly_capacity_3p"] == 220.0
    assert settings["default_5h_capacity_3p"] == 80.0
    assert settings["quota_cache_ttl_seconds"] == 120
    assert settings["quota_request_timeout_seconds"] == 3.0


def test_upsert_quota_state_none_and_missing_values():
    conn = sqlite3.connect(":memory:")
    init_db(conn)

    # 1. Null remaining_fraction and calibrated_capacity should not raise TypeError
    # 2. Null reset_time should not store literal "None" string
    # 3. Null fetched_at should default to current UTC ISO timestamp
    upsert_quota_state(
        conn,
        [
            {
                "bucket_id": "test-nulls",
                "remaining_fraction": None,
                "calibrated_capacity": None,
                "reset_time": None,
                "fetched_at": None,
            }
        ],
    )
    stored = get_quota_state(conn, bucket_id="test-nulls")
    assert len(stored) == 1
    assert stored[0]["remaining_fraction"] == 1.0
    assert stored[0]["calibrated_capacity"] == 0.0
    assert stored[0]["reset_time"] == ""
    assert stored[0]["fetched_at"] != ""
    assert stored[0]["fetched_at"] != "None"
    assert "T" in stored[0]["fetched_at"]  # Valid ISO timestamp

    # 4. Zero (0.0) remaining_fraction should NOT be replaced by 1.0 default
    upsert_quota_state(
        conn,
        [
            {
                "bucket_id": "test-zero",
                "remaining_fraction": 0.0,
                "calibrated_capacity": 0.0,
            }
        ],
    )
    stored_zero = get_quota_state(conn, bucket_id="test-zero")
    assert stored_zero[0]["remaining_fraction"] == 0.0

    # 5. Missing or whitespace bucket_id raises ValueError
    with pytest.raises(ValueError, match="bucket_id is required"):
        upsert_quota_state(conn, [{"bucket_id": None}])

    with pytest.raises(ValueError, match="bucket_id is required"):
        upsert_quota_state(conn, [{"bucket_id": "   "}])

    conn.close()


def test_upsert_quota_state_camel_case_keys():
    conn = sqlite3.connect(":memory:")
    init_db(conn)

    # Test Language Server ConnectRPC payload structure
    ls_bucket = {
        "bucketId": "gemini-weekly",
        "displayName": "Weekly Limit Remaining",
        "window": "weekly",
        "remainingFraction": 0.8421,
        "resetTime": "2026-10-21T02:27:22Z",
        "calibratedCapacity": 672.0,
        "fetchedAt": "2026-10-14T13:00:00Z",
    }
    upsert_quota_state(conn, [ls_bucket])

    stored = get_quota_state(conn, bucket_id="gemini-weekly")
    assert len(stored) == 1
    assert stored[0]["bucket_id"] == "gemini-weekly"
    assert stored[0]["group_name"] == "Weekly Limit Remaining"
    assert stored[0]["window"] == "weekly"
    assert pytest.approx(stored[0]["remaining_fraction"]) == 0.8421
    assert stored[0]["reset_time"] == "2026-10-21T02:27:22Z"
    assert pytest.approx(stored[0]["calibrated_capacity"]) == 672.0
    assert stored[0]["fetched_at"] == "2026-10-14T13:00:00Z"
    conn.close()


def test_quota_state_updated_at_bidirectional_compatibility():
    conn = sqlite3.connect(":memory:")
    init_db(conn)

    # Upsert with updated_at instead of fetched_at
    upsert_quota_state(
        conn,
        [
            {
                "bucket_id": "3p-weekly",
                "window": "weekly",
                "remaining_fraction": 0.5,
                "updated_at": "2026-10-14T13:30:00Z",
            }
        ],
    )

    stored = get_quota_state(conn, bucket_id="3p-weekly")
    assert len(stored) == 1
    # Both fetched_at and updated_at are present and equal
    assert stored[0]["fetched_at"] == "2026-10-14T13:30:00Z"
    assert stored[0]["updated_at"] == "2026-10-14T13:30:00Z"
    conn.close()


def test_settings_context_monitor_prefix_overrides(monkeypatch):
    monkeypatch.setenv("CONTEXT_MONITOR_GEMINI_WEEKLY_CAPACITY", "800.0")
    monkeypatch.setenv("CONTEXT_MONITOR_GEMINI_5H_CAPACITY", "300.0")
    monkeypatch.setenv("CONTEXT_MONITOR_3P_WEEKLY_CAPACITY", "250.0")
    monkeypatch.setenv("CONTEXT_MONITOR_3P_5H_CAPACITY", "90.0")
    monkeypatch.setenv("CONTEXT_MONITOR_QUOTA_CACHE_TTL_SECONDS", "180")
    monkeypatch.setenv("CONTEXT_MONITOR_QUOTA_REQUEST_TIMEOUT_SECONDS", "4.5")

    assert get_gemini_weekly_capacity() == 800.0
    assert get_gemini_5h_capacity() == 300.0
    assert get_3p_weekly_capacity() == 250.0
    assert get_3p_5h_capacity() == 90.0
    assert get_quota_cache_ttl() == 180
    assert get_quota_request_timeout() == 4.5


def test_context_monitor_package_exports():
    import context_monitor

    assert hasattr(context_monitor, "upsert_quota_state")
    assert hasattr(context_monitor, "get_quota_state")
    assert callable(context_monitor.upsert_quota_state)
    assert callable(context_monitor.get_quota_state)


def test_db_connection_sets_journal_size_limit(tmp_path):
    db_path = tmp_path / "wal_limit.db"
    with get_db_connection(db_path) as conn:
        limit = conn.execute("PRAGMA journal_size_limit;").fetchone()[0]
        assert limit == 67108864


def test_checkpoint_wal_if_needed(tmp_path):
    db_path = tmp_path / "wal_test.db"
    with get_db_connection(db_path) as conn:
        conn.execute("CREATE TABLE t (x TEXT);")
        conn.commit()

        # Insert some rows to ensure WAL has data
        conn.executemany("INSERT INTO t VALUES (?);", [(f"val-{i}",) for i in range(100)])
        conn.commit()

        wal_path = tmp_path / "wal_test.db-wal"
        assert wal_path.exists()
        current_wal_size = wal_path.stat().st_size
        assert current_wal_size > 0

        # If WAL is smaller than max_wal_bytes, no checkpoint is performed
        assert not checkpoint_wal_if_needed(conn, db_path, max_wal_bytes=current_wal_size + 10000)

        # If WAL size is >= max_wal_bytes, checkpoint is performed and WAL is truncated
        assert checkpoint_wal_if_needed(conn, db_path, max_wal_bytes=current_wal_size)
        assert wal_path.stat().st_size == 0


def test_get_db_connection_accepts_str_path(tmp_path):
    str_path = str(tmp_path / "str_path.db")
    with get_db_connection(str_path) as conn:
        limit = conn.execute("PRAGMA journal_size_limit;").fetchone()[0]
        assert limit == 67108864


def test_checkpoint_wal_if_needed_auto_resolves_db_path(tmp_path):
    db_path = tmp_path / "wal_auto.db"
    with get_db_connection(db_path) as conn:
        conn.execute("CREATE TABLE t (x TEXT);")
        conn.commit()
        conn.executemany("INSERT INTO t VALUES (?);", [(f"val-{i}",) for i in range(50)])
        conn.commit()

        wal_path = tmp_path / "wal_auto.db-wal"
        assert wal_path.exists()
        assert wal_path.stat().st_size > 0

        # db_path=None should auto-extract db path from conn
        assert checkpoint_wal_if_needed(conn, db_path=None, max_wal_bytes=1)
        assert wal_path.stat().st_size == 0


def test_checkpoint_wal_if_needed_handles_active_readers_busy(tmp_path):
    db_path = tmp_path / "wal_busy.db"
    conn1 = get_db_connection(db_path)
    conn1.execute("CREATE TABLE t (x TEXT);")
    conn1.commit()
    conn1.execute("INSERT INTO t VALUES ('initial');")
    conn1.commit()

    # Open reader with active read transaction
    conn2 = get_db_connection(db_path)
    cur2 = conn2.cursor()
    cur2.execute("BEGIN")
    cur2.execute("SELECT * FROM t").fetchall()

    # conn1 writes more to generate uncheckpointed WAL frames
    conn1.execute("INSERT INTO t VALUES ('more');")
    conn1.commit()

    wal_path = tmp_path / "wal_busy.db-wal"
    assert wal_path.exists()
    assert wal_path.stat().st_size > 0

    # Reader blocks TRUNCATE checkpoint; must return False and not truncate
    assert not checkpoint_wal_if_needed(conn1, db_path, max_wal_bytes=1)
    assert wal_path.stat().st_size > 0

    # Reader finishes and closes
    conn2.commit()
    conn2.close()

    # Checkpoint now succeeds and truncates WAL
    assert checkpoint_wal_if_needed(conn1, db_path, max_wal_bytes=1)
    assert wal_path.stat().st_size == 0
    conn1.close()


def test_checkpoint_wal_if_needed_edge_cases():
    conn = sqlite3.connect(":memory:")
    # Memory DB has no WAL file; should return False without error
    assert not checkpoint_wal_if_needed(conn, db_path=":memory:", max_wal_bytes=1)
    assert not checkpoint_wal_if_needed(conn, db_path=None, max_wal_bytes=1)
    conn.close()
    # Closed connection should return False without error
    assert not checkpoint_wal_if_needed(conn, max_wal_bytes=1)


def test_db_default_path_resolved_at_call_time(tmp_path, monkeypatch):
    """Monkeypatching context_monitor.db.DEFAULT_DB_PATH redirects init_db() and get_db_connection()."""
    test_db = tmp_path / "monkeypatched.db"
    monkeypatch.setattr("context_monitor.db.DEFAULT_DB_PATH", test_db)

    init_db()
    assert test_db.exists()

    with get_db_connection() as conn:
        db_file = conn.execute("PRAGMA database_list;").fetchone()[2]
    assert db_file == str(test_db)
    conn.close()


def test_cache_columns_created_and_migrated_on_legacy_db(tmp_path):
    db_file = tmp_path / "legacy_cache.db"
    conn = sqlite3.connect(db_file)
    conn.executescript("""
        CREATE TABLE conversations (id TEXT PRIMARY KEY, model_name TEXT, billed_cost REAL DEFAULT 0.0, billed_input_tokens INTEGER DEFAULT 0, billed_output_tokens INTEGER DEFAULT 0);
        CREATE TABLE steps (id INTEGER PRIMARY KEY AUTOINCREMENT, conversation_id TEXT, step_index INTEGER, created_at TEXT, est_tokens INTEGER DEFAULT 0, billed_cost REAL DEFAULT 0.0, billed_input_tokens INTEGER DEFAULT 0, billed_output_tokens INTEGER DEFAULT 0);
        CREATE TABLE hourly_step_rollups (hour_key TEXT NOT NULL, conversation_id TEXT NOT NULL, step_count INTEGER DEFAULT 0, est_tokens INTEGER DEFAULT 0, billed_tokens INTEGER DEFAULT 0, billed_cost REAL DEFAULT 0.0, PRIMARY KEY (hour_key, conversation_id));
        INSERT INTO conversations (id, model_name, billed_cost, billed_input_tokens, billed_output_tokens) VALUES ('c1', 'Gemini 4 Carbon', 0.20, 100000, 1000);
        INSERT INTO steps (conversation_id, step_index, created_at, est_tokens, billed_cost, billed_input_tokens, billed_output_tokens) VALUES ('c1', 1, '2026-12-02T10:15:00Z', 1000, 0.20, 100000, 1000);
        INSERT INTO hourly_step_rollups (hour_key, conversation_id, step_count, est_tokens, billed_tokens, billed_cost) VALUES ('2026-12-02T10', 'c1', 1, 1000, 101000, 0.20);
    """)
    conn.commit()
    conn.close()

    init_db(db_file)
    conn = get_db_connection(db_file)
    try:
        for table, expected_cols in [
            ("conversations", {"cache_read_tokens", "cache_savings_cost"}),
            ("steps", {"cache_read_tokens", "cache_savings_cost"}),
            ("hourly_step_rollups", {"billed_input_tokens", "cache_read_tokens", "cache_savings_cost"}),
        ]:
            cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
            assert expected_cols.issubset(cols)

        # Upgraded hourly_step_rollups must immediately backfill billed_input_tokens from steps
        row = conn.execute(
            "SELECT billed_input_tokens, cache_read_tokens, cache_savings_cost FROM hourly_step_rollups WHERE conversation_id = 'c1'"
        ).fetchone()
        assert row["billed_input_tokens"] == 100000
        assert row["cache_read_tokens"] == 0
        assert row["cache_savings_cost"] == 0.0
    finally:
        conn.close()


def test_large_db_rollup_self_heals_after_transient_forced_rebuild_failure(tmp_path, monkeypatch):
    import context_monitor.db as db
    from context_monitor.db import invalidate_rollups_sync_cache

    db_file = tmp_path / "large_transient.db"
    conn = sqlite3.connect(db_file)
    conn.executescript("""
        CREATE TABLE conversations (
            id TEXT PRIMARY KEY,
            model_name TEXT,
            billed_cost REAL DEFAULT 0.0,
            billed_input_tokens INTEGER DEFAULT 0,
            billed_output_tokens INTEGER DEFAULT 0
        );
        CREATE TABLE steps (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            conversation_id TEXT,
            step_index INTEGER,
            created_at TEXT,
            est_tokens INTEGER DEFAULT 0,
            billed_cost REAL DEFAULT 0.0,
            billed_input_tokens INTEGER DEFAULT 0,
            billed_output_tokens INTEGER DEFAULT 0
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
        INSERT INTO conversations (id, model_name, billed_cost, billed_input_tokens, billed_output_tokens)
        VALUES
            ('old_c', 'Gemini 4 Carbon', 0.20, 100000, 1000),
            ('new_c', 'Gemini 4 Carbon', 0.10, 50000, 500);
        INSERT INTO steps (id, conversation_id, step_index, created_at, est_tokens, billed_cost, billed_input_tokens, billed_output_tokens)
        VALUES
            (1, 'old_c', 1, '2026-12-02T10:15:00Z', 1000, 0.20, 100000, 1000),
            (6000, 'new_c', 1, '2026-12-02T11:15:00Z', 500, 0.10, 50000, 500);
        INSERT INTO hourly_step_rollups (hour_key, conversation_id, step_count, est_tokens, billed_tokens, billed_cost)
        VALUES
            ('2026-12-02T10', 'old_c', 1, 1000, 101000, 0.20),
            ('2026-12-02T11', 'new_c', 1, 500, 50500, 0.10);
    """)
    conn.commit()
    conn.close()

    orig_ensure = db.ensure_rollups_synced

    def fail_locked(c, force=False):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(db, "ensure_rollups_synced", fail_locked)
    init_db(db_file)

    monkeypatch.setattr(db, "ensure_rollups_synced", orig_ensure)
    invalidate_rollups_sync_cache()
    init_db(db_file)

    conn = get_db_connection(db_file)
    try:
        old_row = conn.execute(
            "SELECT billed_input_tokens FROM hourly_step_rollups WHERE conversation_id = 'old_c'"
        ).fetchone()
        new_row = conn.execute(
            "SELECT billed_input_tokens FROM hourly_step_rollups WHERE conversation_id = 'new_c'"
        ).fetchone()
        assert old_row["billed_input_tokens"] == 100_000
        assert new_row["billed_input_tokens"] == 50_000
    finally:
        conn.close()


def test_ensure_rollups_synced_repairs_partial_hourly_model_rollups(tmp_path):
    """Detects partially populated/drifted hourly_model_rollups and rebuilds from steps."""
    from datetime import datetime, timezone
    from context_monitor.db import (
        ensure_rollups_synced,
        invalidate_rollups_sync_cache,
        refresh_conversation_rollups,
    )
    from context_monitor.quota import _sum_window_billed_cost_via_rollups

    db_file = tmp_path / "partial_model_rollups.db"
    init_db(db_file)
    invalidate_rollups_sync_cache()

    with get_db_connection(db_file) as conn:
        conn.executemany(
            "INSERT INTO conversations (id, title, model_name) VALUES (?, ?, ?)",
            [
                ("old", "Old Conv", "Gemini 4 Neon (High)"),
                ("new", "New Conv", "Gemini 4 Neon (High)"),
            ],
        )
        conn.executemany(
            """
            INSERT INTO steps (
                conversation_id, step_index, created_at, model_name,
                est_tokens, billed_input_tokens, billed_output_tokens, billed_cost
            ) VALUES (?, 1, ?, 'Gemini 4 Neon (High)', 1000, 10000, 1000, ?)
            """,
            [
                ("old", "2026-12-02T12:30:00Z", 400.0),
                ("new", "2026-12-10T12:30:00Z", 5.0),
            ],
        )
        conn.commit()
        refresh_conversation_rollups(conn, "old")
        refresh_conversation_rollups(conn, "new")

        # Simulate partial hourly_model_rollups: delete 'old' while leaving 'new'
        conn.execute("DELETE FROM hourly_model_rollups WHERE conversation_id = 'old'")
        conn.commit()
        assert (
            conn.execute("SELECT COUNT(*) FROM hourly_model_rollups").fetchone()[0] == 1
        )

        invalidate_rollups_sync_cache()
        ensure_rollups_synced(conn)

        step_agg = conn.execute(
            "SELECT COALESCE(SUM(step_count), 0), COALESCE(SUM(billed_tokens), 0), COALESCE(SUM(billed_cost), 0.0) FROM hourly_step_rollups"
        ).fetchone()
        model_agg = conn.execute(
            "SELECT COALESCE(SUM(step_count), 0), COALESCE(SUM(billed_tokens), 0), COALESCE(SUM(billed_cost), 0.0) FROM hourly_model_rollups"
        ).fetchone()
        assert model_agg[0] == step_agg[0] == 2
        assert model_agg[1] == step_agg[1]
        assert model_agg[2] == pytest.approx(step_agg[2], abs=1e-4)

        old_cost = _sum_window_billed_cost_via_rollups(
            conn,
            datetime(2026, 12, 2, 0, 0, 0, tzinfo=timezone.utc),
            datetime(2026, 12, 3, 0, 0, 0, tzinfo=timezone.utc),
            is_3p=False,
        )
        assert old_cost == pytest.approx(400.0, abs=1e-6)


def test_workflow_roi_schema_created_on_fresh_and_legacy_db(tmp_path):
    from context_monitor.db import has_table

    # 1. Fresh DB
    fresh_db = tmp_path / "fresh_roi.db"
    init_db(fresh_db)
    with get_db_connection(fresh_db) as conn:
        assert has_table(conn, "workflow_metrics")
        assert has_table(conn, "git_session_correlations")
        assert has_table(conn, "tool_executions")

        wf_cols = {
            r[1] for r in conn.execute("PRAGMA table_info(workflow_metrics)").fetchall()
        }
        assert {
            "conversation_id",
            "first_repo_edit_step",
            "pre_edit_pairing_seconds",
            "post_edit_pairing_seconds",
            "pre_edit_agent_seconds",
            "post_edit_agent_seconds",
            "has_plan_artifact",
            "swarm_tool_calls",
            "post_edit_user_turns",
            "post_edit_approvals",
            "post_edit_defects",
            "post_edit_reworks",
            "post_edit_gates",
            "goldfish_verdict",
            "goldfish_blockers",
            "goldfish_majors",
            "goldfish_minors",
            "verify_cmds",
            "verify_passes",
            "verify_fails",
            "first_verify_passed",
        }.issubset(wf_cols)

        git_cols = {
            r[1]
            for r in conn.execute(
                "PRAGMA table_info(git_session_correlations)"
            ).fetchall()
        }
        assert {
            "root_id",
            "project",
            "repo_root",
            "matched_commits",
            "net_lines_added",
            "net_lines_deleted",
            "revert_commits_48h",
            "followup_fix_commits_48h",
            "lines_authored_7d",
            "lines_survived_7d",
            "computed_at",
        }.issubset(git_cols)

        te_cols = {
            r[1] for r in conn.execute("PRAGMA table_info(tool_executions)").fetchall()
        }
        assert {"call_id", "is_verify_cmd"}.issubset(te_cols)

        indexes = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            ).fetchall()
        }
        assert {
            "idx_tool_exec_conv_call",
            "idx_tool_exec_verify_cov",
            "idx_workflow_metrics_verdict",
            "idx_git_corr_project",
        }.issubset(indexes)

    # 2. Legacy DB missing new tables and tool_executions columns
    legacy_db = tmp_path / "legacy_roi.db"
    lconn = sqlite3.connect(legacy_db)
    lconn.executescript("""
        CREATE TABLE conversations (id TEXT PRIMARY KEY, model_name TEXT);
        CREATE TABLE tool_executions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            conversation_id TEXT NOT NULL,
            step_index INTEGER NOT NULL,
            tool_name TEXT NOT NULL,
            exit_code INTEGER,
            is_error INTEGER DEFAULT 0
        );
    """)
    lconn.commit()
    lconn.close()

    init_db(legacy_db)
    with get_db_connection(legacy_db) as conn:
        assert has_table(conn, "workflow_metrics")
        assert has_table(conn, "git_session_correlations")
        te_cols = {
            r[1] for r in conn.execute("PRAGMA table_info(tool_executions)").fetchall()
        }
        assert {"call_id", "is_verify_cmd"}.issubset(te_cols)


def test_has_table_whitelist_and_missing_table():
    from context_monitor.db import has_table

    conn = sqlite3.connect(":memory:")
    try:
        assert has_table(conn, "workflow_metrics") is False
        assert has_table(conn, "git_session_correlations") is False
        with pytest.raises(ValueError, match="Unsupported table"):
            has_table(conn, "sqlite_master; DROP TABLE conversations; --")
        with pytest.raises(ValueError, match="Unsupported table"):
            has_table(conn, "unknown_table")
        init_db(conn)
        assert has_table(conn, "workflow_metrics") is True
        assert has_table(conn, "git_session_correlations") is True
    finally:
        conn.close()


def test_query_saved_action_counts_since_iso_and_sql_injection():
    from context_monitor.db import query_saved_action_counts

    conn = sqlite3.connect(":memory:")
    try:
        init_db(conn)
        conn.executemany(
            "INSERT INTO conversations (id, project, created_at, updated_at) VALUES (?, ?, ?, ?)",
            [
                ("c-old", "alpha", "2026-10-01T00:00:00Z", "2026-10-02T00:00:00Z"),
                ("c-new-empty-created", "alpha", "", "2026-11-15T00:00:00Z"),
                ("c-other", "beta", "2026-11-20T00:00:00Z", "2026-11-20T00:00:00Z"),
            ],
        )
        conn.executemany(
            "INSERT INTO tool_executions (conversation_id, step_index, tool_name, is_inherited) VALUES (?, ?, ?, ?)",
            [
                ("c-old", 1, "read_file", 0),
                ("c-old", 2, "run_command", 0),
                ("c-new-empty-created", 1, "read_file", 0),
                ("c-new-empty-created", 2, "edit_file", 0),
                ("c-new-empty-created", 3, "read_file", 1),  # inherited excluded
                ("c-other", 1, "run_command", 0),
            ],
        )
        conn.commit()
        cur = conn.cursor()

        # All-time across all projects: (views, reads, cmds, edits)
        assert query_saved_action_counts(cur) == (2, 2, 2, 1)
        # Filtered by since_iso using COALESCE(NULLIF(created_at, ''), updated_at)
        assert query_saved_action_counts(cur, since_iso="2026-11-01T00:00:00Z") == (
            1,
            1,
            1,
            1,
        )
        # Filtered by both project and since_iso
        assert query_saved_action_counts(
            cur, project="alpha", since_iso="2026-11-01T00:00:00Z"
        ) == (1, 1, 0, 1)
        # SQL injection payloads are safely parameterized
        assert query_saved_action_counts(
            cur, project="' OR '1'='1", since_iso="2000-01-01' OR '1'='1"
        ) == (0, 0, 0, 0)
        # project="all" behaves identically to project=None (with and without since_iso)
        assert query_saved_action_counts(cur, project="all") == query_saved_action_counts(
            cur, project=None
        )
        assert query_saved_action_counts(
            cur, project="all", since_iso="2026-11-01T00:00:00Z"
        ) == query_saved_action_counts(
            cur, project=None, since_iso="2026-11-01T00:00:00Z"
        )
    finally:
        conn.close()


def test_workflow_metrics_shared_upsert_and_row_builder():
    import context_monitor.db as db
    from context_monitor.db import (
        WORKFLOW_METRICS_UPSERT_SQL,
        build_workflow_metrics_row,
        upsert_workflow_metrics,
    )

    assert "WORKFLOW_METRICS_UPSERT_SQL" in db.__all__
    assert "build_workflow_metrics_row" in db.__all__
    assert "upsert_workflow_metrics" in db.__all__
    assert "INSERT OR REPLACE INTO workflow_metrics" in WORKFLOW_METRICS_UPSERT_SQL

    # Nullable fields preserved as None; float/int fields coerced to 0.0/0 when omitted or None
    minimal_row = build_workflow_metrics_row(
        "conv-nulls",
        {
            "pre_edit_pairing_seconds": None,
            "post_edit_agent_seconds": None,
            "has_plan_artifact": None,
            "goldfish_verdict": None,
            "first_verify_passed": None,
        },
    )
    assert len(minimal_row) == 21
    assert minimal_row == (
        "conv-nulls",
        None,
        0.0,
        0.0,
        0.0,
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
    )

    full_dict = {
        "first_repo_edit_step": 12,
        "pre_edit_pairing_seconds": 30.5,
        "post_edit_pairing_seconds": 45.25,
        "pre_edit_agent_seconds": 15.0,
        "post_edit_agent_seconds": 60.75,
        "has_plan_artifact": 1,
        "swarm_tool_calls": 3,
        "post_edit_user_turns": 4,
        "post_edit_approvals": 2,
        "post_edit_defects": 1,
        "post_edit_reworks": 1,
        "post_edit_gates": 2,
        "goldfish_verdict": "minor_only",
        "goldfish_blockers": 0,
        "goldfish_majors": 0,
        "goldfish_minors": 2,
        "verify_cmds": 5,
        "verify_passes": 4,
        "verify_fails": 1,
        "first_verify_passed": 0,
    }
    full_row = build_workflow_metrics_row("conv-full", full_dict)
    assert len(full_row) == 21
    assert full_row == (
        "conv-full",
        12,
        30.5,
        45.25,
        15.0,
        60.75,
        1,
        3,
        4,
        2,
        1,
        1,
        2,
        "minor_only",
        0,
        0,
        2,
        5,
        4,
        1,
        0,
    )

    conn = sqlite3.connect(":memory:")
    try:
        init_db(conn)
        conn.row_factory = sqlite3.Row
        upsert_workflow_metrics(conn, "conv-nulls", {})
        upsert_workflow_metrics(conn, "conv-full", full_dict)
        conn.commit()

        r_null = conn.execute(
            "SELECT * FROM workflow_metrics WHERE conversation_id = ?",
            ("conv-nulls",),
        ).fetchone()
        assert r_null["first_repo_edit_step"] is None
        assert r_null["goldfish_verdict"] is None
        assert r_null["first_verify_passed"] is None
        assert r_null["pre_edit_pairing_seconds"] == 0.0
        assert r_null["verify_cmds"] == 0

        r_full = conn.execute(
            "SELECT * FROM workflow_metrics WHERE conversation_id = ?",
            ("conv-full",),
        ).fetchone()
        for col, expected in full_dict.items():
            assert r_full[col] == expected, f"Mismatch on {col}: {r_full[col]} != {expected}"
    finally:
        conn.close()









