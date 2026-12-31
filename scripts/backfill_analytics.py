#!/usr/bin/env -S uv run --no-project
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""
Antigravity Historical Analytics Back-Fill Script
-------------------------------------------------
Scans all past conversation transcripts in ~/.gemini/antigravity/brain/,
extracts structured analytics (including context efficiency, developer velocity,
thinking tokens, and redundant reads), and populates the centralized SQLite database.
"""

import os
import sys
import json
import re
import sqlite3
import time
from pathlib import Path
from datetime import datetime, timezone
from typing import Any

# Import db layer
_root = Path(__file__).resolve().parent.parent
if str(_root / "src") not in sys.path:
    sys.path.insert(0, str(_root / "src"))

from context_monitor.db import (  # noqa: E402
    DEFAULT_DB_PATH,
    WORKFLOW_METRICS_UPSERT_SQL,
    build_workflow_metrics_row,
    ensure_rollups_synced,
    get_db_connection,
    init_db,
    refresh_conversation_rollups,
    upsert_workflow_metrics,
)
from context_monitor.git_correlation import correlate_all_projects  # noqa: E402
from context_monitor.fork import extract_native_fork_info  # noqa: E402
from context_monitor.formats import BlockParser, format_block_storage_content  # noqa: E402
from context_monitor.pricing import (  # noqa: E402
    DEFAULT_MODEL,
    extract_model_switch,
    extract_native_step_tokens,
    get_model_context_limit,
    recompute_step_costs,
    resolve_subagent_model,
)
from context_monitor.subagent import (  # noqa: E402
    apply_native_step_models_fallback,
    apply_step_model_switch,
    discover_brain_dispatched_subagents,
    extract_invoked_subagent_ids,
    extract_native_step_models,
    extract_parent_id_from_message,
    extract_subagent_specs,
    extract_swarm_specs,
    extract_swarm_worker_role_from_message,
    is_manage_subagents_output,
    is_subagent_dispatch_output,
    is_swarm_add_tool_call,
    is_swarm_dispatch_output,
    is_valid_subagent_id,
    parse_manage_subagents_output,
    parse_swarm_add_output,
    upsert_dispatched_subagent_stubs,
)
from context_monitor.project import (  # noqa: E402
    ProjectTracker,
    backfill_db_projects,
    load_project_registry,
    resolve_project_name,
)
from context_monitor.quota import sync_and_get_quota_state  # noqa: E402
from context_monitor.timings import (  # noqa: E402
    compute_edit_phase_timings,
    compute_session_timings,
)
from context_monitor.tools import (  # noqa: E402
    COMMAND_ACTION_TOOLS,
    EDIT_ACTION_TOOLS,
    count_edited_lines,
    extract_tool_target_path,
)
from context_monitor.velocity import compute_active_velocity  # noqa: E402
from context_monitor.workflow_roi import (  # noqa: E402
    SWARM_COORDINATION_TOOLS,
    classify_user_turn,
    extract_background_task_id,
    extract_send_message_text,
    is_brain_artifact_path,
    is_plan_exec_path,
    is_verify_command,
    parse_background_task_completion,
    parse_goldfish_verdict,
    parse_tool_result_outcome,
    summarize_verify_outcomes,
)

CHARS_PER_TOKEN = 3.8


def extract_file_basename(content: str) -> str:
    m = re.search(r"File Path:\s*`?(?:file://)?([^`\r\n]+)`?", content)
    if m:
        return Path(m.group(1).strip()).name
    return "File view"


def extract_system_message_detail(content: str) -> str:
    m_task = re.search(r"sender=([^\s]+)", content)
    m_code = re.search(r"exited with code (\d+)", content)
    sender = m_task.group(1).split("/")[-1] if m_task else "Task"
    code = f"(exit {m_code.group(1)})" if m_code else ""
    lines = [
        line.strip()
        for line in content.splitlines()
        if line.strip()
        and not line.strip().startswith("<")
        and not line.strip().startswith("The following")
        and not line.strip().startswith("[Message]")
    ]
    snippet = lines[0][:40] if lines else ""
    return f"{sender} {code} {snippet}".strip()


def detect_model_from_transcript(transcript_path: Path) -> tuple[str, str, int]:
    first_model = DEFAULT_MODEL
    latest_model = DEFAULT_MODEL
    found_first = False
    try:
        with open(transcript_path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if not line.strip():
                    continue
                try:
                    step = json.loads(line)
                except Exception:
                    continue
                if step.get("type") == "USER_INPUT":
                    content = step.get("content", "")
                    switched_model = extract_model_switch(content)
                    if switched_model:
                        if not found_first:
                            first_model = switched_model
                            found_first = True
                        latest_model = switched_model
    except Exception:
        pass

    max_tokens = get_model_context_limit(latest_model)
    return first_model, latest_model, max_tokens


def classify_phase(step_type: str, tool_name: str) -> str:
    """Categorizes a step into one of 4 development phases."""
    s_upper = step_type.upper()
    t_lower = tool_name.lower() if tool_name else ""

    if t_lower in (
        "view_file",
        "read_file",
        "grep_search",
        "find_by_name",
        "list_dir",
        "search_web",
        "read_url_content",
        "read_resource",
        "list_resources",
    ) or s_upper in (
        "VIEW_FILE",
        "READ_FILE",
        "GREP_SEARCH",
        "FIND",
        "LIST_DIRECTORY",
        "SEARCH_WEB",
        "READ_URL_CONTENT",
    ):
        return "discovery"

    if t_lower in (
        "write_to_file",
        "write_file",
        "edit_file",
        "replace_file_content",
        "multi_replace_file_content",
        "generate_image",
        "create_or_update_file",
        "push_files",
    ) or s_upper in ("CODE_ACTION", "GENERATE_IMAGE", "WRITE_FILE", "EDIT_FILE"):
        return "execution"

    if (
        t_lower
        in (
            "run_command",
            "manage_task",
            "command_status",
            "invoke_subagent",
            "send_message",
            "manage_subagents",
        )
        or t_lower.startswith("mcp")
        or s_upper in ("RUN_COMMAND", "INVOKE_SUBAGENT", "SYSTEM_MESSAGE")
    ):
        return "verification"

    return "reasoning"


def _find_transcript_path(conv_dir: Path) -> Path | None:
    """Returns the primary transcript JSONL path inside a brain conversation directory."""
    for candidate, require_non_empty in (
        (conv_dir / ".system_generated" / "logs" / "transcript_full.jsonl", True),
        (conv_dir / ".system_generated" / "logs" / "transcript.jsonl", False),
        (conv_dir / "transcript_full.jsonl", True),
        (conv_dir / "transcript.jsonl", False),
    ):
        try:
            if candidate.is_file():
                if not require_non_empty or candidate.stat().st_size > 0:
                    return candidate
        except OSError:
            continue
    return None


def _parse_iso_to_utc_ts(val: str | None) -> float | None:
    """Parses a YYYY-MM-DD or ISO-8601 timestamp string into a UTC epoch timestamp."""
    if not val or not isinstance(val, str):
        return None
    s = val.strip()
    if not s:
        return None
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.timestamp()


def _discover_parent_id_fast(conv_dir: Path, transcript_path: Path | None) -> str | None:
    """Fast O(1) parent ID probe from initial SYSTEM_MESSAGE steps or swarm members.json."""
    if transcript_path is not None:
        try:
            with open(transcript_path, "r", encoding="utf-8", errors="replace") as f:
                for idx, line in enumerate(f):
                    if idx >= 25:
                        break
                    if not line.strip():
                        continue
                    try:
                        step = json.loads(line)
                    except Exception:
                        continue
                    stype = step.get("type", "")
                    if stype == "PLANNER_RESPONSE":
                        break
                    if stype == "SYSTEM_MESSAGE":
                        pid = extract_parent_id_from_message(step.get("content", ""))
                        if pid:
                            return pid
        except OSError:
            pass
    members_path = conv_dir / ".system_generated" / "swarm" / "members.json"
    try:
        if members_path.is_file():
            mdata = json.loads(members_path.read_text(encoding="utf-8"))
            members = mdata.get("members") if isinstance(mdata, dict) else None
            if isinstance(members, dict):
                coord = members.get("coordinator")
                if isinstance(coord, dict):
                    cid = str(
                        coord.get("conversation_id") or coord.get("conversationId") or ""
                    ).strip()
                    if cid and cid != conv_dir.name and is_valid_subagent_id(cid):
                        return cid
    except (OSError, ValueError):
        pass
    return None


def _merge_dispatched_subagent(
    dispatched_subagents: list[dict[str, Any]],
    entry: dict[str, Any],
) -> None:
    """Merges or appends a dispatched subagent/swarm-worker record without duplicating IDs."""
    cid_found = entry.get("id") or entry.get("conversationId")
    if not cid_found or not is_valid_subagent_id(cid_found):
        return
    generic_roles = (None, "", "Autonomous Worker", "Swarm Worker")
    new_role = entry.get("role") or ""
    new_type = entry.get("type") or ""
    new_model = entry.get("model") or ""
    new_step = entry.get("step_index")

    for ds in dispatched_subagents:
        if ds.get("id") != cid_found:
            continue
        cur_role = ds.get("role") or ""
        is_generic_wrapper = new_role.startswith("Swarm Worker (")
        if new_role and (
            cur_role in generic_roles
            or (new_role not in generic_roles and not is_generic_wrapper)
        ):
            ds["role"] = new_role
        if new_type and (ds.get("type") in (None, "", "self") or new_type != "self"):
            ds["type"] = new_type
        if (
            new_model
            and new_model != "inherit"
            and ds.get("model") in (None, "", "inherit")
        ):
            ds["model"] = new_model
        if ds.get("step_index") is None and new_step is not None:
            ds["step_index"] = new_step
        return

    dispatched_subagents.append(
        {
            "id": cid_found,
            "role": new_role or "Autonomous Worker",
            "type": new_type or "self",
            "model": new_model or "inherit",
            "step_index": new_step,
        }
    )


def parse_conversation(
    conv_dir: Path,
    *,
    include_tool_schemas: bool = False,
    conversations_dir: Path | None = None,
) -> dict | None:
    transcript_path = _find_transcript_path(conv_dir)
    if not transcript_path:
        return None

    cid = conv_dir.name
    fork_info = (
        extract_native_fork_info(cid, conversations_dir=conversations_dir)
        if cid
        else None
    )
    forked_from_id = fork_info.forked_from_id if fork_info is not None else None
    fork_step_index = fork_info.fork_step_index if fork_info is not None else None
    first_model = None
    native_step_models = (
        extract_native_step_models(cid, conversations_dir=conversations_dir)
        if cid
        else {}
    )

    steps = []
    tool_execs = []
    pending_tool_calls = []
    pending_bg_tasks: dict[str, dict] = {}
    send_message_texts: list[str] = []
    own_user_inputs: list[tuple[int, str]] = []
    first_repo_edit_step: int | None = None
    has_plan_artifact = 0
    swarm_tool_calls = 0
    seen_files = set()
    parsed_blocks = []
    block_parser = BlockParser()
    title = ""
    start_time = None
    own_start_time = None
    end_time = None
    total_chars = 0
    total_thinking_tokens = 0
    user_prompts = 0
    redundant_reads = 0
    lines_written = 0
    lines_edited = 0
    failed_tool_calls = 0
    registry = load_project_registry()
    project_tracker = ProjectTracker(registry)
    cur_model = DEFAULT_MODEL
    models_used = []
    model_transitions = []
    detected_parent_id = None
    detected_subagent_role: str | None = None
    detected_subagent_type: str | None = None
    seen_planner_response = False
    dispatched_subagents = []
    pending_subagent_specs = []

    with open(transcript_path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            if not line.strip():
                continue
            try:
                step = json.loads(line)
            except Exception:
                continue

            step_idx = step.get("step_index", len(steps))
            is_inherited = (
                fork_step_index is not None and int(step_idx) <= fork_step_index
            )
            parsed_blocks.extend(block_parser.parse_step(step, step_idx))

            source = step.get("source", "UNKNOWN")
            step_type = step.get("type", "UNKNOWN")
            created_at = step.get("created_at", "")
            content = step.get("content", "")
            thinking = step.get("thinking", "")
            tool_calls = step.get("tool_calls", [])
            exit_code = step.get("exit_code")
            is_error = (
                1
                if (
                    step.get("error")
                    or step.get("status") == "ERROR"
                    or (exit_code is not None and exit_code != 0)
                )
                else 0
            )

            # Detect mid-session model switch
            if step_type == "USER_INPUT":
                switched_model = extract_model_switch(content)
                if switched_model:
                    first_model, cur_model = apply_step_model_switch(
                        switched_model,
                        first_model,
                        cur_model,
                        steps,
                        models_used,
                        model_transitions,
                    )

            if step_idx in native_step_models:
                native_m = native_step_models[step_idx]
                first_model, cur_model = apply_step_model_switch(
                    native_m,
                    first_model,
                    cur_model,
                    steps,
                    models_used,
                    model_transitions,
                )

            if content:
                project_tracker.observe_step(step_type, content)

            if is_error and not is_inherited:
                failed_tool_calls += 1

            if created_at:
                if start_time is None:
                    start_time = created_at
                if not is_inherited and own_start_time is None:
                    own_start_time = created_at
                end_time = created_at

            content_len = len(content)
            thinking_len = len(thinking)
            tool_calls_len = len(json.dumps(tool_calls)) if tool_calls else 0
            step_chars = content_len + thinking_len + tool_calls_len
            native_tok = extract_native_step_tokens(step)
            est_tokens = (
                step.get("est_tokens")
                if step.get("est_tokens") is not None
                else (
                    native_tok["output_tokens"]
                    if step_type == "PLANNER_RESPONSE"
                    and "output_tokens" in native_tok
                    else int(step_chars / CHARS_PER_TOKEN)
                )
            )
            step_thinking_tokens = (
                int(thinking_len / CHARS_PER_TOKEN) if thinking_len else 0
            )
            if not is_inherited:
                total_chars += step_chars
                total_thinking_tokens += step_thinking_tokens

            activity = step_type
            tool_or_source = source
            category = step_type
            detail = ""
            primary_tool_name = ""

            if step_type == "PLANNER_RESPONSE":
                seen_planner_response = True
                activity = "Agent Reasoning & Text"
                tool_or_source = "Agent"
                category = "Agent Reasoning & Text"
                if isinstance(tool_calls, list) and tool_calls:
                    pending_tool_calls = []
                    tool_names: list[str] = []

                    # Record tool executions and volume metrics
                    for i, tc in enumerate(tool_calls):
                        if not isinstance(tc, dict):
                            continue
                        call_id = f"{step_idx}_{i}"
                        tc_name = str(tc.get("name") or "")
                        tc_args = (
                            tc.get("args") if isinstance(tc.get("args"), dict) else {}
                        )
                        tool_names.append(tc_name)
                        project_tracker.observe_tool_args(tc_args)

                        raw_cmd = tc_args.get("CommandLine")
                        clean_path = extract_tool_target_path(tc_args)
                        clean_cmd = (
                            str(raw_cmd).strip("\"'")
                            if raw_cmd not in (None, "")
                            else None
                        )
                        if clean_cmd == "":
                            clean_cmd = None

                        # Check redundant file reads
                        if tc_name == "invoke_subagent":
                            if not is_inherited:
                                specs = extract_subagent_specs(tc_args)
                                if not specs:
                                    specs = [
                                        {
                                            "role": "Autonomous Worker",
                                            "type": "self",
                                            "model": "inherit",
                                            "Role": "Autonomous Worker",
                                            "TypeName": "self",
                                            "Model": "inherit",
                                        }
                                    ]
                                pending_subagent_specs.extend(specs)
                        elif is_swarm_add_tool_call(tc_name, tc_args):
                            if not is_inherited:
                                pending_subagent_specs.extend(
                                    extract_swarm_specs(tc_args)
                                )
                        elif tc_name in ("view_file", "read_file") and clean_path:
                            norm_path = clean_path.lower()
                            if norm_path in seen_files:
                                if not is_inherited:
                                    redundant_reads += 1
                            else:
                                seen_files.add(norm_path)
                        elif tc_name in ("write_to_file", "write_file"):
                            if not is_inherited:
                                code = (
                                    tc_args.get("Content")
                                    or tc_args.get("CodeContent")
                                    or ""
                                )
                                lines_written += len(str(code).splitlines())
                        elif tc_name in (
                            "edit_file",
                            "replace_file_content",
                            "multi_replace_file_content",
                        ):
                            if not is_inherited:
                                lines_edited += count_edited_lines(tc_args)

                        mcp_server = None
                        mcp_tool = None
                        stored_tool_name = tc_name

                        if tc_name == "call_mcp_tool":
                            raw_server = tc_args.get("ServerName")
                            raw_tool = tc_args.get("ToolName")
                            server = (
                                str(raw_server).strip("\"'")
                                if raw_server is not None
                                else ""
                            )
                            t_name = (
                                str(raw_tool).strip("\"'")
                                if raw_tool is not None
                                else ""
                            )
                            if server and t_name:
                                mcp_server = server
                                mcp_tool = t_name
                                stored_tool_name = f"mcp:{server}:{t_name}"
                            elif server:
                                mcp_server = server
                        elif tc_name.startswith("mcp_"):
                            parts = tc_name.split("_", 2)
                            mcp_server = parts[1] if len(parts) > 1 else "mcp"
                            mcp_tool = parts[2] if len(parts) > 2 else tc_name
                            stored_tool_name = tc_name

                        if not is_inherited:
                            if clean_path and is_plan_exec_path(clean_path):
                                has_plan_artifact = 1
                            if stored_tool_name in SWARM_COORDINATION_TOOLS:
                                swarm_tool_calls += 1
                            if (
                                first_repo_edit_step is None
                                and stored_tool_name in EDIT_ACTION_TOOLS
                                and not is_brain_artifact_path(clean_path)
                            ):
                                first_repo_edit_step = step_idx
                            if tc_name == "send_message":
                                msg_text = tc_args.get("Message")
                                if isinstance(msg_text, str) and msg_text.strip():
                                    send_message_texts.append(msg_text)

                        te_dict = {
                            "conversation_id": cid,
                            "step_index": step_idx,
                            "call_id": call_id,
                            "tool_name": stored_tool_name,
                            "mcp_server": mcp_server,
                            "mcp_tool": mcp_tool,
                            "target_path": clean_path,
                            "command_line": clean_cmd,
                            "exit_code": None,
                            "is_error": 0,
                            "is_verify_cmd": (
                                1
                                if (
                                    stored_tool_name == "run_command"
                                    and is_verify_command(clean_cmd)
                                )
                                else 0
                            ),
                            "is_inherited": 1 if is_inherited else 0,
                        }
                        tool_execs.append(te_dict)
                        pending_tool_calls.append((tc_name, tc_args, te_dict))
                    primary_tool_name = tool_names[0] if tool_names else ""
                    detail = f"Tools called: {', '.join(tool_names)}"
                else:
                    pending_tool_calls = []
                    clean = re.sub(r"\s+", " ", content).strip()
                    detail = clean[:60] + ("..." if len(clean) > 60 else "")

            elif step_type == "USER_INPUT":
                if not is_inherited:
                    user_prompts += 1
                    own_user_inputs.append((step_idx, content))
                activity = "User Request"
                tool_or_source = "User"
                category = "User Requests"
                pending_tool_calls = []
                clean = re.sub(r"\s+", " ", content).strip()
                detail = clean[:60] + ("..." if len(clean) > 60 else "")
                if not title and clean:
                    title = clean[:50] + ("..." if len(clean) > 50 else "")

            elif step_type == "EPHEMERAL_MESSAGE":
                activity = "Context Bar / Checkpoint"
                tool_or_source = "System"
                category = "System: Ephemeral Injections"
                clean = re.sub(r"\s+", " ", content).strip()
                detail = clean[:50] + ("..." if len(clean) > 50 else "")

            elif step_type == "CHECKPOINT":
                activity = "Context Bar / Checkpoint"
                tool_or_source = "System"
                category = "System: Ephemeral Injections"
                pending_tool_calls = []
                clean = re.sub(r"\s+", " ", content).strip()
                detail = clean[:50] + ("..." if len(clean) > 50 else "")

            elif step_type == "SYSTEM_MESSAGE":
                activity = "Background Task Output"
                tool_or_source = "Task"
                category = "System: Background Task Outputs"
                bg_completion = parse_background_task_completion(content)
                if bg_completion is not None:
                    bg_task_id, bg_exit_code = bg_completion
                    bg_te = pending_bg_tasks.pop(bg_task_id, None)
                    if bg_te is not None:
                        bg_te["exit_code"] = bg_exit_code
                        bg_te["is_error"] = 1 if bg_exit_code not in (None, 0) else 0
                detail = extract_system_message_detail(content)
                if not seen_planner_response and not is_inherited:
                    if not detected_parent_id:
                        cand_parent = extract_parent_id_from_message(content)
                        if cand_parent:
                            detected_parent_id = cand_parent
                    if not detected_subagent_role:
                        swarm_role = extract_swarm_worker_role_from_message(content)
                        if swarm_role:
                            detected_subagent_role = swarm_role
                            detected_subagent_type = "worker"

            elif step_type == "CONVERSATION_HISTORY":
                activity = "History Compaction"
                tool_or_source = "System"
                category = "System: Conversation History"
                pending_tool_calls = []
                detail = "Compacted conversation context"

            elif step_type == "GENERIC" or pending_tool_calls:
                tool_info = (
                    pending_tool_calls.pop(0) if pending_tool_calls else ("", {}, None)
                )
                tool_name = tool_info[0]
                tool_args = tool_info[1]
                te_ref = tool_info[2] if len(tool_info) > 2 else None
                primary_tool_name = tool_name
                if te_ref is not None:
                    out_exit_code, out_is_error = parse_tool_result_outcome(
                        tool_name,
                        content,
                        step_exit_code=exit_code,
                        step_is_error=bool(is_error),
                    )
                    te_ref["exit_code"] = out_exit_code
                    te_ref["is_error"] = out_is_error
                    if out_exit_code is None and tool_name in COMMAND_ACTION_TOOLS:
                        bg_tid = extract_background_task_id(content)
                        if bg_tid:
                            pending_bg_tasks.setdefault(bg_tid, te_ref)

                if (
                    not is_inherited
                    and not is_swarm_dispatch_output(tool_name, content)
                    and is_swarm_add_tool_call(tool_name, tool_args)
                    and pending_subagent_specs
                    and (is_error or "Encountered error" in content)
                ):
                    pending_subagent_specs.pop(0)

                if is_subagent_dispatch_output(tool_name, content):
                    activity = "Subagent Dispatched"
                    tool_or_source = "`invoke_subagent`"
                    category = "Tool Output: `invoke_subagent`"
                    found_cids = extract_invoked_subagent_ids(content)
                    if not is_inherited:
                        if not found_cids and is_error and pending_subagent_specs:
                            pending_subagent_specs.pop(0)

                        for ch_id in found_cids:
                            spec = (
                                pending_subagent_specs.pop(0)
                                if pending_subagent_specs
                                else {}
                            )
                            dispatched_subagents.append(
                                {
                                    "id": ch_id,
                                    "role": spec.get("role")
                                    or spec.get("Role")
                                    or "Autonomous Worker",
                                    "type": spec.get("type")
                                    or spec.get("TypeName")
                                    or "self",
                                    "model": spec.get("model")
                                    or spec.get("Model")
                                    or "inherit",
                                    "step_index": step_idx,
                                }
                            )
                    detail = (
                        f"Dispatched {len(found_cids)} subagent(s)"
                        if found_cids
                        else "Subagent dispatch"
                    )
                elif is_manage_subagents_output(tool_name, content):
                    activity = "Subagent Status"
                    tool_or_source = "`manage_subagents`"
                    category = "Tool Output: `manage_subagents`"
                    parsed_agents = parse_manage_subagents_output(content)
                    if not is_inherited:
                        for pa in parsed_agents:
                            _merge_dispatched_subagent(
                                dispatched_subagents,
                                {
                                    "id": pa.get("id") or pa.get("conversationId"),
                                    "role": pa.get("role", "Autonomous Worker"),
                                    "type": pa.get("type", "self"),
                                    "model": pa.get("model", "inherit"),
                                    "step_index": step_idx,
                                },
                            )
                    detail = (
                        f"Active subagent(s): {len(parsed_agents)}"
                        if parsed_agents
                        else "Manage subagents"
                    )
                elif is_swarm_dispatch_output(tool_name, content):
                    activity = "Subagent Dispatched"
                    tool_or_source = "`swarm`"
                    category = "Tool Output: `swarm`"
                    parsed_workers = parse_swarm_add_output(content)
                    if not is_inherited:
                        if not parsed_workers and is_error and pending_subagent_specs:
                            pending_subagent_specs.pop(0)
                        for pw in parsed_workers:
                            spec = (
                                pending_subagent_specs.pop(0)
                                if pending_subagent_specs
                                else {}
                            )
                            pw_role = pw.get("role") or ""
                            spec_role = spec.get("role") or spec.get("Role") or ""
                            role = (
                                pw_role
                                if pw_role and pw_role != "Swarm Worker"
                                else (spec_role or pw_role or "Swarm Worker")
                            )
                            pw_model = pw.get("model") or ""
                            spec_model = spec.get("model") or spec.get("Model") or ""
                            model = (
                                pw_model
                                if pw_model and pw_model != "inherit"
                                else (spec_model or pw_model or "inherit")
                            )
                            _merge_dispatched_subagent(
                                dispatched_subagents,
                                {
                                    "id": pw["id"],
                                    "role": role,
                                    "type": pw.get("type")
                                    or spec.get("type")
                                    or spec.get("TypeName")
                                    or "worker",
                                    "model": model,
                                    "step_index": step_idx,
                                },
                            )
                    detail = (
                        f"Dispatched {len(parsed_workers)} swarm worker(s)"
                        if parsed_workers
                        else "Swarm dispatch"
                    )
                elif tool_name in ("view_file", "read_file") or "File Path:" in content:
                    activity = "File Content"
                    tool_or_source = f"`{tool_name}`" if tool_name else "`view_file`"
                    category = f"Tool Output: File Contents (`{tool_name}`)" if tool_name else "Tool Output: File Contents (`view_file`)"
                    target = (
                        tool_args.get("Path")
                        or tool_args.get("path")
                        or tool_args.get("TargetFile")
                        or tool_args.get("AbsolutePath")
                        or ""
                    )
                    target = str(target).strip("\"'")
                    if target:
                        detail = f"File: {Path(target).name}"
                    elif tool_args.get("AbsolutePath"):
                        detail = f"File: {Path(str(tool_args['AbsolutePath']).strip('\"\'')).name}"
                    else:
                        detail = f"File: {extract_file_basename(content)}"
                elif tool_name == "run_command" or "The command exited" in content:
                    activity = "Shell Output"
                    tool_or_source = "`run_command`"
                    category = "Tool Output: Shell Execution (`run_command`)"
                    cmd = str(tool_args.get("CommandLine") or "").strip("\"' ")
                    detail = (
                        f"Cmd: {cmd[:40]}..."
                        if len(cmd) > 40
                        else (f"Cmd: {cmd}" if cmd else "Shell stdout/stderr")
                    )
                elif (
                    tool_name == "list_dir"
                    or "Summary: This directory contains" in content
                ):
                    activity = "Directory Listing"
                    tool_or_source = "`list_dir`"
                    category = "Tool Output: Directory Listings (`list_dir`)"
                    dir_path = str(tool_args.get("DirectoryPath") or "").strip("\"' ")
                    detail = (
                        f"Dir: {Path(dir_path).name or dir_path}"
                        if dir_path
                        else "Directory listing"
                    )
                elif tool_name == "find_by_name" or (
                    "Found " in content and "results" in content
                ):
                    activity = "File Search"
                    tool_or_source = "`find_by_name`"
                    category = "Tool Output: File Search (`find_by_name`)"
                    pattern = str(tool_args.get("Pattern") or "").strip("\"' ")
                    detail = f"Pattern: {pattern}" if pattern else "File search"
                elif tool_name == "grep_search" or "LineNumber" in content:
                    activity = "Pattern Search"
                    tool_or_source = "`grep_search`"
                    category = "Tool Output: Pattern Search (`grep_search`)"
                    query = str(tool_args.get("Query") or "").strip("\"' ")
                    detail = f"Grep: {query}" if query else "Ripgrep search"
                elif tool_name in ("write_to_file", "write_file") or "Created file" in content:
                    activity = "File Write"
                    tool_or_source = f"`{tool_name}`" if tool_name else "`write_to_file`"
                    category = f"Tool Output: `{tool_name}`" if tool_name else "Tool Output: `write_to_file`"
                    target = (
                        tool_args.get("TargetFile")
                        or tool_args.get("Path")
                        or tool_args.get("path")
                        or ""
                    )
                    target = str(target).strip("\"'")
                    detail = (
                        f"File: {Path(target).name}" if target else "Write confirmation"
                    )
                elif (
                    tool_name in ("replace_file_content", "edit_file", "multi_replace_file_content")
                    or "The following changes were made" in content
                ):
                    activity = "File Edit"
                    tool_or_source = f"`{tool_name}`" if tool_name else "`replace_file_content`"
                    category = f"Tool Output: `{tool_name}`" if tool_name else "Tool Output: `replace_file_content`"
                    target = (
                        tool_args.get("TargetFile")
                        or tool_args.get("Path")
                        or tool_args.get("path")
                        or ""
                    )
                    target = str(target).strip("\"'")
                    detail = (
                        f"Edit: {Path(target).name}" if target else "Edit diff block"
                    )
                elif tool_name == "call_mcp_tool" or tool_name.startswith("mcp_"):
                    srv = str(tool_args.get("ServerName") or "").strip("\"' ")
                    t_n = str(tool_args.get("ToolName") or tool_name or "").strip("\"' ")
                    activity = f"MCP: {srv}/{t_n}" if srv else f"MCP: {t_n}"
                    tool_or_source = f"`{t_n}`"
                    category = "Tool Output: MCP Tools"
                    clean = re.sub(r"\s+", " ", content).strip()
                    detail = clean[:60] + ("..." if len(clean) > 60 else "")
                else:
                    activity = f"Tool: {tool_name}" if tool_name else "Generic Output"
                    tool_or_source = f"`{tool_name}`" if tool_name else "Tool"
                    category = "Tool Output: Other"
                    clean = re.sub(r"\s+", " ", content).strip()
                    detail = clean[:60] + ("..." if len(clean) > 60 else "")
            else:
                pending_tool_calls = []
                activity = step_type
                tool_or_source = source
                category = step_type
                clean = re.sub(r"\s+", " ", content).strip()
                detail = clean[:60] + ("..." if len(clean) > 60 else "")

            phase = classify_phase(step_type, primary_tool_name)

            step_record = {
                "conversation_id": cid,
                "step_index": step_idx,
                "created_at": created_at,
                "source": source,
                "step_type": step_type,
                "category": category,
                "activity": activity,
                "tool_or_source": tool_or_source,
                "characters": step_chars,
                "est_tokens": est_tokens,
                "thinking_tokens": step_thinking_tokens,
                "phase": phase,
                "model_name": cur_model,
                "detail": detail,
                "is_inherited": 1 if is_inherited else 0,
            }
            if native_tok:
                step_record.update(native_tok)
            steps.append(step_record)

    for brain_sub in discover_brain_dispatched_subagents(conv_dir, cid):
        sub_step = brain_sub.get("step_index")
        if (
            sub_step is not None
            and fork_step_index is not None
            and int(sub_step) <= fork_step_index
        ):
            continue
        _merge_dispatched_subagent(dispatched_subagents, brain_sub)

    own_steps = [
        s
        for s in steps
        if not (
            fork_step_index is not None and int(s["step_index"]) <= fork_step_index
        )
    ]

    duration_seconds, active_agent_seconds, active_pairing_seconds = (
        compute_session_timings(own_steps, is_subagent=bool(detected_parent_id))
    )
    pre_edit_pair, post_edit_pair, pre_edit_agent, post_edit_agent = (
        compute_edit_phase_timings(
            own_steps,
            first_repo_edit_step=first_repo_edit_step,
            is_subagent=bool(detected_parent_id),
        )
    )
    post_edit_user_turns = 0
    post_edit_approvals = 0
    post_edit_defects = 0
    post_edit_reworks = 0
    post_edit_gates = 0
    if first_repo_edit_step is not None:
        for u_step_idx, u_content in own_user_inputs:
            if u_step_idx <= first_repo_edit_step:
                continue
            post_edit_user_turns += 1
            u_cls = classify_user_turn(u_content)
            if u_cls == "approval":
                post_edit_approvals += 1
            elif u_cls == "defect_report":
                post_edit_defects += 1
            elif u_cls == "rework_steering":
                post_edit_reworks += 1
            elif u_cls == "workflow_gate":
                post_edit_gates += 1
    verify_cmds, verify_passes, verify_fails, first_verify_passed = (
        summarize_verify_outcomes(tool_execs)
    )
    goldfish_verdict_name: str | None = None
    goldfish_blockers = 0
    goldfish_majors = 0
    goldfish_minors = 0
    if detected_subagent_type and "goldfish" in detected_subagent_type.lower():
        gv = parse_goldfish_verdict(
            "\n\n".join(send_message_texts), detected_subagent_type
        )
        goldfish_verdict_name = gv.verdict
        goldfish_blockers = gv.blockers
        goldfish_majors = gv.majors
        goldfish_minors = gv.minors
    workflow_metrics = {
        "first_repo_edit_step": first_repo_edit_step,
        "pre_edit_pairing_seconds": pre_edit_pair,
        "post_edit_pairing_seconds": post_edit_pair,
        "pre_edit_agent_seconds": pre_edit_agent,
        "post_edit_agent_seconds": post_edit_agent,
        "has_plan_artifact": has_plan_artifact,
        "swarm_tool_calls": swarm_tool_calls,
        "post_edit_user_turns": post_edit_user_turns,
        "post_edit_approvals": post_edit_approvals,
        "post_edit_defects": post_edit_defects,
        "post_edit_reworks": post_edit_reworks,
        "post_edit_gates": post_edit_gates,
        "goldfish_verdict": goldfish_verdict_name,
        "goldfish_blockers": goldfish_blockers,
        "goldfish_majors": goldfish_majors,
        "goldfish_minors": goldfish_minors,
        "verify_cmds": verify_cmds,
        "verify_passes": verify_passes,
        "verify_fails": verify_fails,
        "first_verify_passed": first_verify_passed,
    }

    total_tokens = int(total_chars / CHARS_PER_TOKEN)

    if first_model is None and native_step_models:
        (
            first_model,
            cur_model,
            models_used,
            model_transitions,
        ) = apply_native_step_models_fallback(
            native_step_models, steps, fork_step_index=fork_step_index
        )

    has_explicit_model = bool(first_model is not None)
    if first_model is None:
        first_model = cur_model
        if not models_used:
            models_used = [cur_model]
        if not model_transitions:
            model_transitions = [cur_model]

    # Append dynamically loaded tool schemas if explicitly requested
    if include_tool_schemas:
        parsed_blocks.extend(block_parser.load_tool_schemas())

    # Calculate billed cost based on steps
    cost_summary = recompute_step_costs(steps, cur_model, fork_step_index=fork_step_index)
    total_billed_cost = cost_summary["billed_cost"]
    total_billed_input_tokens = int(cost_summary["billed_input_tokens"])
    total_billed_output_tokens = int(cost_summary["billed_output_tokens"])
    total_cache_read_tokens = int(cost_summary["cache_read_tokens"])
    total_cache_savings_cost = float(cost_summary["cache_savings_cost"])
    running_ctx = int(cost_summary["active_context_tokens"])
    compaction_count = int(cost_summary["compaction_count"])
    pruned_tokens = int(cost_summary["pruned_tokens"])

    own_models_used: list[str] = []
    own_model_transitions: list[str] = []
    for s in own_steps:
        m_name = s.get("model_name")
        if m_name:
            if m_name not in own_models_used:
                own_models_used.append(m_name)
            if not own_model_transitions or own_model_transitions[-1] != m_name:
                own_model_transitions.append(m_name)
    if own_models_used:
        models_used = own_models_used
        model_transitions = own_model_transitions
    elif not models_used and cur_model:
        models_used = [cur_model]
    if not model_transitions and cur_model:
        model_transitions = [cur_model]

    if len(model_transitions) > 1:
        if len(model_transitions) <= 3:
            conv_model_name = " → ".join(model_transitions)
        else:
            conv_model_name = f"{model_transitions[0]} → ... → {model_transitions[-1]}"
        models_used_str = ", ".join(models_used)
    elif models_used:
        conv_model_name = models_used[0]
        models_used_str = models_used[0]
    else:
        conv_model_name = cur_model
        models_used_str = cur_model

    billed_tokens = total_billed_input_tokens + total_billed_output_tokens
    est_tok = (
        total_tokens
        if fork_step_index is not None
        else (running_ctx if running_ctx > 0 else total_tokens)
    )
    velocity = compute_active_velocity(
        est_tokens=est_tok,
        billed_tokens=billed_tokens,
        active_agent_seconds=active_agent_seconds,
        active_pairing_seconds=active_pairing_seconds,
    )

    project = project_tracker.resolve()
    own_tool_calls_count = sum(1 for te in tool_execs if not te.get("is_inherited"))

    return {
        "conversation": {
            "id": cid,
            "title": title or f"Conversation {cid[:8]}",
            "project": project,
            "model_name": conv_model_name,
            "models_used": models_used_str,
            "created_at": own_start_time
            or start_time
            or datetime.now(timezone.utc).isoformat(),
            "updated_at": end_time or datetime.now(timezone.utc).isoformat(),
            "total_steps": len(own_steps),
            "total_characters": total_chars,
            "total_tokens": total_tokens,
            "active_context_tokens": running_ctx,
            "duration_seconds": duration_seconds,
            "active_agent_seconds": active_agent_seconds,
            "active_pairing_seconds": active_pairing_seconds,
            "velocity": velocity,
            "thinking_tokens": total_thinking_tokens,
            "user_prompts": user_prompts,
            "tool_calls_count": own_tool_calls_count,
            "redundant_file_reads": redundant_reads,
            "lines_written": lines_written,
            "lines_edited": lines_edited,
            "failed_tool_calls": failed_tool_calls,
            "billed_cost": total_billed_cost,
            "billed_input_tokens": total_billed_input_tokens,
            "billed_output_tokens": total_billed_output_tokens,
            "cache_read_tokens": total_cache_read_tokens,
            "cache_savings_cost": total_cache_savings_cost,
            "parent_id": detected_parent_id,
            "subagent_role": detected_subagent_role,
            "subagent_type": detected_subagent_type,
            "dispatched_subagents": dispatched_subagents,
            "compaction_count": compaction_count,
            "pruned_tokens": pruned_tokens,
            "has_explicit_model": has_explicit_model,
            "forked_from_id": forked_from_id,
            "fork_step_index": fork_step_index,
        },
        "steps": steps,
        "tool_executions": tool_execs,
        "parsed_blocks": parsed_blocks,
        "send_message_texts": send_message_texts,
        "first_repo_edit_step": first_repo_edit_step,
        "workflow_metrics": workflow_metrics,
    }


def _recompute_conv_costs(data: dict, active_model: str) -> None:
    conv = data["conversation"]
    steps = data["steps"]
    fork_step_index = conv.get("fork_step_index")
    metrics = recompute_step_costs(
        steps, active_model, fork_step_index=fork_step_index
    )
    conv["billed_cost"] = metrics["billed_cost"]
    conv["billed_input_tokens"] = metrics["billed_input_tokens"]
    conv["billed_output_tokens"] = metrics["billed_output_tokens"]
    conv["cache_read_tokens"] = metrics["cache_read_tokens"]
    conv["cache_savings_cost"] = metrics["cache_savings_cost"]
    conv["active_context_tokens"] = metrics["active_context_tokens"]
    conv["compaction_count"] = metrics["compaction_count"]
    conv["pruned_tokens"] = metrics["pruned_tokens"]

    billed_tokens = conv["billed_input_tokens"] + conv["billed_output_tokens"]
    est_tok = (
        conv.get("total_tokens", 0)
        if fork_step_index is not None
        else (
            conv.get("active_context_tokens")
            if conv.get("active_context_tokens", 0) > 0
            else conv.get("total_tokens", 0)
        )
    )
    conv["velocity"] = compute_active_velocity(
        est_tokens=est_tok,
        billed_tokens=billed_tokens,
        active_agent_seconds=conv.get("active_agent_seconds", 0.0),
        active_pairing_seconds=conv.get("active_pairing_seconds", 0.0),
    )
    data["velocity"] = conv["velocity"]


def _expand_parent_dirs(
    brain_dir: Path,
    selected_dirs: list[Path],
    db_parents: dict[str, str | None],
) -> list[Path]:
    """Includes existing parent/coordinator directories for any selected child conversations."""
    selected_map = {d.name: d for d in selected_dirs}
    queue = list(selected_dirs)
    while queue:
        cdir = queue.pop(0)
        cid = cdir.name
        tx_path = _find_transcript_path(cdir)
        p_id = _discover_parent_id_fast(cdir, tx_path)
        if not p_id:
            p_id = db_parents.get(cid)
        if p_id and p_id not in selected_map:
            p_dir = brain_dir / p_id
            if p_dir.is_dir() and _find_transcript_path(p_dir) is not None:
                selected_map[p_id] = p_dir
                queue.append(p_dir)
    return list(selected_map.values())


def run_backfill(
    brain_dir: Path | None = None,
    conversation_id: str | None = None,
    force: bool = False,
    db_path: Path | None = None,
    conversations_dir: Path | None = None,
    missing_only: bool = False,
    since: str | None = None,
    include_children: bool = False,
    recalibrate_quota: bool = False,
):
    brain_dir = (
        Path(brain_dir)
        if brain_dir is not None
        else Path(os.path.expanduser("~/.gemini/antigravity/brain"))
    )
    target_db = Path(db_path) if db_path else DEFAULT_DB_PATH
    init_db(target_db)

    since_ts: float | None = None
    if since is not None:
        since_ts = _parse_iso_to_utc_ts(since)
        if since_ts is None:
            raise ValueError(f"Invalid --since timestamp: {since!r}")

    if not brain_dir.exists():
        print(f"Brain directory not found at {brain_dir}")
        return

    t_start = time.time()
    parsed_cache: dict[str, dict | None] = {}

    if conversation_id:
        target = brain_dir / conversation_id
        if not target.exists():
            print(f"Conversation directory not found: {target}")
            return
        conv_dirs = [target]
        if include_children:
            seen_ids = {conversation_id}
            queue = [target]
            db_children_by_parent: dict[str, list[str]] = {}
            pre_conn = get_db_connection(target_db)
            try:
                for row in pre_conn.execute(
                    "SELECT id, parent_id FROM conversations WHERE parent_id IS NOT NULL"
                ).fetchall():
                    ch_id = row["id"] if isinstance(row, sqlite3.Row) else row[0]
                    p_id = row["parent_id"] if isinstance(row, sqlite3.Row) else row[1]
                    if p_id and ch_id:
                        db_children_by_parent.setdefault(p_id, []).append(ch_id)
            finally:
                pre_conn.close()

            while queue:
                cur_dir = queue.pop(0)
                cur_id = cur_dir.name
                child_ids: list[str] = []
                if cur_id not in parsed_cache:
                    parsed_cache[cur_id] = parse_conversation(
                        cur_dir, conversations_dir=conversations_dir
                    )
                pdata = parsed_cache[cur_id]
                if pdata:
                    for ch in pdata["conversation"].get("dispatched_subagents", []):
                        if ch.get("id"):
                            child_ids.append(ch["id"])
                child_ids.extend(db_children_by_parent.get(cur_id, []))
                for ch_id in child_ids:
                    if ch_id not in seen_ids:
                        seen_ids.add(ch_id)
                        ch_dir = brain_dir / ch_id
                        if ch_dir.is_dir():
                            conv_dirs.append(ch_dir)
                            queue.append(ch_dir)
    else:
        all_dirs = [
            p for p in brain_dir.iterdir() if p.is_dir() and not p.name.startswith(".")
        ]
        if not missing_only and since_ts is None:
            conv_dirs = all_dirs
        else:
            db_updated_at: dict[str, str | None] = {}
            db_parents: dict[str, str | None] = {}
            if missing_only:
                pre_conn = get_db_connection(target_db)
                try:
                    for row in pre_conn.execute(
                        "SELECT id, updated_at, parent_id FROM conversations"
                    ).fetchall():
                        r_id = row["id"] if isinstance(row, sqlite3.Row) else row[0]
                        r_upd = row["updated_at"] if isinstance(row, sqlite3.Row) else row[1]
                        r_pid = row["parent_id"] if isinstance(row, sqlite3.Row) else row[2]
                        db_updated_at[r_id] = r_upd
                        db_parents[r_id] = r_pid
                finally:
                    pre_conn.close()

            selected_dirs: list[Path] = []
            for cdir in all_dirs:
                tx_path = _find_transcript_path(cdir)
                if tx_path is None:
                    continue
                try:
                    mtime = tx_path.stat().st_mtime
                except OSError:
                    continue

                if since_ts is not None and mtime < since_ts:
                    continue

                if missing_only:
                    cid = cdir.name
                    if cid in db_updated_at:
                        upd_ts = _parse_iso_to_utc_ts(db_updated_at[cid])
                        if upd_ts is not None and mtime <= upd_ts + 60.0:
                            continue

                selected_dirs.append(cdir)

            conv_dirs = _expand_parent_dirs(brain_dir, selected_dirs, db_parents)

    total_convs = len(conv_dirs)
    print(
        "\n🚀 Starting Antigravity Analytics Back-Fill (Hierarchy & Swarm Edition)...",
        flush=True,
    )
    print(f"📁 Source: {brain_dir}", flush=True)
    print(f"📊 Found:  {total_convs} total conversation transcripts", flush=True)

    # Pass 1: Parse all conversations and build hierarchy maps
    data_list = []
    data_by_id = {}
    parent_map = {}
    subagent_meta = {}

    print(
        "  [Pass 1/2] Parsing transcripts and discovering agent lineage...", flush=True
    )
    for i, cdir in enumerate(conv_dirs, 1):
        c_name = cdir.name
        if c_name in parsed_cache:
            data = parsed_cache[c_name]
        else:
            data = parse_conversation(cdir, conversations_dir=conversations_dir)
        if not data:
            continue
        cid = data["conversation"]["id"]
        data_list.append(data)
        data_by_id[cid] = data

        p_id = data["conversation"].get("parent_id")
        if p_id:
            parent_map[cid] = p_id

        for ch in data["conversation"].get("dispatched_subagents", []):
            parent_map[ch["id"]] = cid
            subagent_meta[ch["id"]] = ch

    if conversation_id and data_list:
        for d in list(data_list):
            p_id = d["conversation"].get("parent_id")
            if p_id and p_id not in data_by_id and (brain_dir / p_id).is_dir():
                p_data = parse_conversation(
                    brain_dir / p_id, conversations_dir=conversations_dir
                )
                if p_data:
                    for ch in p_data["conversation"].get("dispatched_subagents", []):
                        if ch["id"] not in subagent_meta:
                            subagent_meta[ch["id"]] = ch

    # Pass 2: Resolve root_id, depth, project inheritance, semantic titles, and commit to SQLite
    total_parsed = len(data_list)
    print(
        f"  [Pass 2/2] Resolving swarm graph lineages, inheriting metadata, and writing to SQLite ({total_parsed} conversations)...",
        flush=True,
    )
    conn = get_db_connection(target_db)
    processed_convs = 0
    total_steps_inserted = 0
    total_tools_inserted = 0
    total_tokens_computed = 0

    try:
        with conn:
            registry = load_project_registry()
            # Pre-resolve swarm root_id and map swarm projects
            swarm_project_map = {}
            valid_db_projects: dict[str, str] = {}
            for data in data_list:
                c_conv = data["conversation"]
                c_id = c_conv["id"]
                c_curr = c_id
                c_depth = 0
                c_visited = set()
                while c_curr in parent_map and c_curr not in c_visited and c_depth < 25:
                    c_visited.add(c_curr)
                    c_curr = parent_map[c_curr]
                    c_depth += 1
                c_root = c_curr
                c_proj = resolve_project_name(c_conv.get("project"), registry=registry)
                c_conv["project"] = c_proj
                if c_proj:
                    if c_root == c_id:
                        swarm_project_map[c_root] = c_proj
                    elif c_root not in swarm_project_map:
                        swarm_project_map[c_root] = c_proj

            # Fallback to existing DB projects and lineages for roots, swarms, and parent maps
            try:
                db_swarms = conn.execute(
                    """
                    SELECT id, root_id, project
                    FROM conversations
                    WHERE project IS NOT NULL AND project != ''
                      AND lower(project) NOT IN ('(unassigned)', 'unassigned')
                    """
                ).fetchall()
                for r in db_swarms:
                    try:
                        r_row_id = r["id"]
                        r_id = r["root_id"] or r_row_id
                        p_val = resolve_project_name(r["project"], registry=registry)
                    except (IndexError, TypeError):
                        r_row_id = r[0]
                        r_id = r[1] or r[0]
                        p_val = resolve_project_name(r[2], registry=registry)
                    if r_row_id and p_val:
                        valid_db_projects[r_row_id] = p_val
                    if r_id and p_val:
                        if r_id == r_row_id and (
                            r_id not in swarm_project_map
                            or swarm_project_map.get(r_id) is None
                        ):
                            swarm_project_map[r_id] = p_val
                        elif r_id not in swarm_project_map:
                            swarm_project_map[r_id] = p_val

                db_lineages = conn.execute(
                    """
                    SELECT id, parent_id, root_id, depth, subagent_role, subagent_type, invoking_step_index
                    FROM conversations
                    WHERE parent_id IS NOT NULL OR subagent_role IS NOT NULL
                    """
                ).fetchall()
                for el in db_lineages:
                    try:
                        e_id = el["id"]
                        e_pid = el["parent_id"]
                        e_role = el["subagent_role"]
                        e_type = el["subagent_type"]
                        e_step = el["invoking_step_index"]
                    except (IndexError, TypeError):
                        e_id = el[0]
                        e_pid = el[1]
                        e_role = el[4]
                        e_type = el[5]
                        e_step = el[6]
                    if e_pid and is_valid_subagent_id(e_pid):
                        is_stolen = False
                        restored_pid = None
                        if e_pid in data_by_id:
                            f_conv = data_by_id[e_pid]["conversation"]
                            f_step = f_conv.get("fork_step_index")
                            f_dispatched = {
                                ch.get("id")
                                for ch in f_conv.get("dispatched_subagents", [])
                                if isinstance(ch, dict)
                            }
                            if (
                                f_step is not None
                                and e_id not in f_dispatched
                                and (e_step is None or int(e_step) <= int(f_step))
                            ):
                                is_stolen = True
                                orig_parent = f_conv.get("forked_from_id")
                                restored_pid = parent_map.get(e_id) or (
                                    orig_parent
                                    if (
                                        orig_parent
                                        and is_valid_subagent_id(orig_parent)
                                        and orig_parent != e_id
                                    )
                                    else None
                                )
                        if is_stolen:
                            if restored_pid and e_id not in parent_map:
                                parent_map[e_id] = restored_pid
                            if e_id not in data_by_id:
                                if restored_pid:
                                    conn.execute(
                                        "INSERT OR IGNORE INTO conversations (id, title, root_id, depth) VALUES (?, ?, ?, 0)",
                                        (
                                            restored_pid,
                                            f"Conversation {restored_pid[:8]}",
                                            restored_pid,
                                        ),
                                    )
                                    prow = conn.execute(
                                        "SELECT root_id, depth FROM conversations WHERE id = ?",
                                        (restored_pid,),
                                    ).fetchone()
                                    new_root = (
                                        (prow[0] or restored_pid)
                                        if prow
                                        else restored_pid
                                    )
                                    new_depth = ((prow[1] or 0) + 1) if prow else 1
                                    conn.execute(
                                        "UPDATE conversations SET parent_id = ?, root_id = ?, depth = ? WHERE id = ?",
                                        (restored_pid, new_root, new_depth, e_id),
                                    )
                                else:
                                    conn.execute(
                                        "UPDATE conversations SET parent_id = NULL, root_id = id, depth = 0 WHERE id = ?",
                                        (e_id,),
                                    )
                        elif e_id not in parent_map:
                            parent_map[e_id] = e_pid
                    if e_role and e_id not in subagent_meta:
                        subagent_meta[e_id] = {
                            "role": e_role,
                            "type": e_type,
                            "step_index": e_step,
                        }
            except Exception:
                pass

            # Calculate depth and sort data_list topologically (roots first, then subagents)
            for data in data_list:
                c_conv = data["conversation"]
                c_id = c_conv["id"]
                c_curr = c_id
                c_depth = 0
                c_visited = set()
                while c_curr in parent_map and c_curr not in c_visited and c_depth < 25:
                    c_visited.add(c_curr)
                    c_curr = parent_map[c_curr]
                    c_depth += 1
                c_conv["root_id"] = c_curr
                c_conv["parent_id"] = parent_map.get(c_id)
                c_conv["depth"] = c_depth

            data_list.sort(key=lambda d: d["conversation"]["depth"])

            # Pre-resolve models across all conversations in lineage order
            resolved_models = {}

            def _resolve_conv_model(c_id: str, visited: set | None = None) -> str:
                if c_id in resolved_models:
                    return resolved_models[c_id]

                if visited is None:
                    visited = set()
                if c_id in visited:
                    return DEFAULT_MODEL
                visited.add(c_id)

                c_data = data_by_id.get(c_id)
                if c_data:
                    c_conv = c_data["conversation"]
                    if c_conv.get("has_explicit_model"):
                        m = c_conv["model_name"]
                        resolved_models[c_id] = m
                        return m

                    p_id = parent_map.get(c_id)
                    if p_id and p_id != c_id:
                        parent_m = _resolve_conv_model(p_id, visited)
                        meta = subagent_meta.get(c_id, {})
                        req_model = meta.get("model")
                        resolved_m = resolve_subagent_model(
                            req_model, parent_model=parent_m
                        )
                        resolved_models[c_id] = resolved_m
                        return resolved_m

                    resolved_models[c_id] = (
                        c_conv.get("model_name") or DEFAULT_MODEL
                    )
                    return resolved_models[c_id]

                # If not in data_by_id, check native DB in conversations_dir first
                native_m_map = extract_native_step_models(
                    c_id, conversations_dir=conversations_dir
                )
                if native_m_map:
                    resolved_m = sorted(native_m_map.items())[-1][1]
                    resolved_models[c_id] = resolved_m
                    return resolved_m

                # Check existing DB
                try:
                    row = conn.execute(
                        "SELECT model_name, parent_id FROM conversations WHERE id = ?",
                        (c_id,),
                    ).fetchone()
                    if row:
                        try:
                            m_val = row["model_name"]
                            p_val = row["parent_id"]
                        except (IndexError, TypeError):
                            m_val = row[0]
                            p_val = row[1]
                        if m_val:
                            resolved_models[c_id] = m_val
                            return m_val
                        if p_val and p_val != c_id:
                            parent_m = _resolve_conv_model(p_val, visited)
                            meta = subagent_meta.get(c_id, {})
                            req_model = meta.get("model")
                            resolved_m = resolve_subagent_model(
                                req_model, parent_model=parent_m
                            )
                            resolved_models[c_id] = resolved_m
                            return resolved_m
                except Exception:
                    pass

                # If subagent has parent in parent_map
                p_id = parent_map.get(c_id)
                if p_id and p_id != c_id:
                    parent_m = _resolve_conv_model(p_id, visited)
                    meta = subagent_meta.get(c_id, {})
                    req_model = meta.get("model")
                    resolved_m = resolve_subagent_model(
                        req_model, parent_model=parent_m
                    )
                    resolved_models[c_id] = resolved_m
                    return resolved_m

                resolved_models[c_id] = DEFAULT_MODEL
                return DEFAULT_MODEL

            for data in data_list:
                c_conv = data["conversation"]
                c_id = c_conv["id"]
                c_steps = data["steps"]
                resolved_m = _resolve_conv_model(c_id)
                if (
                    resolved_m != c_conv["model_name"]
                    and not c_conv.get("has_explicit_model")
                ):
                    c_conv["model_name"] = resolved_m
                    c_conv["models_used"] = resolved_m
                    for s in c_steps:
                        s["model_name"] = resolved_m
                    _recompute_conv_costs(data, resolved_m)

            if conversation_id is None and not missing_only and not since:
                # Clean invalid/orphan zero-step stub rows from conversations
                valid_stub_ids = set(data_by_id.keys()) | set(subagent_meta.keys())
                # Delete any total_steps = 0 rows that are not valid subagents or have invalid IDs
                all_stubs = conn.execute(
                    "SELECT id, parent_id, depth, subagent_role FROM conversations WHERE total_steps = 0"
                ).fetchall()
                stubs_to_delete = []
                for st_row in all_stubs:
                    st_id = st_row["id"] if isinstance(st_row, sqlite3.Row) else st_row[0]
                    st_pid = st_row["parent_id"] if isinstance(st_row, sqlite3.Row) else st_row[1]
                    st_depth = st_row["depth"] if isinstance(st_row, sqlite3.Row) else st_row[2]
                    st_role = st_row["subagent_role"] if isinstance(st_row, sqlite3.Row) else st_row[3]

                    is_subagent_stub = bool(st_pid is not None or (st_depth and st_depth > 0) or st_role is not None)
                    if not is_valid_subagent_id(st_id) or (is_subagent_stub and st_id not in valid_stub_ids):
                        stubs_to_delete.append((st_id,))
                if stubs_to_delete:
                    conn.executemany("DELETE FROM conversations WHERE id = ?", stubs_to_delete)
                conn.commit()

            for i, data in enumerate(data_list, 1):
                conv = data["conversation"]
                cid = conv["id"]
                steps = data["steps"]
                tools = data["tool_executions"]

                # Walk ancestors to determine root_id and depth
                curr = cid
                depth = 0
                visited = set()
                while curr in parent_map and curr not in visited and depth < 25:
                    visited.add(curr)
                    curr = parent_map[curr]
                    depth += 1

                root_id = curr
                parent_id = parent_map.get(cid)
                conv["parent_id"] = parent_id
                conv["root_id"] = root_id
                conv["depth"] = depth

                meta = subagent_meta.get(cid, {})
                meta_role = meta.get("role")
                conv_role = conv.get("subagent_role")
                if conv_role and (
                    not meta_role or meta_role in ("Autonomous Worker", "Swarm Worker")
                ):
                    conv["subagent_role"] = conv_role
                else:
                    conv["subagent_role"] = meta_role or conv_role

                meta_type = meta.get("type")
                conv_type = conv.get("subagent_type")
                if conv_type and (not meta_type or meta_type == "self"):
                    conv["subagent_type"] = conv_type
                else:
                    conv["subagent_type"] = meta_type or conv_type

                conv["invoking_step_index"] = meta.get("step_index") or conv.get(
                    "invoking_step_index"
                )

                vel_est_tokens = (
                    conv.get("total_tokens", 0)
                    if conv.get("fork_step_index") is not None
                    else conv.get(
                        "active_context_tokens", conv.get("total_tokens", 0)
                    )
                )
                if (
                    parent_id is not None
                    or depth > 0
                    or conv.get("subagent_role") is not None
                ):
                    conv["active_pairing_seconds"] = 0.0
                    data["active_pairing_seconds"] = 0.0
                    wm_zero = data.get("workflow_metrics")
                    if isinstance(wm_zero, dict):
                        wm_zero["pre_edit_pairing_seconds"] = 0.0
                        wm_zero["post_edit_pairing_seconds"] = 0.0
                    conv["velocity"] = compute_active_velocity(
                        est_tokens=vel_est_tokens,
                        billed_tokens=(
                            conv.get("billed_input_tokens", 0)
                            + conv.get("billed_output_tokens", 0)
                        ),
                        active_agent_seconds=conv.get("active_agent_seconds", 0.0),
                        active_pairing_seconds=0.0,
                    )
                    data["velocity"] = conv["velocity"]
                elif "velocity" not in conv or not conv["velocity"]:
                    conv["velocity"] = compute_active_velocity(
                        est_tokens=vel_est_tokens,
                        billed_tokens=(
                            conv.get("billed_input_tokens", 0)
                            + conv.get("billed_output_tokens", 0)
                        ),
                        active_agent_seconds=conv.get("active_agent_seconds", 0.0),
                        active_pairing_seconds=conv.get("active_pairing_seconds", 0.0),
                    )
                    data["velocity"] = conv["velocity"]

                wm_final = data.get("workflow_metrics")
                conv_subagent_type = conv.get("subagent_type")
                if (
                    isinstance(wm_final, dict)
                    and conv_subagent_type
                    and "goldfish" in str(conv_subagent_type).lower()
                ):
                    gv = parse_goldfish_verdict(
                        "\n\n".join(data.get("send_message_texts") or []),
                        str(conv_subagent_type),
                    )
                    wm_final["goldfish_verdict"] = gv.verdict
                    wm_final["goldfish_blockers"] = gv.blockers
                    wm_final["goldfish_majors"] = gv.majors
                    wm_final["goldfish_minors"] = gv.minors

                # Inherit project from swarm or ancestors if missing
                if conv.get("project"):
                    conv["project"] = resolve_project_name(
                        conv["project"], registry=registry
                    )
                if not conv.get("project"):
                    conv["project"] = valid_db_projects.get(cid) or swarm_project_map.get(root_id)

                if not conv.get("project") and depth > 0:
                    curr_ancestor = parent_id
                    while curr_ancestor:
                        anc_data = data_by_id.get(curr_ancestor)
                        if anc_data and anc_data["conversation"].get("project"):
                            anc_proj = resolve_project_name(
                                anc_data["conversation"]["project"], registry=registry
                            )
                            if anc_proj:
                                conv["project"] = anc_proj
                                break
                        curr_ancestor = parent_map.get(curr_ancestor)

                if conv.get("project"):
                    conv["project"] = resolve_project_name(
                        conv["project"], registry=registry
                    )

                # Generate clean semantic title if generic
                role = conv.get("subagent_role") or "Autonomous Worker"
                if depth > 0 and (
                    not conv.get("title")
                    or conv["title"] in ("Active Session", "")
                    or conv["title"].startswith("Conversation ")
                    or (
                        conv["title"].startswith("[Autonomous Worker]")
                        and role != "Autonomous Worker"
                    )
                ):
                    root_title = "Task"
                    if root_id in data_by_id:
                        root_title = (
                            data_by_id[root_id]["conversation"].get("title") or "Task"
                        )
                    elif conv.get("title"):
                        root_title = conv["title"]
                    clean_root_title = re.sub(r"^(\[.+?\]\s*)+", "", root_title).strip()
                    conv["title"] = f"[{role}] {clean_root_title[:90]}"

                # Ensure parent row exists to satisfy foreign key constraint if parent hasn't been backfilled yet
                if conv.get("parent_id"):
                    p_id_check = conv["parent_id"]
                    p_check = conn.execute(
                        "SELECT id FROM conversations WHERE id = ?", (p_id_check,)
                    ).fetchone()
                    if not p_check:
                        p_model = _resolve_conv_model(p_id_check)
                        conn.execute(
                            """
                            INSERT OR IGNORE INTO conversations (
                                id, title, model_name, models_used, depth, total_steps, active_pairing_seconds
                            )
                            VALUES (?, ?, ?, ?, ?, 0, 0.0)
                            """,
                            (
                                p_id_check,
                                f"Session {p_id_check[:8]}",
                                p_model,
                                p_model,
                                max(0, depth - 1),
                            ),
                        )

                # Upsert conversation with hierarchy metrics
                conn.execute(
                    """
                    INSERT INTO conversations (
                        id, title, project, model_name, models_used, created_at, updated_at, total_steps, total_characters, total_tokens,
                        duration_seconds, active_agent_seconds, active_pairing_seconds, thinking_tokens,
                        user_prompts, tool_calls_count, redundant_file_reads, lines_written, lines_edited, failed_tool_calls,
                        billed_cost, billed_input_tokens, billed_output_tokens, cache_read_tokens, cache_savings_cost,
                        parent_id, root_id, depth, subagent_role, subagent_type, invoking_step_index,
                        compaction_count, pruned_tokens, forked_from_id, fork_step_index
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        title = excluded.title,
                        project = excluded.project,
                        model_name = excluded.model_name,
                        models_used = excluded.models_used,
                        created_at = excluded.created_at,
                        updated_at = excluded.updated_at,
                        total_steps = excluded.total_steps,
                        total_characters = excluded.total_characters,
                        total_tokens = excluded.total_tokens,
                        duration_seconds = excluded.duration_seconds,
                        active_agent_seconds = excluded.active_agent_seconds,
                        active_pairing_seconds = excluded.active_pairing_seconds,
                        thinking_tokens = excluded.thinking_tokens,
                        user_prompts = excluded.user_prompts,
                        tool_calls_count = excluded.tool_calls_count,
                        redundant_file_reads = excluded.redundant_file_reads,
                        lines_written = excluded.lines_written,
                        lines_edited = excluded.lines_edited,
                        failed_tool_calls = excluded.failed_tool_calls,
                        billed_cost = excluded.billed_cost,
                        billed_input_tokens = excluded.billed_input_tokens,
                        billed_output_tokens = excluded.billed_output_tokens,
                        cache_read_tokens = excluded.cache_read_tokens,
                        cache_savings_cost = excluded.cache_savings_cost,
                        parent_id = excluded.parent_id,
                        root_id = excluded.root_id,
                        depth = excluded.depth,
                        subagent_role = excluded.subagent_role,
                        subagent_type = excluded.subagent_type,
                        invoking_step_index = excluded.invoking_step_index,
                        compaction_count = excluded.compaction_count,
                        pruned_tokens = excluded.pruned_tokens,
                        forked_from_id = excluded.forked_from_id,
                        fork_step_index = excluded.fork_step_index
                """,
                    (
                        conv["id"],
                        conv["title"],
                        conv["project"],
                        conv["model_name"],
                        conv.get("models_used", conv["model_name"]),
                        conv["created_at"],
                        conv["updated_at"],
                        conv["total_steps"],
                        conv["total_characters"],
                        conv["total_tokens"],
                        conv["duration_seconds"],
                        conv["active_agent_seconds"],
                        conv["active_pairing_seconds"],
                        conv["thinking_tokens"],
                        conv["user_prompts"],
                        conv["tool_calls_count"],
                        conv["redundant_file_reads"],
                        conv["lines_written"],
                        conv["lines_edited"],
                        conv["failed_tool_calls"],
                        conv.get("billed_cost", 0.0),
                        conv.get("billed_input_tokens", 0),
                        conv.get("billed_output_tokens", 0),
                        int(conv.get("cache_read_tokens", 0) or 0),
                        float(conv.get("cache_savings_cost", 0.0) or 0.0),
                        conv["parent_id"],
                        conv["root_id"],
                        conv["depth"],
                        conv["subagent_role"],
                        conv["subagent_type"],
                        conv["invoking_step_index"],
                        conv.get("compaction_count", 0),
                        conv.get("pruned_tokens", 0),
                        conv.get("forked_from_id"),
                        conv.get("fork_step_index"),
                    ),
                )

                # Upsert dispatched subagents so child rows have lineage and model right away even if not in brain_dir
                upsert_dispatched_subagent_stubs(
                    conn,
                    parent_id=conv["id"],
                    root_id=root_id,
                    parent_depth=depth,
                    parent_title=conv.get("title", ""),
                    parent_project=conv.get("project"),
                    parent_model=conv["model_name"],
                    dispatched_subagents=conv.get("dispatched_subagents", []),
                    conversations_dir=conversations_dir,
                    resolve_native=True,
                )

                # Bulk insert steps (replace existing)
                conn.execute(
                    "DELETE FROM steps WHERE conversation_id = ?",
                    (conv["id"],),
                )
                conn.executemany(
                    """
                    INSERT INTO steps (
                        conversation_id, step_index, created_at, source, step_type, category, activity,
                        tool_or_source, characters, est_tokens, thinking_tokens, phase, model_name, detail,
                        billed_cost, billed_input_tokens, billed_output_tokens, cache_read_tokens, cache_savings_cost,
                        is_inherited
                    )
                    VALUES (:conversation_id, :step_index, :created_at, :source, :step_type, :category, :activity,
                            :tool_or_source, :characters, :est_tokens, :thinking_tokens, :phase, :model_name, :detail,
                            :billed_cost, :billed_input_tokens, :billed_output_tokens, :cache_read_tokens, :cache_savings_cost,
                            :is_inherited)
                    ON CONFLICT(conversation_id, step_index) DO UPDATE SET
                        created_at = excluded.created_at,
                        source = excluded.source,
                        step_type = excluded.step_type,
                        category = excluded.category,
                        activity = excluded.activity,
                        tool_or_source = excluded.tool_or_source,
                        characters = excluded.characters,
                        est_tokens = excluded.est_tokens,
                        thinking_tokens = excluded.thinking_tokens,
                        phase = excluded.phase,
                        model_name = excluded.model_name,
                        detail = excluded.detail,
                        billed_cost = excluded.billed_cost,
                        billed_input_tokens = excluded.billed_input_tokens,
                        billed_output_tokens = excluded.billed_output_tokens,
                        cache_read_tokens = excluded.cache_read_tokens,
                        cache_savings_cost = excluded.cache_savings_cost,
                        is_inherited = excluded.is_inherited
                """,
                    steps,
                )

                # Insert tool executions
                conn.execute(
                    "DELETE FROM tool_executions WHERE conversation_id = ?",
                    (conv["id"],),
                )
                conn.executemany(
                    """
                    INSERT INTO tool_executions (conversation_id, step_index, tool_name, mcp_server, mcp_tool, target_path, command_line, exit_code, is_error, is_inherited, call_id, is_verify_cmd)
                    VALUES (:conversation_id, :step_index, :tool_name, :mcp_server, :mcp_tool, :target_path, :command_line, :exit_code, :is_error, :is_inherited, :call_id, :is_verify_cmd)
                """,
                    tools,
                )

                # Upsert workflow metrics
                wm_row = data.get("workflow_metrics")
                if isinstance(wm_row, dict):
                    upsert_workflow_metrics(conn, conv["id"], wm_row)

                # Insert transcript blocks
                if data.get("parsed_blocks"):
                    conn.execute(
                        "DELETE FROM transcript_blocks WHERE conversation_id = ?",
                        (conv["id"],),
                    )
                    block_params = []
                    for b in data["parsed_blocks"]:
                        content_str = format_block_storage_content(b)

                        block_params.append(
                            (
                                conv["id"],
                                b.step_index,
                                b.kind.value,
                                content_str,
                                b.hash,
                                b.call_id,
                            )
                        )

                    conn.executemany(
                        """
                        INSERT INTO transcript_blocks (
                            conversation_id, step_index, block_type, content, block_hash, call_id
                        )
                        VALUES (?, ?, ?, ?, ?, ?)
                    """,
                        block_params,
                    )

                refresh_conversation_rollups(conn, conv["id"])
                processed_convs += 1
                total_steps_inserted += len(steps)
                total_tools_inserted += len(tools)
                total_tokens_computed += conv["total_tokens"]

                if i % 25 == 0 or i == total_parsed:
                    conn.commit()
                    pct = (i / total_parsed) * 100 if total_parsed else 100.0
                    print(
                        f"  [{pct:5.1f}%] Processed {i}/{total_parsed} conversations ({total_steps_inserted:,} steps)...",
                        flush=True,
                    )

        # Backfill projects for historical DB conversations and propagate swarm lineages
        try:
            backfill_db_projects(conn)
            conn.commit()
        except Exception:
            pass

        # Ensure all subagent records have active_pairing_seconds zeroed
        try:
            conn.execute(
                """
                UPDATE conversations
                SET active_pairing_seconds = 0.0
                WHERE (parent_id IS NOT NULL OR depth > 0 OR subagent_role IS NOT NULL)
                  AND active_pairing_seconds != 0.0
                """
            )
            conn.execute(
                """
                UPDATE workflow_metrics
                SET pre_edit_pairing_seconds = 0.0,
                    post_edit_pairing_seconds = 0.0
                WHERE conversation_id IN (
                    SELECT id FROM conversations
                    WHERE parent_id IS NOT NULL OR depth > 0 OR subagent_role IS NOT NULL
                )
                  AND (pre_edit_pairing_seconds != 0.0 OR post_edit_pairing_seconds != 0.0)
                """
            )
            conn.commit()
        except Exception:
            pass

        # Ensure all rollups are fully in sync with steps
        try:
            ensure_rollups_synced(conn, force=force)
            conn.commit()
        except Exception:
            pass

        # Calibrate and initialize quota state for historical backfill
        try:
            sync_and_get_quota_state(
                conn, force_refresh=True, recalibrate=recalibrate_quota
            )
            conn.commit()
        except Exception:
            pass

        # Checkpoint WAL to truncate WAL file and reclaim disk space
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        except Exception:
            pass
    finally:
        conn.close()

    elapsed = time.time() - t_start
    print(f"\n✅ Back-fill complete in {elapsed:.2f}s!")
    print("-" * 50)
    print(f"  Total Conversations Stored : {processed_convs:,}")
    print(f"  Total Steps Logged         : {total_steps_inserted:,}")
    print(f"  Total Tool Calls Tracked   : {total_tools_inserted:,}")
    print(f"  Total Estimated Tokens     : {total_tokens_computed:,}")
    print(f"  Database Location          : {target_db}")
    print("-" * 50 + "\n")


def _parse_tool_use_block_payload(content: str) -> tuple[str, dict[str, Any] | None]:
    if not content:
        return "", None
    name = ""
    raw_json = content.strip()
    if not raw_json.startswith("{") and "\n" in content:
        first_line, rest = content.split("\n", 1)
        name = first_line.strip()
        raw_json = rest.strip()
    if not raw_json.startswith("{"):
        return name, None
    try:
        parsed = json.loads(raw_json)
    except Exception:
        return name, None
    return name, parsed if isinstance(parsed, dict) else None


def backfill_workflow_metrics_from_db(
    conn: sqlite3.Connection, *, batch_size: int = 500
) -> dict[str, int]:
    """Repair tool_executions exit codes/call_ids/is_verify_cmd and rebuild workflow_metrics from SQLite only."""
    conv_rows = conn.execute(
        """
        SELECT id, parent_id, depth, subagent_role, subagent_type
        FROM conversations
        ORDER BY id
        """
    ).fetchall()

    conversations_updated = 0
    tools_updated = 0
    verify_cmds_marked = 0
    step_batch_size = max(1, int(batch_size))

    te_update_sql = """
        UPDATE tool_executions
        SET call_id = ?, exit_code = ?, is_error = ?, is_verify_cmd = ?
        WHERE id = ?
    """

    for start in range(0, len(conv_rows), step_batch_size):
        batch = conv_rows[start : start + step_batch_size]
        cids = [str(r[0]) for r in batch]
        placeholders = ",".join("?" for _ in cids)

        steps_by_cid: dict[str, list[dict[str, Any]]] = {cid: [] for cid in cids}
        own_step_idx_by_cid: dict[str, set[int]] = {cid: set() for cid in cids}
        for row in conn.execute(
            f"""
            SELECT conversation_id, step_index, created_at, step_type,
                   characters, est_tokens, thinking_tokens
            FROM steps
            WHERE conversation_id IN ({placeholders})
              AND COALESCE(is_inherited, 0) = 0
            ORDER BY conversation_id, step_index ASC
            """,
            cids,
        ).fetchall():
            cid = str(row[0])
            s_idx = int(row[1])
            own_step_idx_by_cid[cid].add(s_idx)
            steps_by_cid[cid].append(
                {
                    "step_index": s_idx,
                    "created_at": row[2] or "",
                    "step_type": row[3] or "",
                    "characters": row[4] or 0,
                    "est_tokens": row[5] or 0,
                    "thinking_tokens": row[6] or 0,
                }
            )

        tools_by_cid: dict[str, list[dict[str, Any]]] = {cid: [] for cid in cids}
        tool_by_call_id_by_cid: dict[str, dict[str, str]] = {cid: {} for cid in cids}
        tools_by_step_by_cid: dict[str, dict[int, set[str]]] = {cid: {} for cid in cids}
        for row in conn.execute(
            f"""
            SELECT id, conversation_id, step_index, tool_name, target_path,
                   command_line, exit_code, is_error, COALESCE(is_inherited, 0),
                   call_id, COALESCE(is_verify_cmd, 0)
            FROM tool_executions
            WHERE conversation_id IN ({placeholders})
            ORDER BY conversation_id, step_index ASC, id ASC
            """,
            cids,
        ).fetchall():
            cid = str(row[1])
            s_idx_te = int(row[2])
            t_name_te = row[3] or ""
            c_id_te = row[9]
            tools_by_cid[cid].append(
                {
                    "id": int(row[0]),
                    "conversation_id": cid,
                    "step_index": s_idx_te,
                    "tool_name": t_name_te,
                    "target_path": row[4],
                    "command_line": row[5],
                    "exit_code": row[6],
                    "is_error": int(row[7] or 0),
                    "is_inherited": int(row[8] or 0),
                    "call_id": c_id_te,
                    "is_verify_cmd": int(row[10] or 0),
                }
            )
            if c_id_te:
                tool_by_call_id_by_cid[cid][str(c_id_te)] = t_name_te
            tools_by_step_by_cid[cid].setdefault(s_idx_te, set()).add(t_name_te)

        cmd_tu_by_cid_step: dict[str, dict[int, list[tuple[str, str | None]]]] = {
            cid: {} for cid in cids
        }
        cmd_tu_call_ids_by_cid: dict[str, set[str]] = {cid: set() for cid in cids}
        tr_by_cid_call_id: dict[str, dict[str, list[tuple[int, str]]]] = {
            cid: {} for cid in cids
        }
        bg_by_cid: dict[str, dict[str, list[tuple[int, int | None]]]] = {
            cid: {} for cid in cids
        }
        send_msgs_by_cid: dict[str, list[str]] = {cid: [] for cid in cids}
        user_blocks_by_cid: dict[str, list[tuple[int, str]]] = {cid: [] for cid in cids}

        for row in conn.execute(
            f"""
            SELECT conversation_id, step_index, block_type, content, call_id
            FROM transcript_blocks
            WHERE conversation_id IN ({placeholders})
              AND block_type IN ('tool_use', 'tool_result', 'system', 'user')
            ORDER BY conversation_id, step_index ASC, id ASC
            """,
            cids,
        ).fetchall():
            cid = str(row[0])
            s_idx = int(row[1])
            b_type = row[2]
            content = row[3] or ""
            call_id = row[4]

            if b_type == "tool_use":
                tu_name, payload = _parse_tool_use_block_payload(content)
                if payload is not None:
                    if call_id and "CommandLine" in payload:
                        cmd_str = payload.get("CommandLine")
                        norm_cmd = (
                            str(cmd_str).strip("\"'")
                            if cmd_str not in (None, "")
                            else None
                        )
                        cmd_tu_by_cid_step[cid].setdefault(s_idx, []).append(
                            (str(call_id), norm_cmd)
                        )
                        cmd_tu_call_ids_by_cid[cid].add(str(call_id))
                    if s_idx in own_step_idx_by_cid[cid]:
                        is_send_msg = False
                        if tu_name == "send_message":
                            is_send_msg = True
                        elif tu_name == "" and "Message" in payload:
                            if call_id and str(call_id) in tool_by_call_id_by_cid[cid]:
                                is_send_msg = (
                                    tool_by_call_id_by_cid[cid][str(call_id)]
                                    == "send_message"
                                )
                            elif s_idx in tools_by_step_by_cid[cid]:
                                is_send_msg = (
                                    "send_message" in tools_by_step_by_cid[cid][s_idx]
                                    and "Recipient" in payload
                                )
                            else:
                                is_send_msg = True
                        if is_send_msg:
                            msg_text = extract_send_message_text(content)
                            if msg_text and msg_text.strip():
                                send_msgs_by_cid[cid].append(msg_text)
            elif b_type == "tool_result" and call_id:
                tr_by_cid_call_id[cid].setdefault(str(call_id), []).append(
                    (s_idx, content)
                )
            elif b_type == "system":
                bg_comp = parse_background_task_completion(content)
                if bg_comp is not None:
                    bg_tid, bg_code = bg_comp
                    bg_by_cid[cid].setdefault(bg_tid, []).append((s_idx, bg_code))
            elif b_type == "user" and s_idx in own_step_idx_by_cid[cid]:
                user_blocks_by_cid[cid].append((s_idx, content))

        te_updates: list[tuple[str | None, int | None, int, int, int]] = []
        wm_rows: list[tuple[Any, ...]] = []

        for r in batch:
            cid = str(r[0])
            parent_id = r[1]
            depth = r[2] or 0
            subagent_role = r[3]
            subagent_type = r[4] or ""
            is_subagent = bool(
                parent_id is not None or depth > 0 or subagent_role is not None
            )

            conv_tools = tools_by_cid[cid]
            cmd_tu_by_step = cmd_tu_by_cid_step[cid]
            cmd_tu_call_ids = cmd_tu_call_ids_by_cid[cid]
            tr_by_call_id = tr_by_cid_call_id[cid]
            bg_map = bg_by_cid[cid]

            step_cmd_ordinal: dict[int, int] = {}
            used_call_ids: set[str] = {
                str(t["call_id"])
                for t in conv_tools
                if t["tool_name"] == "run_command"
                and t["call_id"]
                and str(t["call_id"]) in cmd_tu_call_ids
            }
            for te in conv_tools:
                if te["tool_name"] != "run_command":
                    continue
                s_idx = te["step_index"]
                new_is_verify = 1 if is_verify_command(te["command_line"]) else 0
                new_call_id = te["call_id"]
                new_exit_code = te["exit_code"]
                new_is_error = te["is_error"]

                tu_candidates = cmd_tu_by_step.get(s_idx, [])
                matched_call_id: str | None = None
                if new_call_id and str(new_call_id) in cmd_tu_call_ids:
                    matched_call_id = str(new_call_id)
                elif tu_candidates:
                    ord_idx = step_cmd_ordinal.get(s_idx, 0)
                    step_cmd_ordinal[s_idx] = ord_idx + 1
                    if te["command_line"]:
                        for cand_cid, cand_cmd in tu_candidates:
                            if (
                                cand_cmd == te["command_line"]
                                and cand_cid not in used_call_ids
                            ):
                                matched_call_id = cand_cid
                                break
                    if (
                        matched_call_id is None
                        and ord_idx < len(tu_candidates)
                        and tu_candidates[ord_idx][0] not in used_call_ids
                    ):
                        matched_call_id = tu_candidates[ord_idx][0]
                    if matched_call_id is None:
                        for cand_cid, _ in tu_candidates:
                            if cand_cid not in used_call_ids:
                                matched_call_id = cand_cid
                                break
                    if matched_call_id is not None:
                        used_call_ids.add(matched_call_id)
                if matched_call_id and not new_call_id:
                    new_call_id = matched_call_id

                if matched_call_id:
                    tr_candidates = tr_by_call_id.get(matched_call_id, [])
                    tr_match = next(
                        ((tr_s, c) for tr_s, c in tr_candidates if tr_s > s_idx),
                        None,
                    )
                    if tr_match is not None:
                        tr_s, tr_content = tr_match
                        out_code, out_err = parse_tool_result_outcome(
                            "run_command", tr_content
                        )
                        if out_code is None:
                            bg_tid = extract_background_task_id(tr_content)
                            if bg_tid and bg_tid in bg_map:
                                bg_match = next(
                                    (
                                        bg_code
                                        for bg_s, bg_code in bg_map[bg_tid]
                                        if bg_s > tr_s
                                    ),
                                    None,
                                )
                                if bg_match is not None:
                                    out_code = bg_match
                                    out_err = 1 if bg_match not in (None, 0) else 0
                        new_exit_code = out_code
                        new_is_error = out_err

                if new_is_verify and not te["is_verify_cmd"]:
                    verify_cmds_marked += 1

                if (
                    new_call_id != te["call_id"]
                    or new_exit_code != te["exit_code"]
                    or new_is_error != te["is_error"]
                    or new_is_verify != te["is_verify_cmd"]
                ):
                    te_updates.append(
                        (
                            new_call_id,
                            new_exit_code,
                            new_is_error,
                            new_is_verify,
                            te["id"],
                        )
                    )
                    te["call_id"] = new_call_id
                    te["exit_code"] = new_exit_code
                    te["is_error"] = new_is_error
                    te["is_verify_cmd"] = new_is_verify

            has_plan_artifact = 0
            swarm_tool_calls = 0
            first_repo_edit_step: int | None = None
            for te in conv_tools:
                if te["is_inherited"]:
                    continue
                t_path = te["target_path"]
                t_name = te["tool_name"]
                if t_path and is_plan_exec_path(t_path):
                    has_plan_artifact = 1
                if t_name in SWARM_COORDINATION_TOOLS:
                    swarm_tool_calls += 1
                if (
                    first_repo_edit_step is None
                    and t_name in EDIT_ACTION_TOOLS
                    and not is_brain_artifact_path(t_path)
                ):
                    first_repo_edit_step = te["step_index"]

            pre_edit_pair, post_edit_pair, pre_edit_agent, post_edit_agent = (
                compute_edit_phase_timings(
                    steps_by_cid[cid],
                    first_repo_edit_step=first_repo_edit_step,
                    is_subagent=is_subagent,
                )
            )

            post_edit_user_turns = 0
            post_edit_approvals = 0
            post_edit_defects = 0
            post_edit_reworks = 0
            post_edit_gates = 0
            if first_repo_edit_step is not None:
                for u_step_idx, u_content in user_blocks_by_cid[cid]:
                    if u_step_idx <= first_repo_edit_step:
                        continue
                    post_edit_user_turns += 1
                    u_cls = classify_user_turn(u_content)
                    if u_cls == "approval":
                        post_edit_approvals += 1
                    elif u_cls == "defect_report":
                        post_edit_defects += 1
                    elif u_cls == "rework_steering":
                        post_edit_reworks += 1
                    elif u_cls == "workflow_gate":
                        post_edit_gates += 1

            verify_cmds, verify_passes, verify_fails, first_verify_passed = (
                summarize_verify_outcomes(conv_tools)
            )

            goldfish_verdict_name: str | None = None
            goldfish_blockers = 0
            goldfish_majors = 0
            goldfish_minors = 0
            if subagent_type and "goldfish" in str(subagent_type).lower():
                gv = parse_goldfish_verdict(
                    "\n\n".join(send_msgs_by_cid[cid]), str(subagent_type)
                )
                goldfish_verdict_name = gv.verdict
                goldfish_blockers = gv.blockers
                goldfish_majors = gv.majors
                goldfish_minors = gv.minors

            wm_rows.append(
                build_workflow_metrics_row(
                    cid,
                    {
                        "first_repo_edit_step": first_repo_edit_step,
                        "pre_edit_pairing_seconds": pre_edit_pair,
                        "post_edit_pairing_seconds": post_edit_pair,
                        "pre_edit_agent_seconds": pre_edit_agent,
                        "post_edit_agent_seconds": post_edit_agent,
                        "has_plan_artifact": has_plan_artifact,
                        "swarm_tool_calls": swarm_tool_calls,
                        "post_edit_user_turns": post_edit_user_turns,
                        "post_edit_approvals": post_edit_approvals,
                        "post_edit_defects": post_edit_defects,
                        "post_edit_reworks": post_edit_reworks,
                        "post_edit_gates": post_edit_gates,
                        "goldfish_verdict": goldfish_verdict_name,
                        "goldfish_blockers": goldfish_blockers,
                        "goldfish_majors": goldfish_majors,
                        "goldfish_minors": goldfish_minors,
                        "verify_cmds": verify_cmds,
                        "verify_passes": verify_passes,
                        "verify_fails": verify_fails,
                        "first_verify_passed": first_verify_passed,
                    },
                )
            )

        if te_updates:
            conn.executemany(te_update_sql, te_updates)
            tools_updated += len(te_updates)
        if wm_rows:
            conn.executemany(WORKFLOW_METRICS_UPSERT_SQL, wm_rows)
            conversations_updated += len(wm_rows)
        conn.commit()

    return {
        "conversations_updated": conversations_updated,
        "tools_updated": tools_updated,
        "verify_cmds_marked": verify_cmds_marked,
    }


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(
        description="Antigravity Historical Analytics Backfill"
    )
    parser.add_argument(
        "--conversation-id",
        type=str,
        default=None,
        help="Backfill a specific conversation ID",
    )
    parser.add_argument("--force", action="store_true", help="Force re-indexing")
    parser.add_argument(
        "--db-path",
        type=Path,
        default=None,
        help="Target SQLite database file path",
    )
    parser.add_argument(
        "--conversations-dir",
        type=Path,
        default=None,
        help="Path to native conversations directory (~/.gemini/antigravity/conversations)",
    )
    parser.add_argument(
        "--missing-only",
        action="store_true",
        help="Only backfill conversations missing from DB or with newer transcripts (plus their parent coordinators)",
    )
    parser.add_argument(
        "--since",
        type=str,
        default=None,
        help="Only backfill conversations whose transcript mtime is at or after this ISO date/timestamp",
    )
    parser.add_argument(
        "--include-children",
        action="store_true",
        help="When used with --conversation-id, also backfill dispatched child subagents/workers",
    )
    parser.add_argument(
        "--recalibrate-quota",
        action="store_true",
        help="Bypass prior EMA smoothing when recalibrating quota capacity after backfill",
    )
    parser.add_argument(
        "--workflow-roi-only",
        action="store_true",
        help="Repair tool_executions exit codes/verify flags and rebuild workflow_metrics from existing SQLite data only",
    )
    parser.add_argument(
        "--correlate-git",
        action="store_true",
        help="Correlate root sessions with local git history into git_session_correlations",
    )
    parser.add_argument(
        "--git-days",
        type=int,
        default=90,
        help="Lookback window in days for --correlate-git (default: 90)",
    )
    parser.add_argument(
        "--project",
        type=str,
        default=None,
        help="Optional project filter for --correlate-git",
    )
    args = parser.parse_args()
    target_db = Path(args.db_path) if args.db_path else DEFAULT_DB_PATH
    init_db(target_db)

    has_backfill_flags = bool(
        args.force
        or args.missing_only
        or args.since
        or args.conversation_id
        or args.include_children
        or args.recalibrate_quota
    )
    run_full = (not args.workflow_roi_only and not args.correlate_git) or (
        args.correlate_git and has_backfill_flags and not args.workflow_roi_only
    )
    if run_full:
        run_backfill(
            conversation_id=args.conversation_id,
            force=args.force,
            db_path=target_db,
            conversations_dir=args.conversations_dir,
            missing_only=args.missing_only,
            since=args.since,
            include_children=args.include_children,
            recalibrate_quota=args.recalibrate_quota,
        )

    if args.workflow_roi_only or args.correlate_git:
        conn = get_db_connection(target_db)
        try:
            if args.workflow_roi_only:
                wm_stats = backfill_workflow_metrics_from_db(conn)
                print(
                    f"Workflow ROI DB backfill complete: "
                    f"{wm_stats['conversations_updated']} conversations, "
                    f"{wm_stats['tools_updated']} tools updated, "
                    f"{wm_stats['verify_cmds_marked']} verify commands marked."
                )
            if args.correlate_git:
                git_stats = correlate_all_projects(
                    conn,
                    since_days=args.git_days,
                    project=args.project,
                )
                print(f"Git correlation complete: {git_stats}")
        finally:
            conn.close()
