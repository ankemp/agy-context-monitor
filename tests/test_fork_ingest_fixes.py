from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path

from context_monitor.db import get_db_connection, init_db, invalidate_rollups_sync_cache
from context_monitor.html_report import generate_html_report
from scripts.ingest import (
    _sync_stale_fleet_children,
    analyze_transcript,
    generate_context_usage_report,
    sync_to_sqlite,
)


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


def _encode_ld(field_num: int, payload: bytes) -> bytes:
    return _encode_varint((field_num << 3) | 2) + _encode_varint(len(payload)) + payload


def _write_fork_parent_ref(
    convs_dir: Path,
    cid: str,
    parent_cid: str,
    fork_step: int,
    *,
    gen_models: list[tuple[int, str, str]] | None = None,
) -> None:
    convs_dir.mkdir(parents=True, exist_ok=True)
    blob = (
        _encode_varint((2 << 3) | 0)
        + _encode_varint(fork_step)
        + _encode_ld(6, parent_cid.encode("utf-8"))
    )
    conn = sqlite3.connect(convs_dir / f"{cid}.db")
    conn.execute("CREATE TABLE parent_references (idx INTEGER PRIMARY KEY, data BLOB)")
    conn.execute("INSERT INTO parent_references (idx, data) VALUES (0, ?)", (blob,))
    if gen_models:
        conn.execute("CREATE TABLE gen_metadata (idx INTEGER PRIMARY KEY, data BLOB, size INTEGER DEFAULT 0)")
        for idx, (step_idx, model_slug, display_name) in enumerate(gen_models):
            f1 = _encode_ld(19, model_slug.encode("utf-8")) + _encode_ld(21, display_name.encode("utf-8"))
            gm_blob = _encode_ld(1, f1) + _encode_ld(2, _encode_varint(step_idx))
            conn.execute("INSERT INTO gen_metadata (idx, data, size) VALUES (?, ?, ?)", (idx, gm_blob, len(gm_blob)))
    conn.commit()
    conn.close()


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")


def test_ingest_fork_ignores_inherited_lineage_scopes_transitions_and_bounds_report_shares(tmp_path: Path) -> None:
    convs_dir = tmp_path / "conversations"
    parent_cid = "11111111-1111-4111-8111-111111111111"
    orig_sub_cid = "22222222-2222-4222-8222-222222222222"
    fork_cid = "33333333-3333-4333-8333-333333333333"
    prefork_dispatched = "99999999-9999-4999-8999-999999999999"

    _write_fork_parent_ref(convs_dir, fork_cid, orig_sub_cid, fork_step=3)

    tx = tmp_path / "transcript.jsonl"
    _write_jsonl(
        tx,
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
                "content": "<USER_SETTINGS_CHANGE>\nThe user changed setting `Model Selection` from None to Gemini 2.5 Flash.\n</USER_SETTINGS_CHANGE>\n" + ("a" * 10_000),
            },
            {
                "step_index": 3,
                "type": "GENERIC",
                "source": "tool",
                "created_at": "2026-12-11T15:00:08Z",
                "content": "Created the following subagent: " + json.dumps({"conversationId": prefork_dispatched}),
            },
            {
                "step_index": 4,
                "type": "USER_INPUT",
                "source": "user",
                "created_at": "2026-12-21T17:00:00Z",
                "content": "<USER_SETTINGS_CHANGE>\nThe user changed setting `Model Selection` from Gemini 2.5 Flash to Gemini 3.1 Pro.\n</USER_SETTINGS_CHANGE>\nhi",
            },
            {
                "step_index": 5,
                "type": "PLANNER_RESPONSE",
                "source": "assistant",
                "created_at": "2026-12-21T17:00:05Z",
                "content": "done",
                "input_tokens": 50_000,
                "output_tokens": 50,
            },
        ],
    )

    analysis = analyze_transcript(tx, cid=fork_cid, conversations_dir=convs_dir)
    # 1. Must NOT inherit subagent parent_id or swarm role from inherited step 1 SYSTEM_MESSAGE
    assert analysis["parent_id"] is None
    assert "subagent_role" not in analysis
    # 2. Inherited subagent dispatch keeps descriptive detail (matching backfill) without stealing ownership
    assert analysis["dispatched_subagents"] == []
    assert "1 subagent" in analysis["steps"][2]["detail"]
    # 3. model_transitions must match own_steps only (no pre-fork Gemini 2.5 Flash)
    assert analysis["models_used"] == ["Gemini 3.1 Pro"]
    assert analysis["model_transitions"] == ["Gemini 3.1 Pro"]

    # 4. Markdown report category shares must sum to <= 100.5% (not ~11,000%) and log own total_steps (2)
    md = generate_context_usage_report(fork_cid, analysis["latest_model"], 512_000, analysis)
    assert "across 2 logged steps" in md
    pcts = [float(m) for m in re.findall(r"\|\s*([0-9]+\.[0-9]+)%\s*\|", md)]
    assert pcts and all(p <= 100.0 for p in pcts)
    assert sum(pcts) <= 100.5

    # 5. HTML report stacked capacity bar widths must stay <= active_pct (never overflow)
    html = generate_html_report(fork_cid, analysis["latest_model"], 512_000, analysis)
    active_pct = (analysis["active_context_tokens"] / 512_000) * 100.0
    segment_widths = [
        float(m)
        for m in re.findall(r'style="width:\s*([0-9.]+)%;\s*background-color:\s*#', html)
    ]
    assert segment_widths and sum(segment_widths) <= active_pct + 0.5


def test_sync_to_sqlite_native_model_fallback_scopes_fork_models_to_own_steps(tmp_path: Path) -> None:
    db_file = tmp_path / "native_fallback.db"
    init_db(db_file)
    convs_dir = tmp_path / "conversations"
    parent_cid = "66666666-6666-4666-8666-666666666666"
    fork_cid = "77777777-7777-4777-8777-777777777777"

    _write_fork_parent_ref(
        convs_dir,
        fork_cid,
        parent_cid,
        fork_step=2,
        gen_models=[
            (2, "gemini-2.5-flash", "Gemini 2.5 Flash"),
            (4, "gemini-3.1-pro", "Gemini 3.1 Pro"),
        ],
    )
    tx = tmp_path / "tx.jsonl"
    _write_jsonl(
        tx,
        [
            {"step_index": 1, "type": "USER_INPUT", "source": "user", "created_at": "2026-12-11T15:00:00Z", "content": "old"},
            {"step_index": 2, "type": "PLANNER_RESPONSE", "source": "assistant", "created_at": "2026-12-11T15:00:05Z", "content": "old r", "input_tokens": 5000, "output_tokens": 50},
            {"step_index": 3, "type": "USER_INPUT", "source": "user", "created_at": "2026-12-21T17:00:00Z", "content": "new"},
            {"step_index": 4, "type": "PLANNER_RESPONSE", "source": "assistant", "created_at": "2026-12-21T17:00:05Z", "content": "new r", "input_tokens": 6000, "output_tokens": 60},
        ],
    )
    # Analyze without conversations_dir so has_explicit_model=False, then sync_to_sqlite runs native fallback
    analysis = analyze_transcript(tx, cid=fork_cid, conversations_dir=tmp_path / "empty")
    analysis["forked_from_id"] = parent_cid
    analysis["fork_step_index"] = 2
    sync_to_sqlite(fork_cid, "Gemini 3.1 Pro", analysis, db_path=db_file, conversations_dir=convs_dir)

    with get_db_connection(db_file) as conn:
        row = conn.execute("SELECT model_name, models_used FROM conversations WHERE id = ?", (fork_cid,)).fetchone()
        assert row["model_name"] == "Gemini 3.1 Pro"
        assert row["models_used"] == "Gemini 3.1 Pro"


def test_sync_stale_fleet_children_forwards_conversations_dir_and_skips_synced_zero_own_step_fork(tmp_path: Path) -> None:
    db_file = tmp_path / "fleet.db"
    init_db(db_file)
    brain_dir = tmp_path / "brain"
    convs_dir = tmp_path / "conversations"

    parent_cid = "44444444-4444-4444-8444-444444444444"
    child_cid = "55555555-5555-4555-8555-555555555555"
    _write_fork_parent_ref(convs_dir, child_cid, parent_cid, fork_step=2)

    child_tx = brain_dir / child_cid / ".system_generated" / "logs" / "transcript.jsonl"
    _write_jsonl(
        child_tx,
        [
            {"step_index": 1, "type": "USER_INPUT", "source": "user", "created_at": "2026-12-11T15:00:00Z", "content": "inherited 1", "est_tokens": 200},
            {"step_index": 2, "type": "PLANNER_RESPONSE", "source": "assistant", "created_at": "2026-12-11T15:00:05Z", "content": "inherited 2", "est_tokens": 300, "input_tokens": 5000, "output_tokens": 300},
        ],
    )

    with get_db_connection(db_file) as conn:
        conn.execute("INSERT INTO conversations (id, title, model_name, root_id, depth) VALUES (?, 'Parent', 'Gemini 3.1 Pro', ?, 0)", (parent_cid, parent_cid))
        conn.execute(
            "INSERT INTO conversations (id, title, parent_id, root_id, depth, total_steps) VALUES (?, 'Child Stub', ?, ?, 1, 0)",
            (child_cid, parent_cid, parent_cid),
        )
        conn.commit()

        # First sync picks up child stub and forwards conversations_dir so fork_step_index=2 is detected
        synced1 = _sync_stale_fleet_children(
            conn, root_id=parent_cid, current_cid=parent_cid, brain_dir=brain_dir, conversations_dir=convs_dir
        )
        assert synced1 == 1
        row = conn.execute("SELECT forked_from_id, fork_step_index, total_steps FROM conversations WHERE id = ?", (child_cid,)).fetchone()
        assert row["forked_from_id"] == parent_cid
        assert row["fork_step_index"] == 2
        assert row["total_steps"] == 0

        # Second sync with unchanged transcript must NOT re-parse the 0-own-step fork (max_step_index is 2, not None)
        synced2 = _sync_stale_fleet_children(
            conn, root_id=parent_cid, current_cid=parent_cid, brain_dir=brain_dir, conversations_dir=convs_dir
        )
        assert synced2 == 0
