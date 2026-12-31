from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

from context_monitor.db import get_db_connection, init_db
from context_monitor.formats import BlockParser, format_block_storage_content
from scripts import backfill_analytics, ingest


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


def _write_fork_parent_ref(
    convs_dir: Path, cid: str, parent_cid: str, fork_step: int
) -> None:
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


def _fetch_tool_execs(conn: sqlite3.Connection, cid: str) -> list[dict]:
    rows = conn.execute(
        """
        SELECT step_index, call_id, tool_name, command_line, exit_code, is_error,
               is_verify_cmd, is_inherited
        FROM tool_executions
        WHERE conversation_id = ?
        ORDER BY step_index, call_id
        """,
        (cid,),
    ).fetchall()
    return [dict(r) for r in rows]


def _fetch_workflow_metrics(conn: sqlite3.Connection, cid: str) -> dict | None:
    row = conn.execute(
        "SELECT * FROM workflow_metrics WHERE conversation_id = ?",
        (cid,),
    ).fetchone()
    return dict(row) if row is not None else None


def _build_synthetic_set(brain_dir: Path, convs_dir: Path) -> tuple[str, str, str]:
    root_cid = "11111111-1111-4111-8111-111111111111"
    gf_cid = "22222222-2222-4222-8222-222222222222"
    fork_cid = "33333333-3333-4333-8333-333333333333"

    task_id = "11111111-1111-4111-8111-111111111111/task-7"
    root_rows = [
        {
            "step_index": 0,
            "type": "USER_INPUT",
            "source": "user",
            "created_at": "2026-12-20T10:00:00Z",
            "content": "<USER_REQUEST>Implement feature X</USER_REQUEST>",
        },
        {
            "step_index": 1,
            "type": "PLANNER_RESPONSE",
            "source": "assistant",
            "created_at": "2026-12-20T10:00:30Z",
            "content": "Writing plan first",
            "tool_calls": [
                {
                    "name": "write_file",
                    "args": {
                        "Path": f"/Users/test/.gemini/antigravity/brain/{root_cid}/implementation_plan.md",
                        "Content": "# Plan\n- step 1\n",
                    },
                },
                {
                    "name": "invoke_subagent",
                    "args": {
                        "TypeName": "codebase-reality-goldfish",
                        "Role": "Reality Reviewer",
                        "Prompt": "Review plan",
                    },
                },
            ],
        },
        {
            "step_index": 2,
            "type": "GENERIC",
            "source": "tool",
            "created_at": "2026-12-20T10:00:31Z",
            "content": "Created file implementation_plan.md",
        },
        {
            "step_index": 3,
            "type": "GENERIC",
            "source": "tool",
            "created_at": "2026-12-20T10:00:32Z",
            "content": f"Started subagent conversation_id: {gf_cid}",
        },
        {
            "step_index": 4,
            "type": "PLANNER_RESPONSE",
            "source": "assistant",
            "created_at": "2026-12-20T10:01:00Z",
            "content": "Interrupted call before user input",
            "tool_calls": [
                {
                    "name": "run_command",
                    "args": {"CommandLine": "git status"},
                }
            ],
        },
        {
            "step_index": 5,
            "type": "USER_INPUT",
            "source": "user",
            "created_at": "2026-12-20T10:01:30Z",
            "content": "<USER_REQUEST>Proceed</USER_REQUEST>",
        },
        {
            "step_index": 6,
            "type": "PLANNER_RESPONSE",
            "source": "assistant",
            "created_at": "2026-12-20T10:02:00Z",
            "content": "Editing repo file",
            "tool_calls": [
                "not-a-dict-skipped-by-block-parser",
                {
                    "name": "edit_file",
                    "args": {
                        "Path": "/Users/test/Workspace/demo/app.py",
                        "Target": "a = 1",
                        "Replacement": "a = 2",
                    },
                },
                {
                    "name": "read_board",
                    "args": {},
                },
            ],
        },
        {
            "step_index": 7,
            "type": "GENERIC",
            "source": "tool",
            "created_at": "2026-12-20T10:02:02Z",
            "content": "Edited app.py",
        },
        {
            "step_index": 8,
            "type": "GENERIC",
            "source": "tool",
            "created_at": "2026-12-20T10:02:03Z",
            "content": "No messages",
        },
        {
            "step_index": 9,
            "type": "PLANNER_RESPONSE",
            "source": "assistant",
            "created_at": "2026-12-20T10:02:10Z",
            "content": "Running tests",
            "tool_calls": [
                {
                    "name": "run_command",
                    "args": {"CommandLine": "pytest -q"},
                },
                {
                    "name": "run_command",
                    "args": {"CommandLine": "ruff check app.py"},
                },
            ],
        },
        {
            "step_index": 10,
            "type": "GENERIC",
            "source": "tool",
            "created_at": "2026-12-20T10:02:20Z",
            "content": "FAILED test_app.py\nCommand exited with code 1.",
        },
        {
            "step_index": 11,
            "type": "GENERIC",
            "source": "tool",
            "created_at": "2026-12-20T10:02:21Z",
            "content": f"Tool is running as a background task with task id: {task_id}",
        },
        {
            "step_index": 12,
            "type": "SYSTEM_MESSAGE",
            "source": "system",
            "created_at": "2026-12-20T10:02:35Z",
            "content": (
                f'[Message] sender=task content=Task id "{task_id}" '
                "finished with result:\nDuration: 14s\nCommand exited with code 0."
            ),
        },
        {
            "step_index": 13,
            "type": "USER_INPUT",
            "source": "user",
            "created_at": "2026-12-20T10:03:00Z",
            "content": "<USER_REQUEST>Still failing with an error on line 4</USER_REQUEST>",
        },
        {
            "step_index": 14,
            "type": "USER_INPUT",
            "source": "user",
            "created_at": "2026-12-20T10:03:30Z",
            "content": "<USER_REQUEST>Looks good, ship it</USER_REQUEST>",
        },
    ]

    gf_rows = [
        {
            "step_index": 0,
            "type": "USER_INPUT",
            "source": "user",
            "created_at": "2026-12-20T10:00:35Z",
            "content": "<USER_REQUEST>Review plan</USER_REQUEST>",
        },
        {
            "step_index": 1,
            "type": "PLANNER_RESPONSE",
            "source": "assistant",
            "created_at": "2026-12-20T10:00:50Z",
            "content": "Sending verdict",
            "tool_calls": [
                {
                    "name": "send_message",
                    "args": {
                        "Recipient": root_cid,
                        "Message": (
                            "## Findings\n"
                            "- **[Blocker]** Missing edge case\n"
                            "- **[Major]** Stale line reference\n"
                        ),
                    },
                }
            ],
        },
        {
            "step_index": 2,
            "type": "GENERIC",
            "source": "tool",
            "created_at": "2026-12-20T10:00:51Z",
            "content": "Message sent",
        },
    ]

    fork_rows = [
        {
            "step_index": 0,
            "type": "USER_INPUT",
            "source": "user",
            "created_at": "2026-12-20T10:00:00Z",
            "content": "<USER_REQUEST>Parent task</USER_REQUEST>",
        },
        {
            "step_index": 1,
            "type": "PLANNER_RESPONSE",
            "source": "assistant",
            "created_at": "2026-12-20T10:00:10Z",
            "content": "Inherited edit",
            "tool_calls": [
                {
                    "name": "edit_file",
                    "args": {
                        "Path": "/Users/test/Workspace/demo/inherited.py",
                        "Target": "x = 1",
                        "Replacement": "x = 2",
                    },
                }
            ],
        },
        {
            "step_index": 2,
            "type": "GENERIC",
            "source": "tool",
            "created_at": "2026-12-20T10:00:12Z",
            "content": "Edited inherited.py",
        },
        {
            "step_index": 3,
            "type": "USER_INPUT",
            "source": "user",
            "created_at": "2026-12-20T10:05:00Z",
            "content": "<USER_REQUEST>Forked follow-up</USER_REQUEST>",
        },
        {
            "step_index": 4,
            "type": "PLANNER_RESPONSE",
            "source": "assistant",
            "created_at": "2026-12-20T10:05:20Z",
            "content": "Running pytest in fork",
            "tool_calls": [
                {
                    "name": "run_command",
                    "args": {"CommandLine": "pytest tests/test_fork.py"},
                }
            ],
        },
        {
            "step_index": 5,
            "type": "GENERIC",
            "source": "tool",
            "created_at": "2026-12-20T10:05:30Z",
            "content": "Command exited with code 0.",
        },
    ]

    _write_transcript(brain_dir, root_cid, root_rows)
    _write_transcript(brain_dir, gf_cid, gf_rows)
    _write_transcript(brain_dir, fork_cid, fork_rows)
    _write_fork_parent_ref(convs_dir, fork_cid, root_cid, fork_step=2)
    return root_cid, gf_cid, fork_cid


def test_backfill_matches_ingest_parity(tmp_path: Path) -> None:
    brain_dir = tmp_path / "brain"
    convs_dir = tmp_path / "conversations"
    root_cid, gf_cid, fork_cid = _build_synthetic_set(brain_dir, convs_dir)

    ingest_db = tmp_path / "ingest.db"
    backfill_db = tmp_path / "backfill.db"
    init_db(ingest_db)
    init_db(backfill_db)

    with patch.object(ingest, "DEFAULT_DB_PATH", ingest_db):
        for cid in (root_cid, gf_cid, fork_cid):
            tp = brain_dir / cid / ".system_generated" / "logs" / "transcript.jsonl"
            analysis = ingest.analyze_transcript(
                tp, cid=cid, conversations_dir=convs_dir
            )
            assert analysis is not None
            ingest.sync_to_sqlite(
                cid,
                analysis.get("model_name") or "default",
                analysis,
                db_path=ingest_db,
                sync_children=False,
                brain_dir=brain_dir,
                conversations_dir=convs_dir,
            )

    backfill_analytics.run_backfill(
        brain_dir=brain_dir,
        force=True,
        db_path=backfill_db,
        conversations_dir=convs_dir,
    )

    with get_db_connection(ingest_db) as ic, get_db_connection(backfill_db) as bc:
        for cid in (root_cid, gf_cid, fork_cid):
            assert _fetch_tool_execs(bc, cid) == _fetch_tool_execs(ic, cid)
            assert _fetch_workflow_metrics(bc, cid) == _fetch_workflow_metrics(ic, cid)

        # Spot-check key invariants on root, goldfish, and fork
        root_wm = _fetch_workflow_metrics(bc, root_cid)
        assert root_wm is not None
        assert root_wm["first_repo_edit_step"] == 6
        assert root_wm["has_plan_artifact"] == 1
        assert root_wm["swarm_tool_calls"] == 1
        assert root_wm["post_edit_user_turns"] == 2
        assert root_wm["post_edit_defects"] == 1
        assert root_wm["post_edit_approvals"] == 1
        assert root_wm["verify_cmds"] == 2
        assert root_wm["verify_passes"] == 1
        assert root_wm["verify_fails"] == 1
        assert root_wm["first_verify_passed"] == 0

        root_tools = {t["call_id"]: t for t in _fetch_tool_execs(bc, root_cid)}
        # Raw enumerate(tool_calls) skips index 0 (non-dict) -> edit_file is 6_1, read_board is 6_2
        assert "6_1" in root_tools
        assert "6_2" in root_tools
        assert root_tools["4_0"]["exit_code"] is None
        assert root_tools["4_0"]["is_error"] == 0
        assert root_tools["9_0"]["exit_code"] == 1
        assert root_tools["9_0"]["is_error"] == 1
        assert root_tools["9_0"]["is_verify_cmd"] == 1
        assert root_tools["9_1"]["exit_code"] == 0
        assert root_tools["9_1"]["is_error"] == 0
        assert root_tools["9_1"]["is_verify_cmd"] == 1

        gf_wm = _fetch_workflow_metrics(bc, gf_cid)
        assert gf_wm is not None
        assert gf_wm["goldfish_verdict"] == "blocked"
        assert gf_wm["goldfish_blockers"] == 1
        assert gf_wm["goldfish_majors"] == 1
        assert gf_wm["pre_edit_pairing_seconds"] == 0.0
        assert gf_wm["post_edit_pairing_seconds"] == 0.0

        fork_wm = _fetch_workflow_metrics(bc, fork_cid)
        assert fork_wm is not None
        assert fork_wm["first_repo_edit_step"] is None
        assert fork_wm["verify_cmds"] == 1
        assert fork_wm["verify_passes"] == 1
        assert fork_wm["first_verify_passed"] == 1


def test_workflow_roi_only_db_backfill_and_idempotency(tmp_path: Path) -> None:
    db_file = tmp_path / "analytics.db"
    init_db(db_file)

    root_cid = "aaaa1111-1111-4111-8111-111111111111"
    gf_cid = "bbbb2222-2222-4222-8222-222222222222"
    task_id = "aaaa1111-1111-4111-8111-111111111111/task-99"

    root_steps = [
        {
            "step_index": 0,
            "type": "USER_INPUT",
            "created_at": "2026-12-20T09:00:00Z",
            "content": "<USER_REQUEST>Inherited prompt</USER_REQUEST>",
        },
        {
            "step_index": 1,
            "type": "USER_INPUT",
            "created_at": "2026-12-20T10:00:00Z",
            "content": "<USER_REQUEST>Build feature</USER_REQUEST>",
        },
        {
            "step_index": 2,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-20T10:00:30Z",
            "content": "Editing",
            "tool_calls": [
                {
                    "name": "write_file",
                    "args": {
                        "Path": f"/Users/test/.gemini/antigravity/brain/{root_cid}/implementation_plan.md",
                        "Content": "# plan",
                    },
                },
                {
                    "name": "edit_file",
                    "args": {
                        "Path": "/Users/test/Workspace/demo/mod.py",
                        "Target": "x",
                        "Replacement": "y",
                    },
                },
            ],
        },
        {
            "step_index": 3,
            "type": "GENERIC",
            "created_at": "2026-12-20T10:00:31Z",
            "content": "Created implementation_plan.md",
        },
        {
            "step_index": 4,
            "type": "GENERIC",
            "created_at": "2026-12-20T10:00:32Z",
            "content": "Edited mod.py",
        },
        {
            "step_index": 5,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-20T10:01:00Z",
            "content": "Testing",
            "tool_calls": [
                {"name": "run_command", "args": {"CommandLine": "pytest tests/"}},
                {"name": "run_command", "args": {"CommandLine": "npm run lint"}},
            ],
        },
        {
            "step_index": 6,
            "type": "GENERIC",
            "created_at": "2026-12-20T10:01:10Z",
            "content": "Command exited with code 1.",
        },
        {
            "step_index": 7,
            "type": "GENERIC",
            "created_at": "2026-12-20T10:01:11Z",
            "content": f"Tool is running as a background task with task id: {task_id}",
        },
        {
            "step_index": 8,
            "type": "SYSTEM_MESSAGE",
            "created_at": "2026-12-20T10:01:25Z",
            "content": f'Task id "{task_id}" finished with result:\nCommand exited with code 0.',
        },
        {
            "step_index": 9,
            "type": "USER_INPUT",
            "created_at": "2026-12-20T10:02:00Z",
            "content": "<USER_REQUEST>Looks good, merge it</USER_REQUEST>",
        },
    ]

    gf_steps = [
        {
            "step_index": 0,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-20T10:00:10Z",
            "content": "Verdict",
            "tool_calls": [
                {
                    "name": "send_message",
                    "args": {
                        "Recipient": root_cid,
                        "Message": "## Findings\nLGTM\n",
                    },
                }
            ],
        }
    ]

    parser = BlockParser()
    with get_db_connection(db_file) as conn:
        conn.execute(
            """
            INSERT INTO conversations (id, title, created_at, updated_at, root_id, depth)
            VALUES (?, 'Root', '2026-12-20T10:00:00Z', '2026-12-20T10:02:00Z', ?, 0)
            """,
            (root_cid, root_cid),
        )
        conn.execute(
            """
            INSERT INTO conversations (id, title, created_at, updated_at, parent_id, root_id, depth, subagent_type)
            VALUES (?, 'GF', '2026-12-20T10:00:10Z', '2026-12-20T10:00:12Z', ?, ?, 1, 'codebase-reality-goldfish')
            """,
            (gf_cid, root_cid, root_cid),
        )
        for s in root_steps:
            conn.execute(
                """
                INSERT INTO steps (conversation_id, step_index, created_at, step_type, characters, est_tokens, thinking_tokens, is_inherited)
                VALUES (?, ?, ?, ?, 100, 26, 0, ?)
                """,
                (root_cid, s["step_index"], s["created_at"], s["type"], 1 if s["step_index"] == 0 else 0),
            )
            for b in parser.parse_step(s, s["step_index"]):
                conn.execute(
                    """
                    INSERT INTO transcript_blocks (conversation_id, step_index, block_type, content, block_hash, call_id)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (root_cid, b.step_index, b.kind.value, format_block_storage_content(b), b.hash, b.call_id),
                )
        for s in gf_steps:
            conn.execute(
                """
                INSERT INTO steps (conversation_id, step_index, created_at, step_type, characters, est_tokens, thinking_tokens, is_inherited)
                VALUES (?, ?, ?, ?, 80, 20, 0, 0)
                """,
                (gf_cid, s["step_index"], s["created_at"], s["type"]),
            )
            for b in parser.parse_step(s, s["step_index"]):
                conn.execute(
                    """
                    INSERT INTO transcript_blocks (conversation_id, step_index, block_type, content, block_hash, call_id)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (gf_cid, b.step_index, b.kind.value, format_block_storage_content(b), b.hash, b.call_id),
                )

        # Pre-populate tool_executions with call_id=NULL, exit_code=NULL, is_verify_cmd=0
        conn.executemany(
            """
            INSERT INTO tool_executions (conversation_id, step_index, tool_name, target_path, command_line, exit_code, is_error, is_inherited, call_id, is_verify_cmd)
            VALUES (?, ?, ?, ?, ?, NULL, 0, 0, NULL, 0)
            """,
            [
                (root_cid, 2, "write_file", f"/Users/test/.gemini/antigravity/brain/{root_cid}/implementation_plan.md", None),
                (root_cid, 2, "edit_file", "/Users/test/Workspace/demo/mod.py", None),
                (root_cid, 5, "run_command", None, "pytest tests/"),
                (root_cid, 5, "run_command", None, "npm run lint"),
            ],
        )
        conn.commit()

        # First run
        stats1 = backfill_analytics.backfill_workflow_metrics_from_db(conn)
        assert stats1["conversations_updated"] == 2

        tools1 = _fetch_tool_execs(conn, root_cid)
        by_cmd = {t["command_line"]: t for t in tools1 if t["command_line"]}
        assert by_cmd["pytest tests/"]["call_id"] == "5_0"
        assert by_cmd["pytest tests/"]["exit_code"] == 1
        assert by_cmd["pytest tests/"]["is_error"] == 1
        assert by_cmd["pytest tests/"]["is_verify_cmd"] == 1
        assert by_cmd["npm run lint"]["call_id"] == "5_1"
        assert by_cmd["npm run lint"]["exit_code"] == 0
        assert by_cmd["npm run lint"]["is_error"] == 0
        assert by_cmd["npm run lint"]["is_verify_cmd"] == 1

        wm1 = _fetch_workflow_metrics(conn, root_cid)
        assert wm1 is not None
        assert wm1["first_repo_edit_step"] == 2
        assert wm1["has_plan_artifact"] == 1
        assert wm1["post_edit_user_turns"] == 1
        assert wm1["post_edit_approvals"] == 1
        assert wm1["verify_cmds"] == 2
        assert wm1["verify_passes"] == 1
        assert wm1["verify_fails"] == 1
        assert wm1["first_verify_passed"] == 0

        gf_wm1 = _fetch_workflow_metrics(conn, gf_cid)
        assert gf_wm1 is not None
        assert gf_wm1["goldfish_verdict"] == "pass"
        assert gf_wm1["pre_edit_pairing_seconds"] == 0.0
        assert gf_wm1["post_edit_pairing_seconds"] == 0.0

        # Second run must be idempotent
        backfill_analytics.backfill_workflow_metrics_from_db(conn)
        assert _fetch_tool_execs(conn, root_cid) == tools1
        assert _fetch_workflow_metrics(conn, root_cid) == wm1
        assert _fetch_workflow_metrics(conn, gf_cid) == gf_wm1

    # CLI --workflow-roi-only must not scan JSONL brain dir
    with patch.object(backfill_analytics, "parse_conversation") as mock_parse:
        proc = subprocess.run(
            [
                sys.executable,
                str(Path(backfill_analytics.__file__)),
                "--workflow-roi-only",
                "--db-path",
                str(db_file),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        mock_parse.assert_not_called()


def test_correlate_git_standalone_cli(tmp_path: Path) -> None:
    db_file = tmp_path / "analytics.db"
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    f = repo / "app.py"
    f.write_text("print('hi')\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "feat: add app"], cwd=repo, check=True, capture_output=True)

    # Do NOT pre-call init_db: verify --correlate-git calls init_db() itself
    with patch.object(backfill_analytics, "parse_conversation") as mock_parse:
        proc = subprocess.run(
            [
                sys.executable,
                str(Path(backfill_analytics.__file__)),
                "--correlate-git",
                "--git-days",
                "90",
                "--db-path",
                str(db_file),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        mock_parse.assert_not_called()

    with get_db_connection(db_file) as conn:
        tables = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        assert "git_session_correlations" in tables


def test_parse_conversation_preserves_pending_tool_calls_and_guards_bg_tasks(
    tmp_path: Path,
) -> None:
    cid = "eeee5555-5555-4555-8555-555555555555"
    task_id = f"{cid}/task-2"
    _write_transcript(
        tmp_path,
        cid,
        [
            {
                "step_index": 0,
                "type": "USER_INPUT",
                "source": "user",
                "created_at": "2026-12-20T10:00:00Z",
                "content": "<USER_REQUEST>Run tools</USER_REQUEST>",
            },
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "source": "assistant",
                "created_at": "2026-12-20T10:00:05Z",
                "content": "",
                "tool_calls": [
                    {"name": "run_command", "args": {"CommandLine": "pytest slow/"}},
                    {"name": "manage_task", "args": {"Action": "status", "TaskId": task_id}},
                ],
            },
            {
                "step_index": 2,
                "type": "EPHEMERAL_MESSAGE",
                "source": "system",
                "created_at": "2026-12-20T10:00:06Z",
                "content": "Context: 4.2%",
            },
            {
                "step_index": 3,
                "type": "SYSTEM_MESSAGE",
                "source": "system",
                "created_at": "2026-12-20T10:00:07Z",
                "content": "[Message] sender=other content=hi",
            },
            {
                "step_index": 4,
                "type": "GENERIC",
                "source": "tool",
                "created_at": "2026-12-20T10:00:08Z",
                "content": f"Tool is running as a background task with task id: {task_id}",
            },
            {
                "step_index": 5,
                "type": "GENERIC",
                "source": "tool",
                "created_at": "2026-12-20T10:00:09Z",
                "content": f"Tool is running as a background task with task id: {task_id}",
            },
            {
                "step_index": 6,
                "type": "SYSTEM_MESSAGE",
                "source": "system",
                "created_at": "2026-12-20T10:00:20Z",
                "content": f'Task id "{task_id}" finished with result:\nCommand exited with code 3.',
            },
        ],
    )
    parsed = backfill_analytics.parse_conversation(tmp_path / cid)
    assert parsed is not None
    by_call = {t["call_id"]: t for t in parsed["tool_executions"]}
    assert by_call["1_0"]["exit_code"] == 3
    assert by_call["1_0"]["is_error"] == 1
    assert by_call["1_1"]["exit_code"] is None


def test_backfill_workflow_metrics_duplicate_cmds_bg_order_and_non_send_message(
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "analytics.db"
    init_db(db_file)
    root_cid = "ffff1111-1111-4111-8111-111111111111"
    gf_cid = "ffff2222-2222-4222-8222-222222222222"
    bg_tid = f"{root_cid}/task-42"

    root_steps = [
        {
            "step_index": 0,
            "type": "USER_INPUT",
            "created_at": "2026-12-20T10:00:00Z",
            "content": "<USER_REQUEST>Run tests</USER_REQUEST>",
        },
        # Earlier reused bg_tid completion BEFORE tool_result at step 8
        {
            "step_index": 1,
            "type": "SYSTEM_MESSAGE",
            "created_at": "2026-12-20T10:00:05Z",
            "content": f'Task id "{bg_tid}" finished with result:\nCommand exited with code 1.',
        },
        # Duplicate identical run_command calls in step 5
        {
            "step_index": 5,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-20T10:00:10Z",
            "content": "",
            "tool_calls": [
                {"name": "run_command", "args": {"CommandLine": "pytest"}},
                {"name": "run_command", "args": {"CommandLine": "pytest"}},
                {"name": "run_command", "args": {"CommandLine": "pytest slow/"}},
            ],
        },
        {
            "step_index": 6,
            "type": "GENERIC",
            "created_at": "2026-12-20T10:00:11Z",
            "content": "Command exited with code 0.",
        },
        {
            "step_index": 7,
            "type": "GENERIC",
            "created_at": "2026-12-20T10:00:12Z",
            "content": "Command exited with code 1.",
        },
        {
            "step_index": 8,
            "type": "GENERIC",
            "created_at": "2026-12-20T10:00:13Z",
            "content": f"Tool is running as a background task with task id: {bg_tid}",
        },
        # Later completion AFTER step 8 with exit code 0
        {
            "step_index": 9,
            "type": "SYSTEM_MESSAGE",
            "created_at": "2026-12-20T10:00:30Z",
            "content": f'Task id "{bg_tid}" finished with result:\nCommand exited with code 0.',
        },
    ]

    gf_steps = [
        {
            "step_index": 0,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-20T10:00:10Z",
            "content": "",
            "tool_calls": [
                {
                    "name": "post_message",
                    "args": {
                        "Message": "## Findings\n- **[Blocker]** fake blocker from post_message",
                    },
                }
            ],
        }
    ]

    parser = BlockParser()
    with get_db_connection(db_file) as conn:
        conn.execute(
            """
            INSERT INTO conversations (id, title, created_at, updated_at, root_id, depth)
            VALUES (?, 'Root', '2026-12-20T10:00:00Z', '2026-12-20T10:00:30Z', ?, 0)
            """,
            (root_cid, root_cid),
        )
        conn.execute(
            """
            INSERT INTO conversations (id, title, created_at, updated_at, parent_id, root_id, depth, subagent_type)
            VALUES (?, 'GF', '2026-12-20T10:00:10Z', '2026-12-20T10:00:12Z', ?, ?, 1, 'codebase-reality-goldfish')
            """,
            (gf_cid, root_cid, root_cid),
        )
        for s in root_steps:
            conn.execute(
                """
                INSERT INTO steps (conversation_id, step_index, created_at, step_type, characters, est_tokens, thinking_tokens, is_inherited)
                VALUES (?, ?, ?, ?, 100, 26, 0, 0)
                """,
                (root_cid, s["step_index"], s["created_at"], s["type"]),
            )
            for b in parser.parse_step(s, s["step_index"]):
                conn.execute(
                    """
                    INSERT INTO transcript_blocks (conversation_id, step_index, block_type, content, block_hash, call_id)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (root_cid, b.step_index, b.kind.value, format_block_storage_content(b), b.hash, b.call_id),
                )
        for s in gf_steps:
            conn.execute(
                """
                INSERT INTO steps (conversation_id, step_index, created_at, step_type, characters, est_tokens, thinking_tokens, is_inherited)
                VALUES (?, ?, ?, ?, 80, 20, 0, 0)
                """,
                (gf_cid, s["step_index"], s["created_at"], s["type"]),
            )
            for b in parser.parse_step(s, s["step_index"]):
                conn.execute(
                    """
                    INSERT INTO transcript_blocks (conversation_id, step_index, block_type, content, block_hash, call_id)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (gf_cid, b.step_index, b.kind.value, format_block_storage_content(b), b.hash, b.call_id),
                )

        conn.executemany(
            """
            INSERT INTO tool_executions (conversation_id, step_index, tool_name, target_path, command_line, exit_code, is_error, is_inherited, call_id, is_verify_cmd)
            VALUES (?, ?, ?, ?, ?, NULL, 0, 0, NULL, 0)
            """,
            [
                (root_cid, 5, "run_command", None, "pytest"),
                (root_cid, 5, "run_command", None, "pytest"),
                (root_cid, 5, "run_command", None, "pytest slow/"),
                (gf_cid, 0, "post_message", None, None),
            ],
        )
        conn.commit()

        backfill_analytics.backfill_workflow_metrics_from_db(conn)
        tools = {t["call_id"]: t for t in _fetch_tool_execs(conn, root_cid)}
        assert tools["5_0"]["exit_code"] == 0
        assert tools["5_0"]["is_error"] == 0
        assert tools["5_1"]["exit_code"] == 1
        assert tools["5_1"]["is_error"] == 1
        # Must pick step 9 completion (exit_code=0), NOT step 1 completion (exit_code=1)
        assert tools["5_2"]["exit_code"] == 0
        assert tools["5_2"]["is_error"] == 0

        # post_message must NOT be mistaken for send_message Goldfish verdict
        gf_wm = _fetch_workflow_metrics(conn, gf_cid)
        assert gf_wm is not None
        assert gf_wm["goldfish_verdict"] == "aborted"
        assert gf_wm["goldfish_blockers"] == 0


def test_correlate_git_with_missing_only_runs_full_backfill(tmp_path: Path) -> None:
    import os

    db_file = tmp_path / "analytics.db"
    (tmp_path / ".gemini" / "antigravity" / "brain").mkdir(parents=True)
    script_path = Path(backfill_analytics.__file__)
    env = {**os.environ, "HOME": str(tmp_path)}
    # Run with --correlate-git --missing-only: must invoke run_backfill (which prints the backfill header)
    # as well as correlate_all_projects (which prints "Git correlation complete:").
    proc_both = subprocess.run(
        [
            sys.executable,
            str(script_path),
            "--correlate-git",
            "--missing-only",
            "--db-path",
            str(db_file),
        ],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert proc_both.returncode == 0, proc_both.stderr
    assert "Git correlation complete:" in proc_both.stdout
    assert "Database Location" in proc_both.stdout

    # Standalone --correlate-git --git-days 90 must still skip run_backfill.
    proc_git_only = subprocess.run(
        [
            sys.executable,
            str(script_path),
            "--correlate-git",
            "--git-days",
            "90",
            "--db-path",
            str(db_file),
        ],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert proc_git_only.returncode == 0, proc_git_only.stderr
    assert "Git correlation complete:" in proc_git_only.stdout
    assert "Database Location" not in proc_git_only.stdout

