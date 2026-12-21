"""
Tests for Swarm Backfill Parity & Incremental Backfill Flags
------------------------------------------------------------
Covers swarm worker/coordinator linkage in scripts/backfill_analytics.py,
--missing-only, --since, --include-children, and --recalibrate-quota.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

from context_monitor.db import get_db_connection, init_db

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(_ROOT / "scripts"))

import backfill_analytics as backfill  # noqa: E402


def _write_transcript(conv_dir: Path, steps: list[dict], mtime: float | None = None) -> Path:
    logs_dir = conv_dir / ".system_generated" / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    tx_path = logs_dir / "transcript.jsonl"
    with open(tx_path, "w", encoding="utf-8") as f:
        for step in steps:
            f.write(json.dumps(step) + "\n")
    if mtime is not None:
        os.utime(tx_path, (mtime, mtime))
    return tx_path


def _make_coordinator_dir(
    brain_dir: Path,
    coord_id: str,
    w1_id: str,
    w2_id: str,
    *,
    mtime: float | None = None,
) -> Path:
    coord_dir = brain_dir / coord_id
    steps = [
        {
            "step_index": 0,
            "type": "USER_INPUT",
            "source": "USER_EXPLICIT",
            "created_at": "2026-11-29T02:30:00Z",
            "content": (
                "<USER_SETTINGS_CHANGE>\n"
                "The user changed setting `Model Selection` from `Gemini 3.8 Flash (High)` "
                "to `Gemini 4 Hydrogen (XHigh)`.\n"
                "</USER_SETTINGS_CHANGE>\n"
                "Run swarm task"
            ),
        },
        {
            "step_index": 1,
            "type": "PLANNER_RESPONSE",
            "source": "MODEL",
            "created_at": "2026-11-29T02:30:30Z",
            "content": "Spawning swarm workers",
            "tool_calls": [
                {
                    "name": "swarm",
                    "args": {
                        "action": '"add"',
                        "name": '"env-prop-dedup"',
                        "workspace": '"share"',
                    },
                },
                {
                    "name": "swarm",
                    "args": {
                        "action": '"add"',
                        "name": '"audio-synth-split"',
                        "workspace": '"share"',
                    },
                },
            ],
            "input_tokens": 10000,
            "cache_read_tokens": 0,
            "output_tokens": 500,
        },
        {
            "step_index": 2,
            "type": "GENERIC",
            "source": "SYSTEM",
            "created_at": "2026-11-29T02:30:40Z",
            "content": (
                "Created At: 2026-11-29T02:30:35Z\n"
                + json.dumps(
                    {
                        "status": "added",
                        "name": "env-prop-dedup",
                        "model": "gemini-4-hydrogen-xhigh",
                        "model_display_name": "Gemini 4 Hydrogen (XHigh)",
                        "conversation_id": w1_id,
                    }
                )
            ),
        },
        {
            "step_index": 3,
            "type": "GENERIC",
            "source": "SYSTEM",
            "created_at": "2026-11-29T02:30:50Z",
            "content": (
                "Created At: 2026-11-29T02:30:45Z\n"
                + json.dumps(
                    {
                        "status": "added",
                        "name": "audio-synth-split",
                        "model": "gemini-4-hydrogen-xhigh",
                        "model_display_name": "Gemini 4 Hydrogen (XHigh)",
                        "conversation_id": w2_id,
                    }
                )
            ),
        },
        {
            "step_index": 4,
            "type": "SYSTEM_MESSAGE",
            "source": "SYSTEM",
            "created_at": "2026-11-29T02:33:00Z",
            "content": (
                f"[Message] timestamp=2026-11-29T02:33:00Z sender={w1_id} "
                "priority=MESSAGE_PRIORITY_HIGH content=@coordinator [done] finished"
            ),
        },
    ]
    _write_transcript(coord_dir, steps, mtime=mtime)

    sys_dir = coord_dir / ".system_generated"
    (sys_dir / "swarm").mkdir(parents=True, exist_ok=True)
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
    (sys_dir / "subagents").mkdir(parents=True, exist_ok=True)
    (sys_dir / "subagents" / f"{w1_id}.json").write_text(
        json.dumps(
            {
                "conversationId": w1_id,
                "subagentDescriptor": {
                    "typeName": "worker",
                    "role": "Swarm Worker (env-prop-dedup)",
                },
                "spawnStepIndex": 2,
            }
        ),
        encoding="utf-8",
    )
    return coord_dir


def _make_worker_dir(
    brain_dir: Path,
    worker_id: str,
    coord_id: str,
    role: str,
    *,
    mtime: float | None = None,
) -> Path:
    worker_dir = brain_dir / worker_id
    steps = [
        {
            "step_index": 0,
            "type": "SYSTEM_MESSAGE",
            "source": "SYSTEM",
            "created_at": "2026-11-29T02:31:00Z",
            "content": (
                "[Message] timestamp=2026-11-29T02:31:00Z sender=system "
                "priority=MESSAGE_PRIORITY_HIGH content=[swarm] new board message #1"
            ),
        },
        {
            "step_index": 1,
            "type": "SYSTEM_MESSAGE",
            "source": "SYSTEM",
            "created_at": "2026-11-29T02:31:01Z",
            "content": (
                f"[Message] timestamp=2026-11-29T02:31:01Z sender={coord_id} "
                f"priority=MESSAGE_PRIORITY_HIGH content=You have just started. "
                f"Your assignment (recorded on the board as #1 for @{role}):"
            ),
        },
        {
            "step_index": 2,
            "type": "PLANNER_RESPONSE",
            "source": "MODEL",
            "created_at": "2026-11-29T02:32:00Z",
            "content": f"Completed {role} work.",
            "input_tokens": 40000,
            "cache_read_tokens": 10000,
            "output_tokens": 1000,
        },
    ]
    _write_transcript(worker_dir, steps, mtime=mtime)
    return worker_dir


def test_backfill_links_swarm_coordinator_and_workers(tmp_path: Path):
    brain_dir = tmp_path / "brain"
    db_file = tmp_path / "analytics.db"

    coord_id = "94aa141b-ea37-4efb-98ea-c5e60e2a00d0"
    w1_id = "ad49d928-156b-476e-bb15-ac5de2b605bd"
    w2_id = "100e2bb7-7a3f-469a-a34e-d5bacf0dcd4b"

    _make_coordinator_dir(brain_dir, coord_id, w1_id, w2_id)
    _make_worker_dir(brain_dir, w1_id, coord_id, "env-prop-dedup")
    _make_worker_dir(brain_dir, w2_id, coord_id, "audio-synth-split")

    with patch(
        "context_monitor.quota.discover_language_server_credentials",
        return_value=(None, None),
    ):
        backfill.run_backfill(brain_dir=brain_dir, db_path=db_file)

    # Expected cost for Hydrogen:
    # 40,000 uncached in @ $1.50/M = 0.0600
    # 10,000 cached in @ $0.075/M = 0.00075
    # 1,000 out @ $7.50/M = 0.0075
    expected_worker_cost = 0.06825

    with get_db_connection(db_file) as conn:
        rows = {
            r["id"]: dict(r)
            for r in conn.execute("SELECT * FROM conversations").fetchall()
        }
        assert set(rows.keys()) == {coord_id, w1_id, w2_id}

        # Coordinator must NOT acquire parent_id from later worker reply message
        assert rows[coord_id]["parent_id"] is None
        assert rows[coord_id]["root_id"] == coord_id
        assert rows[coord_id]["depth"] == 0

        for wid, expected_role in (
            (w1_id, "env-prop-dedup"),
            (w2_id, "audio-synth-split"),
        ):
            w = rows[wid]
            assert w["parent_id"] == coord_id
            assert w["root_id"] == coord_id
            assert w["depth"] == 1
            assert w["subagent_role"] == expected_role
            assert w["subagent_type"] == "worker"
            assert w["active_pairing_seconds"] == 0.0
            assert w["billed_input_tokens"] == 50000
            assert w["billed_output_tokens"] == 1000
            assert w["billed_cost"] == pytest.approx(expected_worker_cost, abs=1e-6)
            assert w["cache_read_tokens"] == 10000
            assert w["cache_savings_cost"] == pytest.approx(0.01425, abs=1e-6)
            assert w["cache_savings_cost"] > 0

            step_rows = conn.execute(
                "SELECT step_index, cache_read_tokens, cache_savings_cost FROM steps WHERE conversation_id = ? ORDER BY step_index",
                (wid,),
            ).fetchall()
            assert [r["cache_read_tokens"] for r in step_rows] == [0, 0, 10000]
            assert step_rows[2]["cache_savings_cost"] == pytest.approx(0.01425, abs=1e-6)

            rollup = conn.execute(
                "SELECT hour_key, step_count, billed_tokens, billed_cost, billed_input_tokens, cache_read_tokens, cache_savings_cost FROM hourly_step_rollups WHERE conversation_id = ?",
                (wid,),
            ).fetchone()
            assert rollup is not None
            assert rollup["hour_key"] == "2026-11-29T02"
            assert rollup["step_count"] == 3
            assert rollup["billed_tokens"] == 51000
            assert rollup["billed_cost"] == pytest.approx(
                expected_worker_cost, abs=1e-6
            )
            assert rollup["billed_input_tokens"] == 50000
            assert rollup["cache_read_tokens"] == 10000
            assert rollup["cache_savings_cost"] == pytest.approx(0.01425, abs=1e-6)


def test_backfill_missing_only_ingests_missing_workers_and_updates_coordinator(
    tmp_path: Path,
):
    brain_dir = tmp_path / "brain"
    db_file = tmp_path / "analytics.db"
    init_db(db_file)

    coord_id = "94aa141b-ea37-4efb-98ea-c5e60e2a00d0"
    w1_id = "ad49d928-156b-476e-bb15-ac5de2b605bd"
    w2_id = "100e2bb7-7a3f-469a-a34e-d5bacf0dcd4b"
    old_id = "11111111-2222-3333-4444-555555555555"

    up_to_date_iso = "2026-11-29T10:00:00Z"
    up_to_date_ts = datetime(2026, 11, 29, 10, 0, 0, tzinfo=timezone.utc).timestamp()

    # Create unrelated up-to-date conversation + coordinator on disk
    _write_transcript(
        brain_dir / old_id,
        [
            {
                "step_index": 0,
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "created_at": "2026-11-29T09:59:00Z",
                "content": "Changed transcript title should not overwrite sentinel",
            },
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "source": "MODEL",
                "created_at": up_to_date_iso,
                "content": "Done",
            },
        ],
        mtime=up_to_date_ts,
    )
    _make_coordinator_dir(brain_dir, coord_id, w1_id, w2_id, mtime=up_to_date_ts)

    # Seed DB with old_id and coord_id (without workers)
    with get_db_connection(db_file) as conn:
        conn.execute(
            """
            INSERT INTO conversations (
                id, title, model_name, created_at, updated_at, total_steps, total_tokens
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                old_id,
                "Sentinel Keep Title",
                "Gemini 3.8 Flash (High)",
                "2026-11-29T09:59:00Z",
                up_to_date_iso,
                2,
                100,
            ),
        )
        conn.execute(
            """
            INSERT INTO conversations (
                id, title, model_name, created_at, updated_at, total_steps, total_tokens
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                coord_id,
                "Run swarm task",
                "Gemini 4 Hydrogen (XHigh)",
                "2026-11-29T02:30:00Z",
                up_to_date_iso,
                4,
                500,
            ),
        )
        conn.commit()

    # Now add the 2 missing swarm workers on disk
    _make_worker_dir(brain_dir, w1_id, coord_id, "env-prop-dedup")
    _make_worker_dir(brain_dir, w2_id, coord_id, "audio-synth-split")

    parsed_dirs: list[str] = []
    real_parse = backfill.parse_conversation

    def _spy_parse(conv_dir: Path, **kwargs):
        parsed_dirs.append(conv_dir.name)
        return real_parse(conv_dir, **kwargs)

    with (
        patch.object(backfill, "parse_conversation", side_effect=_spy_parse),
        patch(
            "context_monitor.quota.discover_language_server_credentials",
            return_value=(None, None),
        ),
    ):
        backfill.run_backfill(
            brain_dir=brain_dir,
            db_path=db_file,
            missing_only=True,
        )

    assert old_id not in parsed_dirs
    assert w1_id in parsed_dirs
    assert w2_id in parsed_dirs
    assert coord_id in parsed_dirs

    with get_db_connection(db_file) as conn:
        old_row = conn.execute(
            "SELECT title FROM conversations WHERE id = ?", (old_id,)
        ).fetchone()
        assert old_row["title"] == "Sentinel Keep Title"

        for wid in (w1_id, w2_id):
            w_row = conn.execute(
                "SELECT parent_id, root_id, depth, subagent_type FROM conversations WHERE id = ?",
                (wid,),
            ).fetchone()
            assert w_row is not None
            assert w_row["parent_id"] == coord_id
            assert w_row["root_id"] == coord_id
            assert w_row["depth"] == 1
            assert w_row["subagent_type"] == "worker"


def test_backfill_since_filters_by_mtime(tmp_path: Path):
    brain_dir = tmp_path / "brain"
    db_file = tmp_path / "analytics.db"

    now_dt = datetime.now(timezone.utc)
    old_ts = (now_dt - timedelta(days=30)).timestamp()
    recent_ts = now_dt.timestamp()
    since_iso = (now_dt - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")

    old_id = "aaaaaaaa-0000-0000-0000-000000000001"
    recent_id = "bbbbbbbb-0000-0000-0000-000000000002"

    _write_transcript(
        brain_dir / old_id,
        [
            {
                "step_index": 0,
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "created_at": "2026-10-30T10:00:00Z",
                "content": "Old conversation",
            },
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "source": "MODEL",
                "created_at": "2026-10-30T10:01:00Z",
                "content": "Old reply",
            },
        ],
        mtime=old_ts,
    )
    _write_transcript(
        brain_dir / recent_id,
        [
            {
                "step_index": 0,
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "created_at": now_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "content": "Recent conversation",
            },
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "source": "MODEL",
                "created_at": now_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "content": "Recent reply",
            },
        ],
        mtime=recent_ts,
    )

    with patch(
        "context_monitor.quota.discover_language_server_credentials",
        return_value=(None, None),
    ):
        backfill.run_backfill(brain_dir=brain_dir, db_path=db_file, since=since_iso)

    with get_db_connection(db_file) as conn:
        ids = {
            r["id"]
            for r in conn.execute("SELECT id FROM conversations").fetchall()
        }
        assert ids == {recent_id}


def test_backfill_conversation_id_include_children(tmp_path: Path):
    brain_dir = tmp_path / "brain"
    db_file = tmp_path / "analytics.db"

    coord_id = "94aa141b-ea37-4efb-98ea-c5e60e2a00d0"
    w1_id = "ad49d928-156b-476e-bb15-ac5de2b605bd"
    w2_id = "100e2bb7-7a3f-469a-a34e-d5bacf0dcd4b"
    other_id = "cccccccc-0000-0000-0000-000000000003"

    _make_coordinator_dir(brain_dir, coord_id, w1_id, w2_id)
    _make_worker_dir(brain_dir, w1_id, coord_id, "env-prop-dedup")
    _make_worker_dir(brain_dir, w2_id, coord_id, "audio-synth-split")
    _write_transcript(
        brain_dir / other_id,
        [
            {
                "step_index": 0,
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "created_at": "2026-11-29T05:00:00Z",
                "content": "Unrelated conversation",
            }
        ],
    )

    with patch(
        "context_monitor.quota.discover_language_server_credentials",
        return_value=(None, None),
    ):
        backfill.run_backfill(
            brain_dir=brain_dir,
            conversation_id=coord_id,
            include_children=True,
            db_path=db_file,
            conversations_dir=tmp_path / "conversations",
        )

    with get_db_connection(db_file) as conn:
        rows = {
            r["id"]: dict(r)
            for r in conn.execute("SELECT * FROM conversations").fetchall()
        }
        assert set(rows.keys()) == {coord_id, w1_id, w2_id}
        assert other_id not in rows
        assert rows[w1_id]["parent_id"] == coord_id
        assert rows[w2_id]["parent_id"] == coord_id
        assert rows[w1_id]["total_steps"] == 3
        assert rows[w2_id]["total_steps"] == 3


def test_backfill_recalibrate_quota_and_cli_flags(tmp_path: Path):
    brain_dir = tmp_path / "brain"
    db_file = tmp_path / "analytics.db"

    coord_id = "94aa141b-ea37-4efb-98ea-c5e60e2a00d0"
    w1_id = "ad49d928-156b-476e-bb15-ac5de2b605bd"
    w2_id = "100e2bb7-7a3f-469a-a34e-d5bacf0dcd4b"
    _make_coordinator_dir(brain_dir, coord_id, w1_id, w2_id)
    _make_worker_dir(brain_dir, w1_id, coord_id, "env-prop-dedup")
    _make_worker_dir(brain_dir, w2_id, coord_id, "audio-synth-split")

    with (
        patch.object(backfill, "sync_and_get_quota_state") as mock_sync,
        patch(
            "context_monitor.quota.discover_language_server_credentials",
            return_value=(None, None),
        ),
    ):
        backfill.run_backfill(
            brain_dir=brain_dir,
            db_path=db_file,
            recalibrate_quota=True,
        )
        mock_sync.assert_called_once()
        assert mock_sync.call_args.kwargs.get("recalibrate") is True

    # Verify CLI --help exposes all 4 new flags cleanly
    help_proc = subprocess.run(
        [sys.executable, str(_ROOT / "scripts" / "backfill_analytics.py"), "--help"],
        capture_output=True,
        text=True,
        check=True,
        env={**os.environ, "PYTHONPATH": str(_ROOT / "src")},
    )
    for flag in (
        "--missing-only",
        "--since",
        "--include-children",
        "--recalibrate-quota",
    ):
        assert flag in help_proc.stdout


def test_parse_conversation_ignores_non_add_and_errored_swarm_calls(tmp_path: Path):
    brain_dir = tmp_path / "brain"
    coord_id = "94aa141b-ea37-4efb-98ea-c5e60e2a00d0"
    w_ok = "ad49d928-156b-476e-bb15-ac5de2b605bd"

    coord_dir = brain_dir / coord_id
    steps = [
        {
            "step_index": 0,
            "type": "USER_INPUT",
            "source": "USER_EXPLICIT",
            "created_at": "2026-11-29T02:30:00Z",
            "content": "Swarm error resilience",
        },
        {
            "step_index": 1,
            "type": "PLANNER_RESPONSE",
            "source": "MODEL",
            "created_at": "2026-11-29T02:30:10Z",
            "content": "Calling swarm tools",
            "tool_calls": [
                {"name": "swarm", "args": {"action": '"title"', "title": '"Demo"'}},
                {"name": "swarm", "args": {"action": '"add"', "name": '"failed-worker"'}},
                {"name": "swarm", "args": {"action": '"add"', "name": '"good-worker"'}},
                {"name": "swarm", "args": {"action": '"status"'}},
                {"name": "swarm", "args": {"action": '"kill"', "name": '"old-worker"'}},
            ],
        },
        {
            "step_index": 2,
            "type": "GENERIC",
            "source": "SYSTEM",
            "created_at": "2026-11-29T02:30:11Z",
            "content": '{"status":"titled"}',
        },
        {
            "step_index": 3,
            "type": "GENERIC",
            "source": "SYSTEM",
            "status": "ERROR",
            "error": "name conflict",
            "created_at": "2026-11-29T02:30:12Z",
            "content": "Encountered error in step execution: duplicate name",
        },
        {
            "step_index": 4,
            "type": "GENERIC",
            "source": "SYSTEM",
            "created_at": "2026-11-29T02:30:13Z",
            "content": json.dumps(
                {
                    "status": "added",
                    "name": "good-worker",
                    "model_display_name": "Gemini 4 Hydrogen (XHigh)",
                    "conversation_id": w_ok,
                }
            ),
        },
        {
            "step_index": 5,
            "type": "GENERIC",
            "source": "SYSTEM",
            "created_at": "2026-11-29T02:30:14Z",
            "content": '{"members":[]}',
        },
        {
            "step_index": 6,
            "type": "GENERIC",
            "source": "SYSTEM",
            "created_at": "2026-11-29T02:30:15Z",
            "content": '{"status":"killed","name":"old-worker"}',
        },
    ]
    _write_transcript(coord_dir, steps)
    parsed = backfill.parse_conversation(
        coord_dir, conversations_dir=tmp_path / "conversations"
    )
    assert parsed is not None
    dispatched = parsed["conversation"]["dispatched_subagents"]
    assert len(dispatched) == 1
    assert dispatched[0]["id"] == w_ok
    assert dispatched[0]["role"] == "good-worker"


def test_backfill_missing_only_preserves_other_stubs_and_updates_stale(tmp_path: Path):
    brain_dir = tmp_path / "brain"
    db_file = tmp_path / "analytics.db"
    init_db(db_file)

    other_root = "11111111-1111-1111-1111-111111111111"
    other_stub = "22222222-2222-2222-2222-222222222222"
    stale_id = "33333333-3333-3333-3333-333333333333"

    now_dt = datetime.now(timezone.utc)
    stale_db_iso = (now_dt - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    fresh_iso = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    fresh_ts = now_dt.timestamp()

    # Create stale conversation transcript on disk with fresh mtime
    _write_transcript(
        brain_dir / stale_id,
        [
            {
                "step_index": 0,
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "created_at": fresh_iso,
                "content": "Updated stale title",
            },
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "source": "MODEL",
                "created_at": fresh_iso,
                "content": "Updated reply",
            },
        ],
        mtime=fresh_ts,
    )

    with get_db_connection(db_file) as conn:
        conn.execute(
            """
            INSERT INTO conversations (
                id, title, model_name, created_at, updated_at, total_steps, total_tokens
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (other_root, "Other Root", "Gemini 3.8 Flash (High)", fresh_iso, fresh_iso, 1, 50),
        )
        conn.execute(
            """
            INSERT INTO conversations (
                id, title, parent_id, root_id, depth, subagent_role, total_steps
            ) VALUES (?, ?, ?, ?, 1, 'StubWorker', 0)
            """,
            (other_stub, "[StubWorker] Other Root", other_root, other_root),
        )
        conn.execute(
            """
            INSERT INTO conversations (
                id, title, model_name, created_at, updated_at, total_steps, total_tokens
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (stale_id, "Old Stale Title", "Gemini 3.8 Flash (High)", stale_db_iso, stale_db_iso, 1, 10),
        )
        conn.commit()

    with patch(
        "context_monitor.quota.discover_language_server_credentials",
        return_value=(None, None),
    ):
        backfill.run_backfill(brain_dir=brain_dir, db_path=db_file, missing_only=True)

    with get_db_connection(db_file) as conn:
        stub_row = conn.execute(
            "SELECT id FROM conversations WHERE id = ?", (other_stub,)
        ).fetchone()
        assert stub_row is not None
        stale_row = conn.execute(
            "SELECT title, total_steps FROM conversations WHERE id = ?", (stale_id,)
        ).fetchone()
        assert stale_row["title"] == "Updated stale title"
        assert stale_row["total_steps"] == 2
