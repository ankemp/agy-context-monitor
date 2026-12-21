from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path
from unittest.mock import patch

from context_monitor.db import get_db_connection, init_db, invalidate_rollups_sync_cache
from scripts.backfill_analytics import parse_conversation, run_backfill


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


def _write_transcript(brain_dir: Path, cid: str, rows: list[dict]) -> Path:
    p = brain_dir / cid / ".system_generated" / "logs" / "transcript.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    return p


def test_parse_conversation_ignores_inherited_lineage_and_scopes_model_transitions(tmp_path: Path) -> None:
    brain_dir = tmp_path / "brain"
    convs_dir = tmp_path / "conversations"
    parent_cid = "11111111-1111-4111-8111-111111111111"
    orig_sub_cid = "22222222-2222-4222-8222-222222222222"
    fork_cid = "33333333-3333-4333-8333-333333333333"

    _write_fork_parent_ref(convs_dir, fork_cid, orig_sub_cid, fork_step=2)
    _write_transcript(
        brain_dir,
        fork_cid,
        [
            {
                "step_index": 1,
                "type": "SYSTEM_MESSAGE",
                "source": "system",
                "created_at": "2026-12-11T15:00:00Z",
                "content": f"[Message] timestamp=2026-12-11T15:00:00Z sender={parent_cid} (recorded on the board as #1 for @worker-1)",
            },
            {
                "step_index": 2,
                "type": "USER_INPUT",
                "source": "user",
                "created_at": "2026-12-11T15:00:05Z",
                "content": "<USER_SETTINGS_CHANGE>\nThe user changed setting `Model Selection` from None to Gemini 2.5 Flash.\n</USER_SETTINGS_CHANGE>\nold",
            },
            {
                "step_index": 3,
                "type": "USER_INPUT",
                "source": "user",
                "created_at": "2026-12-21T17:00:00Z",
                "content": "<USER_SETTINGS_CHANGE>\nThe user changed setting `Model Selection` from Gemini 2.5 Flash to Gemini 3.1 Pro.\n</USER_SETTINGS_CHANGE>\nnew",
            },
        ],
    )

    parsed = parse_conversation(brain_dir / fork_cid, conversations_dir=convs_dir)
    conv = parsed["conversation"]
    assert conv["parent_id"] is None
    assert conv["subagent_role"] is None
    assert conv["models_used"] == "Gemini 3.1 Pro"
    assert conv["model_name"] == "Gemini 3.1 Pro"


def test_incremental_backfill_include_children_heals_stolen_subagent_and_skips_prefork_brain_sub(tmp_path: Path) -> None:
    db_file = tmp_path / "inc_backfill.db"
    init_db(db_file)
    brain_dir = tmp_path / "brain"
    convs_dir = tmp_path / "conversations"

    parent_cid = "aaaaaaaa-1111-4111-8111-111111111111"
    fork_cid = "bbbbbbbb-2222-4222-8222-222222222222"
    stolen_sub_cid = "cccccccc-3333-4333-8333-333333333333"
    brain_prefork_sub_cid = "dddddddd-4444-4444-8444-444444444444"

    with get_db_connection(db_file) as conn:
        conn.execute("INSERT INTO conversations (id, title, model_name, root_id, depth) VALUES (?, 'Parent', 'Gemini 3.1 Pro', ?, 0)", (parent_cid, parent_cid))
        conn.execute("INSERT INTO conversations (id, title, model_name, root_id, depth) VALUES (?, 'Fork', 'Gemini 3.1 Pro', ?, 0)", (fork_cid, fork_cid))
        conn.execute(
            "INSERT INTO conversations (id, title, parent_id, root_id, depth, invoking_step_index, subagent_role) VALUES (?, 'Stolen', ?, ?, 1, 2, 'Researcher')",
            (stolen_sub_cid, fork_cid, fork_cid),
        )
        conn.commit()

    _write_fork_parent_ref(convs_dir, fork_cid, parent_cid, fork_step=3)
    _write_transcript(
        brain_dir,
        fork_cid,
        [
            {"step_index": 1, "type": "USER_INPUT", "source": "user", "created_at": "2026-12-11T15:00:00Z", "content": "orig"},
            {"step_index": 4, "type": "USER_INPUT", "source": "user", "created_at": "2026-12-21T17:00:00Z", "content": "branch"},
        ],
    )
    sub_meta_dir = brain_dir / fork_cid / ".system_generated" / "subagents"
    sub_meta_dir.mkdir(parents=True, exist_ok=True)
    (sub_meta_dir / f"{brain_prefork_sub_cid}.json").write_text(
        json.dumps({"conversationId": brain_prefork_sub_cid, "spawnStepIndex": 2, "subagentDescriptor": {"role": "Old"}}),
        encoding="utf-8",
    )
    _write_transcript(
        brain_dir,
        brain_prefork_sub_cid,
        [{"step_index": 1, "type": "USER_INPUT", "source": "user", "created_at": "2026-12-11T15:00:10Z", "content": "old sub"}],
    )
    _write_transcript(
        brain_dir,
        stolen_sub_cid,
        [{"step_index": 1, "type": "USER_INPUT", "source": "user", "created_at": "2026-12-11T15:00:15Z", "content": "stolen sub"}],
    )

    with patch("context_monitor.quota.discover_language_server_credentials", return_value=(None, None)):
        run_backfill(
            brain_dir=brain_dir,
            conversation_id=fork_cid,
            include_children=True,
            db_path=db_file,
            conversations_dir=convs_dir,
            force=True,
        )

    with get_db_connection(db_file) as conn:
        assert conn.execute("SELECT id FROM conversations WHERE id = ?", (brain_prefork_sub_cid,)).fetchone() is None
        stolen = conn.execute("SELECT parent_id, root_id, subagent_role FROM conversations WHERE id = ?", (stolen_sub_cid,)).fetchone()
        assert stolen["parent_id"] == parent_cid
        assert stolen["root_id"] == parent_cid
        assert stolen["subagent_role"] == "Researcher"


def test_missing_only_backfill_heals_out_of_batch_stolen_subagents_both_restored_and_unbound(tmp_path: Path) -> None:
    db_file = tmp_path / "missing_only.db"
    init_db(db_file)
    brain_dir = tmp_path / "brain"
    convs_dir = tmp_path / "conversations"

    parent_cid = "eeeeeeee-1111-4111-8111-111111111111"
    fork_valid_cid = "ffffffff-2222-4222-8222-222222222222"
    stolen_restored_cid = "12121212-3333-4333-8333-333333333333"
    fork_bad_parent_cid = "34343434-4444-4444-8444-444444444444"
    stolen_unbound_cid = "56565656-5555-4555-8555-555555555555"

    # Seed DB with stolen subagents already synced in the future so --missing-only skips them (out of data_by_id)
    with get_db_connection(db_file) as conn:
        conn.execute("INSERT INTO conversations (id, title, model_name, root_id, depth, updated_at) VALUES (?, 'Parent', 'Gemini 3.1 Pro', ?, 0, '2099-01-01T00:00:00Z')", (parent_cid, parent_cid))
        conn.execute("INSERT INTO conversations (id, title, model_name, root_id, depth, updated_at) VALUES (?, 'Fork1', 'Gemini 3.1 Pro', ?, 0, '2026-12-10T00:00:00Z')", (fork_valid_cid, fork_valid_cid))
        conn.execute("INSERT INTO conversations (id, title, model_name, root_id, depth, updated_at) VALUES (?, 'Fork2', 'Gemini 3.1 Pro', ?, 0, '2026-12-10T00:00:00Z')", (fork_bad_parent_cid, fork_bad_parent_cid))
        conn.execute(
            "INSERT INTO conversations (id, title, parent_id, root_id, depth, invoking_step_index, updated_at) VALUES (?, 'Stolen1', ?, ?, 1, 2, '2099-01-01T00:00:00Z')",
            (stolen_restored_cid, fork_valid_cid, fork_valid_cid),
        )
        conn.execute(
            "INSERT INTO conversations (id, title, parent_id, root_id, depth, invoking_step_index, updated_at) VALUES (?, 'Stolen2', ?, ?, 1, 2, '2099-01-01T00:00:00Z')",
            (stolen_unbound_cid, fork_bad_parent_cid, fork_bad_parent_cid),
        )
        conn.commit()

    _write_fork_parent_ref(convs_dir, fork_valid_cid, parent_cid, fork_step=3)
    _write_fork_parent_ref(convs_dir, fork_bad_parent_cid, "not_a_valid_id", fork_step=3)

    now_ts = time.time()
    for fcid in (fork_valid_cid, fork_bad_parent_cid):
        p = _write_transcript(
            brain_dir,
            fcid,
            [
                {"step_index": 1, "type": "USER_INPUT", "source": "user", "created_at": "2026-12-11T15:00:00Z", "content": "orig"},
                {"step_index": 4, "type": "USER_INPUT", "source": "user", "created_at": "2026-12-21T17:00:00Z", "content": "branch"},
            ],
        )
        os.utime(p, (now_ts, now_ts))

    with patch("context_monitor.quota.discover_language_server_credentials", return_value=(None, None)):
        run_backfill(
            brain_dir=brain_dir,
            db_path=db_file,
            conversations_dir=convs_dir,
            missing_only=True,
        )

    with get_db_connection(db_file) as conn:
        s1 = conn.execute("SELECT parent_id, root_id, depth FROM conversations WHERE id = ?", (stolen_restored_cid,)).fetchone()
        assert s1["parent_id"] == parent_cid
        assert s1["root_id"] == parent_cid
        assert s1["depth"] == 1

        s2 = conn.execute("SELECT parent_id, root_id, depth FROM conversations WHERE id = ?", (stolen_unbound_cid,)).fetchone()
        assert s2["parent_id"] is None
        assert s2["root_id"] == stolen_unbound_cid
        assert s2["depth"] == 0
