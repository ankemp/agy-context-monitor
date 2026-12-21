import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

import ingest  # noqa: E402
from context_monitor.db import get_db_connection, init_db  # noqa: E402


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row) + "\n")


def _make_child_transcript(
    brain_dir: Path,
    cid: str,
    *,
    parent_id: str,
    steps: int = 2,
    input_tokens: int = 12000,
    output_tokens: int = 600,
    start_ts: str = "2026-12-04T19:10:00Z",
    end_ts: str = "2026-12-04T19:11:00Z",
    extra_rows: list[dict] | None = None,
) -> Path:
    tx_path = brain_dir / cid / ".system_generated" / "logs" / "transcript_full.jsonl"
    rows: list[dict] = [
        {
            "step_index": 0,
            "source": "SYSTEM_SDK",
            "type": "SYSTEM_MESSAGE",
            "status": "DONE",
            "created_at": start_ts,
            "content": f"[Message] sender={parent_id} content=Please audit the spec.",
        }
    ]
    for idx in range(1, steps + 1):
        ts = end_ts if idx == steps else start_ts
        rows.append(
            {
                "step_index": idx,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": ts,
                "content": f"Audit response step {idx}",
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
            }
        )
    if extra_rows:
        rows.extend(extra_rows)
    _write_jsonl(tx_path, rows)
    return tx_path


def _make_parent_transcript(
    brain_dir: Path,
    parent_id: str,
    *,
    subagent_id: str,
    worker_id: str,
) -> Path:
    tx_path = (
        brain_dir / parent_id / ".system_generated" / "logs" / "transcript_full.jsonl"
    )
    rows = [
        {
            "step_index": 0,
            "source": "USER",
            "type": "USER_INPUT",
            "status": "DONE",
            "created_at": "2026-12-04T19:00:00Z",
            "content": "Review the design spec and run swarm workers.",
        },
        {
            "step_index": 1,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": "2026-12-04T19:00:05Z",
            "content": "Dispatching auditor and worker.",
            "input_tokens": 20000,
            "output_tokens": 400,
            "tool_calls": [
                {
                    "id": "call-sub-1",
                    "name": "invoke_subagent",
                    "args": {
                        "TypeName": '"strategic-zoom-out-goldfish"',
                        "Role": '"Strategic Zoom-Out Auditor"',
                        "Model": '"neon"',
                        "Prompt": '"Audit the spec."',
                    },
                },
                {
                    "id": "call-swarm-1",
                    "name": "swarm",
                    "args": {
                        "action": '"add"',
                        "name": '"endless-economy"',
                        "model": '"Gemini 4 Hydrogen (High)"',
                        "brief": '"Implement economy updates."',
                    },
                },
            ],
        },
        {
            "step_index": 2,
            "source": "TOOL",
            "type": "GENERIC",
            "status": "DONE",
            "created_at": "2026-12-04T19:00:06Z",
            "content": (
                "Created the following subagent:\n"
                + json.dumps(
                    {
                        "conversationId": subagent_id,
                        "logAbsoluteUri": f"file://{brain_dir}/{subagent_id}/.system_generated/logs/transcript.jsonl",
                    }
                )
            ),
        },
        {
            "step_index": 3,
            "source": "TOOL",
            "type": "GENERIC",
            "status": "DONE",
            "created_at": "2026-12-04T19:00:07Z",
            "content": (
                "Created At: 2026-12-04T13:00:06-06:00\n"
                "Completed At: 2026-12-04T13:00:07-06:00\n"
                + json.dumps(
                    {
                        "status": "added",
                        "name": "endless-economy",
                        "model": "gemini-4-hydrogen-high",
                        "model_display_name": "Gemini 4 Hydrogen (High)",
                        "conversation_id": worker_id,
                    }
                )
            ),
        },
    ]
    _write_jsonl(tx_path, rows)
    return tx_path


def test_parent_sync_ingests_unhooked_subagent_and_swarm_worker(tmp_path):
    brain_dir = tmp_path / "brain"
    db_path = tmp_path / "analytics.db"
    parent_id = "11111111-1111-4111-8111-111111111111"
    auditor_id = "22222222-2222-4222-8222-222222222222"
    worker_id = "33333333-3333-4333-8333-333333333333"

    parent_tx = _make_parent_transcript(
        brain_dir, parent_id, subagent_id=auditor_id, worker_id=worker_id
    )
    _make_child_transcript(
        brain_dir,
        auditor_id,
        parent_id=parent_id,
        steps=2,
        input_tokens=30000,
        output_tokens=1500,
    )
    _make_child_transcript(
        brain_dir,
        worker_id,
        parent_id=parent_id,
        steps=3,
        input_tokens=25000,
        output_tokens=1000,
    )

    analysis = ingest.analyze_transcript(str(parent_tx), cid=parent_id)
    ingest.sync_to_sqlite(
        parent_id,
        analysis.get("latest_model", ingest.DEFAULT_MODEL),
        analysis,
        attach_profile=False,
        db_path=db_path,
        conversations_dir=tmp_path / "conversations",
        brain_dir=brain_dir,
    )

    conn = get_db_connection(db_path)
    try:
        rows = {
            r["id"]: dict(r)
            for r in conn.execute(
                "SELECT id, parent_id, root_id, subagent_role, subagent_type, total_steps, billed_cost, billed_input_tokens, billed_output_tokens FROM conversations"
            ).fetchall()
        }
    finally:
        conn.close()

    assert set(rows.keys()) == {parent_id, auditor_id, worker_id}

    auditor = rows[auditor_id]
    assert auditor["parent_id"] == parent_id
    assert auditor["root_id"] == parent_id
    assert auditor["subagent_role"] == "Strategic Zoom-Out Auditor"
    assert auditor["subagent_type"] == "strategic-zoom-out-goldfish"
    assert auditor["total_steps"] == 3
    assert auditor["billed_input_tokens"] == 60000
    assert auditor["billed_output_tokens"] == 3000
    assert auditor["billed_cost"] > 0.0

    worker = rows[worker_id]
    assert worker["parent_id"] == parent_id
    assert worker["root_id"] == parent_id
    assert worker["subagent_role"] == "endless-economy"
    assert worker["subagent_type"] == "worker"
    assert worker["total_steps"] == 4
    assert worker["billed_input_tokens"] == 75000
    assert worker["billed_output_tokens"] == 3000
    assert worker["billed_cost"] > 0.0

    # Fleet rollup computed after child sync reflects all 3 agents and summed cost
    assert analysis["fleet_agent_count"] == 3
    expected_fleet_cost = (
        rows[parent_id]["billed_cost"] + auditor["billed_cost"] + worker["billed_cost"]
    )
    assert abs(analysis["fleet_cost"] - expected_fleet_cost) < 1e-6


def test_stale_fleet_child_sync_skips_fresh_children_and_updates_when_appended(
    tmp_path, monkeypatch
):
    brain_dir = tmp_path / "brain"
    db_path = tmp_path / "analytics.db"
    parent_id = "44444444-4444-4444-8444-444444444444"
    auditor_id = "55555555-5555-4555-8555-555555555555"
    worker_id = "66666666-6666-4666-8666-666666666666"

    parent_tx = _make_parent_transcript(
        brain_dir, parent_id, subagent_id=auditor_id, worker_id=worker_id
    )
    _make_child_transcript(
        brain_dir, auditor_id, parent_id=parent_id, steps=1, input_tokens=10000
    )
    _make_child_transcript(
        brain_dir, worker_id, parent_id=parent_id, steps=1, input_tokens=10000
    )

    # First sync ingests both children
    parent_analysis = ingest.analyze_transcript(str(parent_tx), cid=parent_id)
    ingest.sync_to_sqlite(
        parent_id,
        parent_analysis.get("latest_model", ingest.DEFAULT_MODEL),
        parent_analysis,
        attach_profile=False,
        db_path=db_path,
        conversations_dir=tmp_path / "conversations",
        brain_dir=brain_dir,
    )

    # Second sync with unchanged children should NOT re-parse any child
    parsed_cids: list[str] = []
    real_analyze = ingest.analyze_transcript

    def spy_analyze(path, cid=None, **kwargs):
        parsed_cids.append(cid)
        return real_analyze(path, cid=cid, **kwargs)

    monkeypatch.setattr(ingest, "analyze_transcript", spy_analyze)

    ingest.sync_to_sqlite(
        parent_id,
        parent_analysis.get("latest_model", ingest.DEFAULT_MODEL),
        parent_analysis,
        attach_profile=False,
        db_path=db_path,
        conversations_dir=tmp_path / "conversations",
        brain_dir=brain_dir,
    )
    assert parsed_cids == []

    # Append a new step to worker only -> only worker should be re-parsed
    _make_child_transcript(
        brain_dir,
        worker_id,
        parent_id=parent_id,
        steps=2,
        input_tokens=15000,
        end_ts="2026-12-04T19:15:00Z",
    )
    ingest.sync_to_sqlite(
        parent_id,
        parent_analysis.get("latest_model", ingest.DEFAULT_MODEL),
        parent_analysis,
        attach_profile=False,
        db_path=db_path,
        conversations_dir=tmp_path / "conversations",
        brain_dir=brain_dir,
    )
    assert parsed_cids == [worker_id]

    conn = get_db_connection(db_path)
    try:
        worker_steps = conn.execute(
            "SELECT total_steps, billed_input_tokens FROM conversations WHERE id = ?",
            (worker_id,),
        ).fetchone()
    finally:
        conn.close()
    assert worker_steps["total_steps"] == 3
    assert worker_steps["billed_input_tokens"] == 30000


def test_stale_fleet_child_sync_respects_zero_time_budget(tmp_path):
    brain_dir = tmp_path / "brain"
    db_path = tmp_path / "analytics.db"
    init_db(db_path)
    conn = get_db_connection(db_path)
    try:
        synced = ingest._sync_stale_fleet_children(
            conn,
            root_id="77777777-7777-4777-8777-777777777777",
            current_cid="77777777-7777-4777-8777-777777777777",
            brain_dir=brain_dir,
            time_budget_sec=0.0,
        )
    finally:
        conn.close()
    assert synced == 0
