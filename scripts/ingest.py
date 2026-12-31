#!/usr/bin/env -S uv run --no-project
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""
Antigravity Context Monitor & Intelligence Engine
-------------------------------------------------
Lifecycle hook script triggered via PostInvocation.
Performs lightweight, zero-overhead transcript analysis:
1. Updates offline clean artifact ~/.gemini/antigravity/brain/<id>/context_usage.md
2. Syncs structured session, efficiency, MCP, and velocity metrics to centralized SQLite DB (~/.gemini/antigravity/analytics.db)
3. Returns empty JSON {} to keep conversation context 100% clean.
"""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time
from typing import Any

_root = Path(__file__).resolve().parent.parent
if str(_root / "src") not in sys.path:
    sys.path.insert(0, str(_root / "src"))

from context_monitor.db import (  # noqa: E402
    DEFAULT_DB_PATH,
    get_db_connection,
    init_db,
    refresh_conversation_rollups,
)
from context_monitor.diff import DiffResult, diff_block_lists  # noqa: E402
from context_monitor.fork import extract_native_fork_info  # noqa: E402
from context_monitor.formats import BlockParser, format_block_storage_content  # noqa: E402
from context_monitor.html_report import generate_html_report  # noqa: E402
from context_monitor.pricing import (  # noqa: E402
    DEFAULT_MODEL,
    calculate_step_cost,
    extract_model_switch,
    extract_native_step_tokens,
    get_model_context_limit,
    get_pricing_key,
    is_3p_pricing_key,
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
    load_project_registry,
    resolve_project_name,
)
from context_monitor.quota import (  # noqa: E402
    calculate_quota_metrics,
    format_quota_pct,
    format_reset_countdown,
    get_hourly_activity_profile,
    is_reset_expired,
    sync_and_get_quota_state,
)
from context_monitor.settings import should_generate_artifacts  # noqa: E402
from context_monitor.timings import (  # noqa: E402
    compute_edit_phase_timings,
    compute_session_timings,
)
from context_monitor.tools import (  # noqa: E402
    EDIT_ACTION_TOOLS,
    count_edited_lines,
    extract_tool_target_path,
)
from context_monitor.velocity import (  # noqa: E402
    compute_active_velocity,
    safe_float_metric,
)
from context_monitor.workflow_roi import (  # noqa: E402
    SWARM_COORDINATION_TOOLS,
    classify_user_turn,
    extract_background_task_id,
    is_brain_artifact_path,
    is_plan_exec_path,
    is_verify_command,
    parse_background_task_completion,
    parse_goldfish_verdict,
    parse_tool_result_outcome,
    summarize_verify_outcomes,
)

CHARS_PER_TOKEN = 3.8


def format_tokens(n: int | float) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}M"
    elif n >= 1_000:
        return f"{n / 1_000:.1f}k"
    return str(int(n))


def format_ephemeral_status(
    active_pct: float,
    active_tokens: int | float,
    active_max: int | float,
    added_tok: int | float = 0,
    turn_cost: float = 0.0,
    quota_metrics: dict | None = None,
    *,
    session_cost: float | None = None,
    turn_wk_pct: float | None = None,
    diff_res: Any = None,
    fleet_cost: float | None = None,
    fleet_wk_pct: float | None = None,
    fleet_agent_count: int = 1,
) -> str:
    """Formats transient progress / status line for Antigravity 2.0 ephemeral display.

    Invariant: Zero context pollution - ephemeral messages only, never written to
    transcript.jsonl.
    """
    if diff_res and getattr(diff_res, "compaction_detected", False):
        pruned_steps = getattr(diff_res, "pruned_step_indices", [])
        p_min = min(pruned_steps) if pruned_steps else 0
        p_max = max(pruned_steps) if pruned_steps else 0
        rem_toks = getattr(diff_res, "removed_tokens", 0)
        return (
            f"Context Compaction Detected: Pruned steps #{p_min}–#{p_max} "
            f"(~{format_tokens(rem_toks)} tokens freed across {len(diff_res.removed)} blocks). "
            f"Active window: {active_pct:.1f}% ({format_tokens(active_tokens)}/{format_tokens(active_max)})."
        )

    if active_pct >= 80.0:
        return (
            f"Context Warning: Window at {active_pct:.1f}% capacity "
            f"({format_tokens(active_tokens)} / {format_tokens(active_max)} tokens). "
            f"Consider summarizing or resetting conversation."
        )

    delta_str = f" · +{format_tokens(added_tok)} tok this turn" if added_tok > 0 else ""
    ctx_prefix = (
        f"Context: {active_pct:.1f}% ({format_tokens(active_tokens)} / "
        f"{format_tokens(active_max)} tokens){delta_str}"
    )

    effective_cost = session_cost if session_cost is not None else turn_cost

    has_valid_quota = False
    if quota_metrics and isinstance(quota_metrics, dict):
        has_rem = quota_metrics.get("weekly_remaining_pct") is not None
        wk_cd_raw = quota_metrics.get("weekly_reset_countdown")
        wk_r_time = str(quota_metrics.get("weekly_reset_time") or "")
        wk_expired = bool(quota_metrics.get("weekly_is_expired")) or (
            bool(wk_r_time)
            and is_reset_expired(wk_r_time)
            and (not wk_cd_raw or wk_cd_raw == "0m")
        )
        has_reset = bool(wk_cd_raw or wk_r_time)
        if has_rem and has_reset and not wk_expired:
            has_valid_quota = True

    if not has_valid_quota:
        if fleet_agent_count > 1 and fleet_cost is not None:
            return (
                f"{ctx_prefix} · Fleet ({fleet_agent_count}) Value: ${fleet_cost:,.2f}"
            )
        return f"{ctx_prefix} · Session Value: ${effective_cost:,.2f}"

    sess_wk_pct = quota_metrics.get("session_weekly_pct")
    if sess_wk_pct is None:
        sess_wk_pct = quota_metrics.get(
            "thread_weekly_pct", quota_metrics.get("weekly_pct", 0.0)
        )

    if fleet_agent_count > 1 and fleet_cost is not None:
        if fleet_wk_pct is not None:
            eff_fleet_wk_pct = fleet_wk_pct
        elif effective_cost and effective_cost > 0 and sess_wk_pct is not None:
            eff_fleet_wk_pct = (fleet_cost / effective_cost) * float(sess_wk_pct)
        else:
            eff_fleet_wk_pct = sess_wk_pct or 0.0
        sess_part = f"Fleet ({fleet_agent_count}): {format_quota_pct(eff_fleet_wk_pct, 2)} wk (${fleet_cost:,.2f})"
    else:
        sess_part = (
            f"Session: {format_quota_pct(sess_wk_pct, 2)} wk (${effective_cost:,.2f})"
        )

    rem_wk_pct = quota_metrics.get("weekly_remaining_pct", 100.0)
    reset_cd = quota_metrics.get("weekly_reset_countdown") or format_reset_countdown(
        str(quota_metrics.get("weekly_reset_time") or "")
    )
    reset_str = f" ({reset_cd})" if reset_cd else ""
    quota_part = f"Quota: {format_quota_pct(rem_wk_pct, 1)} wk{reset_str}"

    parts = [ctx_prefix, sess_part]
    if turn_wk_pct is not None and round(turn_wk_pct, 2) > 0:
        parts.append(f"+{format_quota_pct(turn_wk_pct, 2)} turn")
    parts.append(quota_part)

    rem_5h_pct = quota_metrics.get("five_hour_remaining_pct")
    if rem_5h_pct is not None and rem_5h_pct < 25.0:
        cd_5h_raw = quota_metrics.get("five_hour_reset_countdown")
        r_time_5h = str(quota_metrics.get("five_hour_reset_time") or "")
        five_h_expired = bool(quota_metrics.get("five_hour_is_expired")) or (
            bool(r_time_5h)
            and is_reset_expired(r_time_5h)
            and (not cd_5h_raw or cd_5h_raw == "0m")
        )
        if not five_h_expired:
            cd_5h = cd_5h_raw or format_reset_countdown(r_time_5h)
            cd_5h_str = f" ({cd_5h})" if cd_5h else ""
            parts.append(f"5h Limit: {format_quota_pct(rem_5h_pct, 1)}{cd_5h_str}")

    return " · ".join(parts)


def detect_model(transcript_path: Path) -> tuple[str, str, int]:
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


def extract_file_basename(content: str) -> str:
    m = re.search(r"File Path:\s*`?(?:file://)?([^`\r\n]+)`?", content)
    if m:
        path_str = m.group(1).strip()
        return Path(path_str).name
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


def classify_phase(step_type: str, tool_name: str) -> str:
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


def resolve_preferred_transcript_path(transcript_path: Path | str) -> Path:
    """Prefer non-empty transcript_full.jsonl over transcript.jsonl when available."""
    p = Path(transcript_path)
    if p.is_dir():
        for rel_path, require_non_empty in (
            (Path(".system_generated") / "logs" / "transcript_full.jsonl", True),
            (Path(".system_generated") / "logs" / "transcript.jsonl", False),
            (Path("transcript_full.jsonl"), True),
            (Path("transcript.jsonl"), False),
        ):
            candidate = p / rel_path
            try:
                if candidate.is_file():
                    if not require_non_empty or candidate.stat().st_size > 0:
                        return candidate
            except OSError:
                continue
        return p / "transcript.jsonl"

    if p.name == "transcript.jsonl":
        full_candidate = p.parent / "transcript_full.jsonl"
        try:
            if full_candidate.is_file() and full_candidate.stat().st_size > 0:
                return full_candidate
        except OSError:
            pass
    return p


def analyze_transcript(
    transcript_path: Path | str,
    initial_model: str | None = None,
    *,
    include_tool_schemas: bool = False,
    cid: str | None = None,
    conversations_dir: Path | None = None,
) -> dict:
    transcript_path = Path(transcript_path)
    if cid is None:
        p = transcript_path.resolve()
        if (
            p.name in ("transcript.jsonl", "transcript_full.jsonl")
            and p.parent.name == "logs"
            and len(p.parents) >= 3
            and p.parents[1].name == ".system_generated"
        ):
            cid = p.parents[2].name
        elif (
            p.name in ("transcript.jsonl", "transcript_full.jsonl")
            and p.parent.name == "logs"
            and len(p.parents) >= 2
        ):
            cid = p.parents[1].name
        elif "brain" in p.parts:
            b_idx = p.parts.index("brain")
            if b_idx + 1 < len(p.parts):
                cid = p.parts[b_idx + 1]
        elif p.is_dir():
            cid = p.name
        elif p.name in ("transcript.jsonl", "transcript_full.jsonl"):
            cid = p.parent.name
        else:
            cid = p.stem

    if cid and cid.endswith(".db"):
        cid = cid[:-3]

    transcript_path = resolve_preferred_transcript_path(transcript_path)

    native_step_models = (
        extract_native_step_models(cid, conversations_dir=conversations_dir)
        if cid
        else {}
    )
    fork_info = (
        extract_native_fork_info(cid, conversations_dir=conversations_dir)
        if cid
        else None
    )
    forked_from_id = fork_info.forked_from_id if fork_info else None
    fork_step_index = fork_info.fork_step_index if fork_info else None

    steps = []
    category_stats = {}
    total_chars = 0
    total_thinking_tokens = 0
    user_prompts = 0
    redundant_reads = 0
    lines_written = 0
    lines_edited = 0
    failed_tool_calls = 0
    seen_files = set()
    pending_tool_calls = []
    pending_bg_tasks: dict[str, dict] = {}
    send_message_texts: list[str] = []
    own_user_inputs: list[tuple[int, str]] = []
    first_repo_edit_step: int | None = None
    has_plan_artifact = 0
    swarm_tool_calls = 0
    tool_execs = []
    parsed_blocks = []
    block_parser = BlockParser()
    title = ""
    first_start_time = None
    own_start_time = None
    end_time = None
    first_model = initial_model
    if initial_model is None:
        cur_model = DEFAULT_MODEL
        models_used = []
        model_transitions = []
    else:
        cur_model = initial_model
        models_used = [cur_model]
        model_transitions = [cur_model]
    registry = load_project_registry()
    project_tracker = ProjectTracker(registry)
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

            step_idx = step.get("step_index", len(steps) + 1)
            is_inherited = (
                fork_step_index is not None and step_idx <= fork_step_index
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
                if first_start_time is None:
                    first_start_time = created_at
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
                        clean_path = extract_tool_target_path(tc_args)
                        raw_cmd = tc_args.get("CommandLine")
                        cmd_line = (
                            str(raw_cmd).strip("\"'")
                            if raw_cmd not in (None, "")
                            else None
                        )
                        if cmd_line == "":
                            cmd_line = None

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
                                pending_subagent_specs.extend(extract_swarm_specs(tc_args))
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
                            "step_index": step_idx,
                            "call_id": call_id,
                            "tool_name": stored_tool_name,
                            "mcp_server": mcp_server,
                            "mcp_tool": mcp_tool,
                            "target_path": clean_path,
                            "command_line": cmd_line,
                            "exit_code": None,
                            "is_error": 0,
                            "is_verify_cmd": (
                                1
                                if (
                                    stored_tool_name == "run_command"
                                    and is_verify_command(cmd_line)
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
                if "<USER_REQUEST>" in clean and "</USER_REQUEST>" in clean:
                    s = clean.find("<USER_REQUEST>") + len("<USER_REQUEST>")
                    e = clean.find("</USER_REQUEST>")
                    clean = clean[s:e].strip()
                detail = clean[:60] + ("..." if len(clean) > 60 else "")
                if not title and clean:
                    title = clean[:120]

            elif step_type == "CHECKPOINT":
                activity = "Session Summary"
                tool_or_source = "System"
                category = "Session Summaries (Checkpoint)"
                pending_tool_calls = []
                detail = "Context truncation summary"

            elif step_type == "SYSTEM_MESSAGE":
                activity = "Background Task Output"
                tool_or_source = "System Task"
                category = "System: Background Task Outputs"
                pending_tool_calls = []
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

            elif step_type == "EPHEMERAL_MESSAGE":
                activity = "System Ephemeral Status"
                tool_or_source = "Hook / System"
                category = "System: Ephemeral Injections"
                pending_tool_calls = []
                clean = re.sub(r"\s+", " ", content).strip()
                detail = clean[:60] + ("..." if len(clean) > 60 else "")

            elif step_type == "GENERIC":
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
                    bg_tid = extract_background_task_id(content)
                    if bg_tid:
                        pending_bg_tasks[bg_tid] = te_ref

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
                            cid_found = pa.get("id") or pa.get("conversationId")
                            if not cid_found:
                                continue
                            matched = False
                            for ds in dispatched_subagents:
                                if ds.get("id") == cid_found:
                                    if pa.get("role") and (
                                        ds.get("role") in (None, "", "Autonomous Worker")
                                        or pa.get("role") != "Autonomous Worker"
                                    ):
                                        ds["role"] = pa["role"]
                                    if pa.get("type"):
                                        ds["type"] = pa["type"]
                                    if pa.get("model"):
                                        ds["model"] = pa["model"]
                                    matched = True
                                    break
                            if not matched:
                                dispatched_subagents.append(
                                    {
                                        "id": cid_found,
                                        "role": pa.get("role", "Autonomous Worker"),
                                        "type": pa.get("type", "self"),
                                        "model": pa.get("model", "inherit"),
                                        "step_index": step_idx,
                                    }
                                )
                    detail = (
                        f"Active subagent(s): {len(parsed_agents)}"
                        if parsed_agents
                        else "Manage subagents"
                    )
                elif is_swarm_dispatch_output(tool_name, content):
                    activity = "Swarm Worker Dispatched"
                    tool_or_source = "`swarm`"
                    category = "Tool Output: `swarm`"
                    parsed_workers = (
                        []
                        if is_error
                        else parse_swarm_add_output(content)
                    )
                    if not is_inherited:
                        if not parsed_workers and is_error and pending_subagent_specs:
                            if is_swarm_add_tool_call(tool_name, tool_args) or not tool_args:
                                pop_count = min(
                                    (len(extract_swarm_specs(tool_args)) or 1)
                                    if tool_args
                                    else 1,
                                    len(pending_subagent_specs),
                                )
                                for _ in range(pop_count):
                                    pending_subagent_specs.pop(0)
                        for pw in parsed_workers:
                            spec = (
                                pending_subagent_specs.pop(0)
                                if pending_subagent_specs
                                else {}
                            )
                            ch_id = pw["id"]
                            role = (
                                pw.get("role")
                                or spec.get("role")
                                or spec.get("Role")
                                or "Swarm Worker"
                            )
                            sub_type = (
                                pw.get("type")
                                or spec.get("type")
                                or spec.get("TypeName")
                                or "worker"
                            )
                            model = pw.get("model")
                            if not model or model == "inherit":
                                model = spec.get("model") or spec.get("Model") or "inherit"

                            matched = False
                            for ds in dispatched_subagents:
                                if ds.get("id") == ch_id:
                                    if role and (
                                        ds.get("role")
                                        in (None, "", "Autonomous Worker", "Swarm Worker")
                                        or role not in ("Autonomous Worker", "Swarm Worker")
                                    ):
                                        ds["role"] = role
                                    if sub_type:
                                        ds["type"] = sub_type
                                    if model and model != "inherit":
                                        ds["model"] = model
                                    if ds.get("step_index") is None:
                                        ds["step_index"] = step_idx
                                    matched = True
                                    break
                            if not matched:
                                dispatched_subagents.append(
                                    {
                                        "id": ch_id,
                                        "role": role,
                                        "type": sub_type,
                                        "model": model or "inherit",
                                        "step_index": step_idx,
                                    }
                                )
                    detail = (
                        f"Dispatched {len(parsed_workers)} swarm worker(s)"
                        if parsed_workers
                        else "Swarm dispatch"
                    )
                elif tool_name == "swarm":
                    if not is_inherited and pending_subagent_specs and (
                        is_swarm_add_tool_call(tool_name, tool_args)
                        or (not tool_args and (is_error or "Encountered error" in content))
                    ):
                        pop_count = min(
                            (len(extract_swarm_specs(tool_args)) or 1)
                            if tool_args
                            else 1,
                            len(pending_subagent_specs),
                        )
                        for _ in range(pop_count):
                            pending_subagent_specs.pop(0)
                    activity = "Tool: swarm"
                    tool_or_source = "`swarm`"
                    category = "Tool Output: Other"
                    clean = re.sub(r"\s+", " ", content).strip()
                    detail = clean[:60] + ("..." if len(clean) > 60 else "")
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
            category_stats[category] = category_stats.get(category, 0) + step_chars

            step_record = {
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

    start_time = own_start_time or first_start_time
    total_tokens = int(total_chars / CHARS_PER_TOKEN)
    own_steps = [
        s
        for s in steps
        if not (fork_step_index is not None and s["step_index"] <= fork_step_index)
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

    if first_model is None and native_step_models:
        first_model, cur_model, models_used, model_transitions = (
            apply_native_step_models_fallback(
                native_step_models, steps, fork_step_index=fork_step_index
            )
        )

    has_explicit_model = bool(first_model is not None)
    if first_model is None:
        first_model = cur_model
        if not models_used:
            models_used = [cur_model]
        if not model_transitions:
            model_transitions = [cur_model]

    own_models_used = list(
        dict.fromkeys(s["model_name"] for s in own_steps if s.get("model_name"))
    )
    own_model_transitions: list[str] = []
    for s in own_steps:
        m = s.get("model_name")
        if m and (not own_model_transitions or own_model_transitions[-1] != m):
            own_model_transitions.append(m)
    if own_models_used:
        models_used = own_models_used
        model_transitions = own_model_transitions

    # Append dynamically loaded tool schemas if explicitly requested
    if include_tool_schemas:
        parsed_blocks.extend(block_parser.load_tool_schemas())

    # Calculate billed cost based on steps
    cost_summary = recompute_step_costs(
        steps, cur_model, fork_step_index=fork_step_index
    )
    total_billed_cost = cost_summary["billed_cost"]
    total_billed_input_tokens = int(cost_summary["billed_input_tokens"])
    total_billed_output_tokens = int(cost_summary["billed_output_tokens"])
    total_cache_read_tokens = int(cost_summary["cache_read_tokens"])
    total_cache_savings_cost = float(cost_summary["cache_savings_cost"])
    running_ctx = int(cost_summary["active_context_tokens"])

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

    resolved_tp = transcript_path.resolve()
    if (
        resolved_tp.parent.name == "logs"
        and len(resolved_tp.parents) >= 3
        and resolved_tp.parents[1].name == ".system_generated"
    ):
        brain_conv_dir = resolved_tp.parents[2]
        meta_children = discover_brain_dispatched_subagents(
            brain_conv_dir, cid or brain_conv_dir.name
        )
        by_id = {
            ds["id"]: ds
            for ds in dispatched_subagents
            if isinstance(ds, dict) and ds.get("id")
        }
        for mc in meta_children:
            mc_id = mc.get("id")
            if not mc_id:
                continue
            mc_step = mc.get("step_index")
            if (
                mc_step is not None
                and fork_step_index is not None
                and mc_step <= fork_step_index
            ):
                continue
            if mc_id in by_id:
                ds = by_id[mc_id]
                mc_role = mc.get("role")
                if mc_role and ds.get("role") in (
                    None,
                    "",
                    "Autonomous Worker",
                    "Swarm Worker",
                ):
                    ds["role"] = mc_role
                mc_type = mc.get("type")
                if mc_type and ds.get("type") in (None, "", "self"):
                    ds["type"] = mc_type
                mc_model = mc.get("model")
                if (
                    mc_model
                    and mc_model != "inherit"
                    and ds.get("model") in (None, "", "inherit")
                ):
                    ds["model"] = mc_model
                if ds.get("step_index") is None and mc.get("step_index") is not None:
                    ds["step_index"] = mc["step_index"]
            else:
                by_id[mc_id] = mc
                dispatched_subagents.append(mc)

    project = project_tracker.resolve()

    result = {
        "title": title or "Active Session",
        "start_time": start_time,
        "end_time": end_time,
        "duration_seconds": duration_seconds,
        "active_agent_seconds": active_agent_seconds,
        "active_pairing_seconds": active_pairing_seconds,
        "velocity": velocity,
        "thinking_tokens": total_thinking_tokens,
        "user_prompts": user_prompts,
        "tool_calls_count": sum(
            1 for te in tool_execs if not te.get("is_inherited")
        ),
        "redundant_file_reads": redundant_reads,
        "lines_written": lines_written,
        "lines_edited": lines_edited,
        "failed_tool_calls": failed_tool_calls,
        "billed_cost": total_billed_cost,
        "billed_input_tokens": total_billed_input_tokens,
        "billed_output_tokens": total_billed_output_tokens,
        "cache_read_tokens": total_cache_read_tokens,
        "cache_savings_cost": total_cache_savings_cost,
        "latest_model": cur_model,
        "models_used": models_used,
        "model_transitions": model_transitions,
        "latest_max_tokens": get_model_context_limit(cur_model),
        "project": project,
        "steps": steps,
        "total_steps": len(own_steps),
        "total_chars": total_chars,
        "total_tokens": total_tokens,
        "active_context_tokens": running_ctx,
        "category_stats": category_stats,
        "tool_executions": tool_execs,
        "parsed_blocks": parsed_blocks,
        "parent_id": detected_parent_id,
        "forked_from_id": forked_from_id,
        "fork_step_index": fork_step_index,
        "dispatched_subagents": dispatched_subagents,
        "has_explicit_model": has_explicit_model,
        "send_message_texts": send_message_texts,
        "first_repo_edit_step": first_repo_edit_step,
        "workflow_metrics": workflow_metrics,
    }
    if detected_subagent_role:
        result["subagent_role"] = detected_subagent_role
    if detected_subagent_type:
        result["subagent_type"] = detected_subagent_type
    return result


_STEP_INSERT_COLS = (
    "conversation_id, step_index, created_at, source, step_type, category, activity, "
    "tool_or_source, characters, est_tokens, thinking_tokens, phase, model_name, detail, "
    "billed_cost, billed_input_tokens, billed_output_tokens, cache_read_tokens, "
    "cache_savings_cost, is_inherited"
)


def _apply_recomputed_costs(analysis: dict, recomputed: dict) -> None:
    """Copy recomputed billing and active-context metrics onto an analysis dict."""
    analysis["billed_cost"] = recomputed["billed_cost"]
    analysis["billed_input_tokens"] = recomputed["billed_input_tokens"]
    analysis["billed_output_tokens"] = recomputed["billed_output_tokens"]
    analysis["cache_read_tokens"] = recomputed["cache_read_tokens"]
    analysis["cache_savings_cost"] = recomputed["cache_savings_cost"]
    analysis["active_context_tokens"] = recomputed["active_context_tokens"]


def _build_step_row_tuple(cid: str, s: dict, active_model: str) -> tuple:
    """Build the 20-column parameter tuple for inserting a step row."""
    return (
        cid,
        s["step_index"],
        s["created_at"],
        s["source"],
        s["step_type"],
        s["category"],
        s["activity"],
        s["tool_or_source"],
        s["characters"],
        s["est_tokens"],
        s.get("thinking_tokens", 0),
        s.get("phase", "reasoning"),
        s.get("model_name", active_model),
        s["detail"],
        s.get("billed_cost", 0.0),
        s.get("billed_input_tokens", 0),
        s.get("billed_output_tokens", 0),
        int(s.get("cache_read_tokens", 0) or 0),
        float(s.get("cache_savings_cost", 0.0) or 0.0),
        int(s.get("is_inherited", 0) or 0),
    )


def _is_schema_mismatch_error(exc: sqlite3.OperationalError) -> bool:
    """Return True when OperationalError indicates an unmigrated or empty schema."""
    msg = str(exc).lower()
    return (
        "no such column" in msg
        or "has no column named" in msg
        or "no such table" in msg
    )


DEFAULT_BRAIN_DIR = Path(os.path.expanduser("~/.gemini/antigravity/brain"))
CHILD_SYNC_TIME_BUDGET_SEC = 2.5


def _resolve_brain_dir_from_transcript(transcript_path: str | None) -> Path:
    """Resolve the brain root directory from a transcript path, falling back to DEFAULT_BRAIN_DIR."""
    if transcript_path:
        p = Path(transcript_path)
        parts = p.parts
        if "brain" in parts:
            idx = parts.index("brain")
            return Path(*parts[: idx + 1])
    return DEFAULT_BRAIN_DIR


def _parse_iso_to_utc_ts(ts_str: str | None) -> float | None:
    """Parse an ISO-8601 timestamp string into a UTC epoch float."""
    if not ts_str or not isinstance(ts_str, str):
        return None
    try:
        dt = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


def _read_transcript_tail_metadata(
    transcript_path: str,
) -> tuple[int | None, str | None]:
    """Read (step_index, created_at) from the last non-empty JSONL line without scanning the whole file."""
    try:
        file_size = os.path.getsize(transcript_path)
        if file_size <= 0:
            return None, None
        chunk_size = min(file_size, 65536)
        with open(transcript_path, "rb") as f:
            f.seek(file_size - chunk_size)
            tail = f.read(chunk_size)
        for raw_line in reversed(tail.splitlines()):
            line = raw_line.strip()
            if not line:
                continue
            obj = json.loads(line.decode("utf-8", errors="replace"))
            if not isinstance(obj, dict):
                return None, None
            step_idx = obj.get("step_index")
            created_at = obj.get("created_at")
            return (
                int(step_idx) if isinstance(step_idx, int) else None,
                str(created_at) if isinstance(created_at, str) and created_at else None,
            )
    except Exception:
        return None, None
    return None, None


def _sync_stale_fleet_children(
    conn: sqlite3.Connection,
    *,
    root_id: str,
    current_cid: str,
    brain_dir: Path | None = None,
    conversations_dir: Path | None = None,
    time_budget_sec: float = CHILD_SYNC_TIME_BUDGET_SEC,
) -> int:
    """Sync dispatched fleet children whose transcripts on disk are newer than DB state.

    Swarm workers and custom/plugin subagents do not always receive PostInvocation hooks
    from the host, leaving their parent-created stub rows at 0 steps / $0.00. Running a
    bounded staleness check during the parent's PostInvocation hook keeps fleet usage
    accurate in real time while respecting the hook timeout.
    """
    if not root_id or time_budget_sec <= 0:
        return 0
    base_brain = brain_dir if brain_dir is not None else DEFAULT_BRAIN_DIR
    if not base_brain.exists():
        return 0

    deadline = time.monotonic() + time_budget_sec
    visited: set[str] = {current_cid}
    synced = 0

    # Up to 3 passes to pick up grandchildren discovered when a child is synced.
    for _ in range(3):
        if time.monotonic() >= deadline:
            break

        rows = conn.execute(
            """
            SELECT
                c.id,
                COALESCE(c.total_steps, 0) AS total_steps,
                c.updated_at,
                (SELECT MAX(s.step_index) FROM steps s WHERE s.conversation_id = c.id) AS max_step_index
            FROM conversations c
            WHERE (c.root_id = ? OR c.parent_id = ?) AND c.id != ?
            """,
            (root_id, root_id, current_cid),
        ).fetchall()

        candidates: list[tuple[int, float, str, str]] = []
        for row in rows:
            child_id = row[0]
            if not child_id or child_id in visited:
                continue
            total_steps = int(row[1] or 0)
            updated_at = row[2]
            max_step_index = row[3]

            raw_tx = (
                base_brain
                / child_id
                / ".system_generated"
                / "logs"
                / "transcript.jsonl"
            )
            child_tx = resolve_preferred_transcript_path(str(raw_tx))
            if not os.path.exists(child_tx):
                visited.add(child_id)
                continue
            try:
                st = os.stat(child_tx)
            except OSError:
                visited.add(child_id)
                continue
            if st.st_size <= 0:
                visited.add(child_id)
                continue

            is_stub = max_step_index is None
            if is_stub:
                candidates.append((0, -st.st_mtime, child_id, child_tx))
                continue

            last_step_idx, last_created_at = _read_transcript_tail_metadata(child_tx)
            if last_step_idx is not None:
                is_stale = last_step_idx > int(max_step_index) or bool(
                    last_created_at and updated_at and last_created_at != updated_at
                )
            else:
                upd_ts = _parse_iso_to_utc_ts(updated_at)
                is_stale = upd_ts is None or st.st_mtime > upd_ts + 2.0

            if is_stale:
                candidates.append((1, -st.st_mtime, child_id, child_tx))
            else:
                visited.add(child_id)

        if not candidates:
            break

        candidates.sort(key=lambda item: (item[0], item[1]))
        for _, _, child_id, child_tx in candidates:
            if time.monotonic() >= deadline:
                return synced
            visited.add(child_id)
            try:
                child_analysis = analyze_transcript(
                    child_tx, cid=child_id, conversations_dir=conversations_dir
                )
                child_model = child_analysis.get("latest_model", DEFAULT_MODEL)
                _sync_to_sqlite_body(
                    conn,
                    child_id,
                    child_model,
                    child_analysis,
                    attach_profile=False,
                    conversations_dir=conversations_dir,
                    brain_dir=base_brain,
                    sync_children=False,
                    is_child_sync=True,
                )
                synced += 1
            except Exception:
                try:
                    conn.rollback()
                except Exception:
                    pass
                continue

    return synced


def _sync_to_sqlite_body(
    conn: sqlite3.Connection,
    cid: str,
    model_name: str,
    analysis: dict,
    *,
    attach_profile: bool = True,
    conversations_dir: Path | None = None,
    brain_dir: Path | None = None,
    sync_children: bool = True,
    is_child_sync: bool = False,
):
    """Execute the transactional SQLite sync and post-commit quota/fleet enrichment."""
    diff_res = None
    with conn:
        cur = conn.cursor()

        # Check existing state in steps and transcript_blocks
        row_steps = cur.execute(
            "SELECT COALESCE(MAX(step_index), 0), COUNT(*) FROM steps WHERE conversation_id = ?",
            (cid,),
        ).fetchone()
        prev_max_step = row_steps[0] if row_steps else 0
        prev_step_count = row_steps[1] if row_steps else 0

        row_blocks = cur.execute(
            "SELECT COUNT(*) FROM transcript_blocks WHERE conversation_id = ?",
            (cid,),
        ).fetchone()
        prev_block_count = row_blocks[0] if row_blocks else 0

        curr_blocks = analysis.get("parsed_blocks", [])
        curr_steps = analysis.get("steps", [])

        # Check if append-only candidate
        curr_steps_le = [
            s for s in curr_steps if s["step_index"] <= prev_max_step
        ]
        curr_blocks_le = [
            b for b in curr_blocks if b.step_index <= prev_max_step
        ]

        is_append_only = False
        if prev_step_count > 0 and prev_max_step > 0:
            if (
                len(curr_steps_le) == prev_step_count
                and len(curr_blocks_le) == prev_block_count
            ):
                last_block_row = cur.execute(
                    "SELECT block_hash FROM transcript_blocks WHERE conversation_id = ? ORDER BY step_index DESC, id DESC LIMIT 1",
                    (cid,),
                ).fetchone()
                first_block_row = cur.execute(
                    "SELECT block_hash FROM transcript_blocks WHERE conversation_id = ? ORDER BY step_index ASC, id ASC LIMIT 1",
                    (cid,),
                ).fetchone()

                last_step_row = cur.execute(
                    "SELECT step_index, est_tokens, model_name, COALESCE(cache_read_tokens, 0), COALESCE(billed_cost, 0.0), COALESCE(cache_savings_cost, 0.0), COALESCE(is_inherited, 0) FROM steps WHERE conversation_id = ? AND step_index = ?",
                    (cid, prev_max_step),
                ).fetchone()
                first_step_row = cur.execute(
                    "SELECT step_index, est_tokens, model_name, COALESCE(cache_read_tokens, 0), COALESCE(billed_cost, 0.0), COALESCE(cache_savings_cost, 0.0), COALESCE(is_inherited, 0) FROM steps WHERE conversation_id = ? ORDER BY step_index ASC LIMIT 1",
                    (cid,),
                ).fetchone()

                blocks_match = True
                if prev_block_count > 0:
                    if (
                        not last_block_row
                        or not curr_blocks_le
                        or curr_blocks_le[-1].hash != last_block_row[0]
                        or not first_block_row
                        or curr_blocks_le[0].hash != first_block_row[0]
                    ):
                        blocks_match = False
                else:
                    if curr_blocks_le:
                        blocks_match = False

                fallback_step_model = (
                    analysis.get("latest_model", model_name) or ""
                )

                def _step_row_matches(
                    step_dict: dict, row: tuple | sqlite3.Row | None
                ) -> bool:
                    if not row:
                        return False
                    return (
                        step_dict["step_index"] == row[0]
                        and int(step_dict.get("est_tokens") or 0)
                        == int(row[1] or 0)
                        and (
                            step_dict.get("model_name", fallback_step_model)
                            or ""
                        )
                        == (row[2] or "")
                        and int(step_dict.get("cache_read_tokens") or 0)
                        == int(row[3] or 0)
                        and abs(
                            float(step_dict.get("billed_cost") or 0.0)
                            - float(row[4] or 0.0)
                        )
                        <= 1e-9
                        and abs(
                            float(step_dict.get("cache_savings_cost") or 0.0)
                            - float(row[5] or 0.0)
                        )
                        <= 1e-9
                        and int(step_dict.get("is_inherited") or 0)
                        == int(row[6] or 0)
                    )

                steps_match = _step_row_matches(
                    curr_steps_le[-1], last_step_row
                ) and _step_row_matches(curr_steps_le[0], first_step_row)
                if steps_match and len(curr_steps_le) > 2:
                    existing_step_models = cur.execute(
                        "SELECT step_index, est_tokens, model_name, COALESCE(cache_read_tokens, 0), COALESCE(billed_cost, 0.0), COALESCE(cache_savings_cost, 0.0), COALESCE(is_inherited, 0) FROM steps WHERE conversation_id = ? ORDER BY step_index ASC",
                        (cid,),
                    ).fetchall()
                    if len(existing_step_models) != len(
                        curr_steps_le
                    ) or not all(
                        _step_row_matches(s, r)
                        for s, r in zip(curr_steps_le, existing_step_models)
                    ):
                        steps_match = False

                if blocks_match and steps_match:
                    is_append_only = True

        if is_append_only:
            new_blocks = [
                b for b in curr_blocks if b.step_index > prev_max_step
            ]
            if new_blocks:
                diff_res = diff_block_lists([], new_blocks)
            else:
                diff_res = DiffResult()
        else:
            prev_blocks = cur.execute(
                """
                SELECT step_index, block_type, content, block_hash, call_id
                FROM transcript_blocks
                WHERE conversation_id = ?
                ORDER BY step_index ASC, id ASC
                """,
                (cid,),
            ).fetchall()
            if curr_blocks and prev_blocks:
                diff_res = diff_block_lists(prev_blocks, curr_blocks)
            elif curr_blocks:
                fork_step_idx = analysis.get("fork_step_index")
                if fork_step_idx is not None:
                    post_fork_blocks = [
                        b for b in curr_blocks if b.step_index > fork_step_idx
                    ]
                    diff_res = (
                        diff_block_lists([], post_fork_blocks)
                        if post_fork_blocks
                        else DiffResult()
                    )
                else:
                    diff_res = diff_block_lists([], curr_blocks)
            else:
                diff_res = DiffResult()

        registry = load_project_registry()
        if analysis.get("project"):
            analysis["project"] = resolve_project_name(
                analysis["project"], registry=registry
            )

        active_model = analysis.get("latest_model", model_name)
        parent_id = analysis.get("parent_id")
        subagent_role = analysis.get("subagent_role")
        subagent_type = analysis.get("subagent_type")
        invoking_step = analysis.get("invoking_step_index")
        root_id = cid
        depth = 0

        # Check if an existing row already has lineage from a parent's dispatch
        existing = cur.execute(
            "SELECT parent_id, root_id, depth, subagent_role, subagent_type, invoking_step_index, project, title, compaction_count, pruned_tokens, model_name, models_used, total_steps FROM conversations WHERE id = ?",
            (cid,),
        ).fetchone()

        comp_count = 0
        pruned_toks = 0
        if existing:
            try:
                comp_count = existing["compaction_count"] or 0
            except (IndexError, KeyError):
                comp_count = 0
            try:
                pruned_toks = existing["pruned_tokens"] or 0
            except (IndexError, KeyError):
                pruned_toks = 0
            if not parent_id and existing["parent_id"]:
                parent_id = existing["parent_id"]
            if not subagent_role and existing["subagent_role"]:
                subagent_role = existing["subagent_role"]
            if not subagent_type and existing["subagent_type"]:
                subagent_type = existing["subagent_type"]
            if (
                invoking_step is None
                and existing["invoking_step_index"] is not None
            ):
                invoking_step = existing["invoking_step_index"]

        if diff_res and diff_res.compaction_detected:
            comp_count += 1
            pruned_toks += diff_res.pruned_tokens

        if parent_id and not is_valid_subagent_id(parent_id):
            parent_id = None
            root_id = cid
            depth = 0
            if not is_valid_subagent_id(str(analysis.get("parent_id") or "")):
                analysis["parent_id"] = None

        if parent_id and not analysis.get("parent_id"):
            analysis["parent_id"] = parent_id
        if subagent_role and not analysis.get("subagent_role"):
            analysis["subagent_role"] = subagent_role

        p_row = None
        if parent_id:
            if parent_id == cid:
                parent_id = None
                root_id = cid
                depth = 0
            else:
                p_row = cur.execute(
                    "SELECT id, root_id, parent_id, project, depth, title, model_name FROM conversations WHERE id = ?",
                    (parent_id,),
                ).fetchone()
                if p_row and (
                    p_row["root_id"] == cid
                    or p_row["id"] == cid
                    or p_row["parent_id"] == cid
                ):
                    parent_id = None
                    root_id = cid
                    depth = 0
                elif p_row:
                    root_id = p_row["root_id"] or p_row["id"]
                    depth = (p_row["depth"] or 0) + 1
                    if not analysis.get("project") and p_row["project"]:
                        analysis["project"] = resolve_project_name(
                            p_row["project"], registry=registry
                        )
                    if (
                        not analysis.get("title")
                        or analysis["title"] in ("Active Session", "")
                        or (
                            analysis["title"].startswith("[Autonomous Worker]")
                            and subagent_role
                            and subagent_role != "Autonomous Worker"
                        )
                    ) and p_row["title"]:
                        role_label = subagent_role or "Worker"
                        clean_p_title = p_row["title"]
                        m_sub = re.match(r"^\[.+?\]\s*(.+)", clean_p_title)
                        if m_sub:
                            clean_p_title = m_sub.group(1)
                        analysis["title"] = (
                            f"[{role_label}] {clean_p_title[:90]}"
                        )
                else:
                    root_id = parent_id
                    depth = 1
                    cur.execute(
                        """
                        INSERT OR IGNORE INTO conversations (
                            id, title, model_name, models_used, depth, total_steps, active_pairing_seconds
                        )
                        VALUES (?, ?, ?, ?, 0, 0, 0.0)
                        """,
                        (
                            parent_id,
                            f"Conversation {parent_id[:8]}",
                            model_name,
                            model_name,
                        ),
                    )

        preserved_conv_model_name = None
        if not analysis.get("has_explicit_model"):
            native_step_models = extract_native_step_models(
                cid, conversations_dir=conversations_dir
            )
            if native_step_models:
                fork_step_index = analysis.get("fork_step_index")
                first_native, active_model, models_used_list, model_transitions = (
                    apply_native_step_models_fallback(
                        native_step_models,
                        analysis.get("steps", []),
                        fork_step_index=fork_step_index,
                    )
                )
                if fork_step_index is not None:
                    own_steps = [
                        s
                        for s in analysis.get("steps", [])
                        if s.get("step_index", 0) > fork_step_index
                    ]
                    own_models_used = list(
                        dict.fromkeys(
                            s["model_name"] for s in own_steps if s.get("model_name")
                        )
                    )
                    own_model_transitions: list[str] = []
                    for s in own_steps:
                        m = s.get("model_name")
                        if m and (
                            not own_model_transitions or own_model_transitions[-1] != m
                        ):
                            own_model_transitions.append(m)
                    if own_models_used:
                        models_used_list = own_models_used
                        model_transitions = own_model_transitions
                analysis["latest_model"] = active_model
                analysis["models_used"] = models_used_list
                analysis["model_transitions"] = model_transitions
                analysis["latest_max_tokens"] = get_model_context_limit(active_model)

                recomputed = recompute_step_costs(
                    analysis.get("steps", []),
                    active_model,
                    fork_step_index=analysis.get("fork_step_index"),
                )
                _apply_recomputed_costs(analysis, recomputed)
                is_append_only = False
            else:
                existing_model = None
                existing_models_used = None
                if existing:
                    try:
                        existing_model = existing["model_name"]
                        existing_models_used = existing["models_used"]
                    except (IndexError, KeyError):
                        pass

                p_model = None
                if p_row:
                    try:
                        p_model = p_row["model_name"]
                    except (IndexError, KeyError):
                        pass

                has_existing_chain = bool(
                    existing_model
                    and ("→" in existing_model or "->" in existing_model)
                )
                inherited_m = None
                if existing_model:
                    inherited_m = resolve_subagent_model(
                        "inherit", existing_model
                    )
                elif p_model:
                    inherited_m = resolve_subagent_model("inherit", p_model)

                if has_existing_chain:
                    preserved_conv_model_name = existing_model
                    chain_parts = [
                        p.strip()
                        for p in existing_model.replace("->", "→").split("→")
                        if p.strip()
                    ]
                    if existing_models_used:
                        used_parts = [
                            m.strip()
                            for m in existing_models_used.split(",")
                            if m.strip()
                        ]
                    else:
                        used_parts = list(
                            dict.fromkeys(
                                p for p in chain_parts if p != "..."
                            )
                        )
                    if used_parts:
                        analysis["models_used"] = used_parts
                    if chain_parts:
                        analysis["model_transitions"] = chain_parts

                if inherited_m and inherited_m != active_model:
                    active_model = inherited_m
                    analysis["latest_model"] = active_model
                    if not has_existing_chain:
                        analysis["models_used"] = [active_model]
                        analysis["model_transitions"] = [active_model]
                    analysis["latest_max_tokens"] = get_model_context_limit(active_model)

                    for s in analysis.get("steps", []):
                        s["model_name"] = active_model

                    recomputed = recompute_step_costs(
                        analysis.get("steps", []),
                        active_model,
                        fork_step_index=analysis.get("fork_step_index"),
                    )
                    _apply_recomputed_costs(analysis, recomputed)
                    is_append_only = False

        if parent_id is not None or subagent_role is not None or depth > 0:
            analysis["active_pairing_seconds"] = 0.0
            wm_zero = analysis.get("workflow_metrics")
            if isinstance(wm_zero, dict):
                wm_zero["pre_edit_pairing_seconds"] = 0.0
                wm_zero["post_edit_pairing_seconds"] = 0.0
            vel_est_tokens = (
                analysis.get("total_tokens", 0)
                if analysis.get("fork_step_index") is not None
                else analysis.get(
                    "active_context_tokens", analysis.get("total_tokens", 0)
                )
            )
            analysis["velocity"] = compute_active_velocity(
                est_tokens=vel_est_tokens,
                billed_tokens=(
                    analysis.get("billed_input_tokens", 0)
                    + analysis.get("billed_output_tokens", 0)
                ),
                active_agent_seconds=analysis.get("active_agent_seconds", 0.0),
                active_pairing_seconds=0.0,
            )

        wm_final = analysis.get("workflow_metrics")
        if (
            isinstance(wm_final, dict)
            and subagent_type
            and "goldfish" in subagent_type.lower()
        ):
            gv = parse_goldfish_verdict(
                "\n\n".join(analysis.get("send_message_texts") or []),
                subagent_type,
            )
            wm_final["goldfish_verdict"] = gv.verdict
            wm_final["goldfish_blockers"] = gv.blockers
            wm_final["goldfish_majors"] = gv.majors
            wm_final["goldfish_minors"] = gv.minors
        elif "velocity" not in analysis or not analysis["velocity"]:
            vel_est_tokens = (
                analysis.get("total_tokens", 0)
                if analysis.get("fork_step_index") is not None
                else analysis.get(
                    "active_context_tokens", analysis.get("total_tokens", 0)
                )
            )
            analysis["velocity"] = compute_active_velocity(
                est_tokens=vel_est_tokens,
                billed_tokens=(
                    analysis.get("billed_input_tokens", 0)
                    + analysis.get("billed_output_tokens", 0)
                ),
                active_agent_seconds=analysis.get("active_agent_seconds", 0.0),
                active_pairing_seconds=analysis.get(
                    "active_pairing_seconds", 0.0
                ),
            )

        existing_valid_project = None
        if existing:
            try:
                if existing["project"]:
                    existing_valid_project = resolve_project_name(
                        existing["project"], registry=registry
                    )
            except (IndexError, KeyError):
                pass

        if not analysis.get("project") and existing_valid_project:
            analysis["project"] = existing_valid_project

        if not analysis.get("project") and root_id:
            swarm_rows = cur.execute(
                """
                SELECT project FROM conversations
                WHERE (id = ? OR root_id = ?)
                  AND project IS NOT NULL
                  AND project != ''
                  AND lower(project) NOT IN ('(unassigned)', 'unassigned')
                ORDER BY CASE WHEN id = ? THEN 0 ELSE 1 END, depth ASC
                """,
                (root_id, root_id, root_id),
            ).fetchall()
            for swarm_row in swarm_rows:
                try:
                    raw_swarm_proj = swarm_row["project"]
                except (IndexError, KeyError):
                    raw_swarm_proj = swarm_row[0]
                resolved_swarm_proj = resolve_project_name(
                    raw_swarm_proj, registry=registry
                )
                if resolved_swarm_proj:
                    analysis["project"] = resolved_swarm_proj
                    break

        if analysis.get("project"):
            analysis["project"] = resolve_project_name(
                analysis["project"], registry=registry
            )

        clear_stale_project = 1 if (existing is not None and existing_valid_project is None) else 0

        models_used_list = analysis.get("models_used", [])
        model_transitions = analysis.get("model_transitions", [])
        if not models_used_list and active_model:
            models_used_list = [active_model]
        if not model_transitions:
            model_transitions = models_used_list

        if preserved_conv_model_name:
            conv_model_name = preserved_conv_model_name
            models_used_str = (
                ", ".join(models_used_list)
                if models_used_list
                else active_model
            )
        elif len(model_transitions) > 1:
            if len(model_transitions) <= 3:
                conv_model_name = " → ".join(model_transitions)
            else:
                conv_model_name = (
                    f"{model_transitions[0]} → ... → {model_transitions[-1]}"
                )
            models_used_str = ", ".join(models_used_list)
        elif models_used_list:
            conv_model_name = models_used_list[0]
            models_used_str = models_used_list[0]
        else:
            conv_model_name = active_model
            models_used_str = active_model

        # Upsert conversation record with hierarchy and compaction columns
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
                project = CASE
                    WHEN ? THEN excluded.project
                    ELSE COALESCE(excluded.project, conversations.project)
                END,
                model_name = excluded.model_name,
                models_used = excluded.models_used,
                created_at = CASE
                    WHEN excluded.fork_step_index IS NOT NULL THEN excluded.created_at
                    ELSE conversations.created_at
                END,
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
                subagent_role = COALESCE(excluded.subagent_role, conversations.subagent_role),
                subagent_type = COALESCE(excluded.subagent_type, conversations.subagent_type),
                invoking_step_index = COALESCE(excluded.invoking_step_index, conversations.invoking_step_index),
                compaction_count = excluded.compaction_count,
                pruned_tokens = excluded.pruned_tokens,
                forked_from_id = COALESCE(excluded.forked_from_id, conversations.forked_from_id),
                fork_step_index = COALESCE(excluded.fork_step_index, conversations.fork_step_index)
        """,
            (
                cid,
                analysis["title"],
                analysis.get("project"),
                conv_model_name,
                models_used_str,
                analysis["start_time"] or datetime.now().isoformat(),
                analysis["end_time"] or datetime.now().isoformat(),
                analysis.get("total_steps", len(analysis["steps"])),
                analysis["total_chars"],
                analysis["total_tokens"],
                analysis["duration_seconds"],
                analysis.get("active_agent_seconds", 0.0),
                analysis.get("active_pairing_seconds", 0.0),
                analysis.get("thinking_tokens", 0),
                analysis.get("user_prompts", 0),
                analysis.get("tool_calls_count", 0),
                analysis.get("redundant_file_reads", 0),
                analysis.get("lines_written", 0),
                analysis.get("lines_edited", 0),
                analysis.get("failed_tool_calls", 0),
                analysis.get("billed_cost", 0.0),
                analysis.get("billed_input_tokens", 0),
                analysis.get("billed_output_tokens", 0),
                int(analysis.get("cache_read_tokens", 0) or 0),
                float(analysis.get("cache_savings_cost", 0.0) or 0.0),
                parent_id,
                root_id,
                depth,
                subagent_role,
                subagent_type,
                invoking_step,
                comp_count,
                pruned_toks,
                analysis.get("forked_from_id"),
                analysis.get("fork_step_index"),
                clear_stale_project,
            ),
        )

        # Upsert dispatched subagents so child rows have lineage right away
        upsert_dispatched_subagent_stubs(
            conn,
            parent_id=cid,
            root_id=root_id,
            parent_depth=depth,
            parent_title=analysis["title"],
            parent_project=analysis.get("project"),
            parent_model=active_model,
            dispatched_subagents=analysis.get("dispatched_subagents", []),
            conversations_dir=conversations_dir,
        )

        # Propagate project to unassigned swarm members
        if analysis.get("project"):
            conn.execute(
                "UPDATE conversations SET project = ? WHERE (id = ? OR root_id = ?) AND (project IS NULL OR project = '' OR lower(project) IN ('(unassigned)', 'unassigned'))",
                (analysis["project"], root_id, root_id),
            )

        if is_append_only:
            steps_to_insert = [
                s for s in curr_steps if s["step_index"] > prev_max_step
            ]
            if steps_to_insert:
                step_params = [
                    _build_step_row_tuple(cid, s, active_model)
                    for s in steps_to_insert
                ]
                conn.executemany(
                    f"""
                    INSERT INTO steps ({_STEP_INSERT_COLS})
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                    step_params,
                )

            tools_to_insert = [
                te
                for te in analysis.get("tool_executions", [])
                if te["step_index"] > prev_max_step
            ]
            if tools_to_insert:
                tool_params = [
                    (
                        cid,
                        te["step_index"],
                        te["tool_name"],
                        te.get("mcp_server"),
                        te.get("mcp_tool"),
                        te.get("target_path"),
                        te.get("command_line"),
                        te.get("exit_code"),
                        te.get("is_error", 0),
                        int(te.get("is_inherited", 0) or 0),
                        te.get("call_id"),
                        int(te.get("is_verify_cmd", 0) or 0),
                    )
                    for te in tools_to_insert
                ]
                conn.executemany(
                    """
                    INSERT INTO tool_executions (
                        conversation_id, step_index, tool_name, mcp_server, mcp_tool,
                        target_path, command_line, exit_code, is_error, is_inherited,
                        call_id, is_verify_cmd
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                    tool_params,
                )

            retro_updates = [
                (
                    te.get("exit_code"),
                    int(te.get("is_error", 0) or 0),
                    cid,
                    te["call_id"],
                )
                for te in analysis.get("tool_executions", [])
                if te["step_index"] <= prev_max_step
                and te.get("call_id")
                and (te.get("exit_code") is not None or te.get("is_error"))
            ]
            if retro_updates:
                conn.executemany(
                    """
                    UPDATE tool_executions
                    SET exit_code = ?, is_error = ?
                    WHERE conversation_id = ? AND call_id = ?
                """,
                    retro_updates,
                )

            blocks_to_insert = [
                b for b in curr_blocks if b.step_index > prev_max_step
            ]
            if blocks_to_insert:
                block_params = []
                for b in blocks_to_insert:
                    content_str = format_block_storage_content(b)

                    block_params.append(
                        (
                            cid,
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
        else:
            conn.execute(
                "DELETE FROM steps WHERE conversation_id = ?",
                (cid,),
            )
            step_params = [
                _build_step_row_tuple(cid, s, active_model)
                for s in curr_steps
            ]
            conn.executemany(
                f"""
                INSERT INTO steps ({_STEP_INSERT_COLS})
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(conversation_id, step_index) DO UPDATE SET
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
                step_params,
            )

            conn.execute(
                "DELETE FROM tool_executions WHERE conversation_id = ?", (cid,)
            )
            if analysis.get("tool_executions"):
                tool_params = [
                    (
                        cid,
                        te["step_index"],
                        te["tool_name"],
                        te.get("mcp_server"),
                        te.get("mcp_tool"),
                        te.get("target_path"),
                        te.get("command_line"),
                        te.get("exit_code"),
                        te.get("is_error", 0),
                        int(te.get("is_inherited", 0) or 0),
                        te.get("call_id"),
                        int(te.get("is_verify_cmd", 0) or 0),
                    )
                    for te in analysis["tool_executions"]
                ]
                conn.executemany(
                    """
                    INSERT INTO tool_executions (
                        conversation_id, step_index, tool_name, mcp_server, mcp_tool,
                        target_path, command_line, exit_code, is_error, is_inherited,
                        call_id, is_verify_cmd
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                    tool_params,
                )

            conn.execute(
                "DELETE FROM transcript_blocks WHERE conversation_id = ?",
                (cid,),
            )
            if curr_blocks:
                block_params = []
                for b in curr_blocks:
                    content_str = format_block_storage_content(b)

                    block_params.append(
                        (
                            cid,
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

        # Refresh rollups for this conversation
        refresh_conversation_rollups(conn, cid)
        wm_row = analysis.get("workflow_metrics")
        if isinstance(wm_row, dict):
            conn.execute(
                """
                INSERT OR REPLACE INTO workflow_metrics (
                    conversation_id, first_repo_edit_step,
                    pre_edit_pairing_seconds, post_edit_pairing_seconds,
                    pre_edit_agent_seconds, post_edit_agent_seconds,
                    has_plan_artifact, swarm_tool_calls,
                    post_edit_user_turns, post_edit_approvals,
                    post_edit_defects, post_edit_reworks, post_edit_gates,
                    goldfish_verdict, goldfish_blockers, goldfish_majors, goldfish_minors,
                    verify_cmds, verify_passes, verify_fails, first_verify_passed
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cid,
                    wm_row.get("first_repo_edit_step"),
                    float(wm_row.get("pre_edit_pairing_seconds", 0.0) or 0.0),
                    float(wm_row.get("post_edit_pairing_seconds", 0.0) or 0.0),
                    float(wm_row.get("pre_edit_agent_seconds", 0.0) or 0.0),
                    float(wm_row.get("post_edit_agent_seconds", 0.0) or 0.0),
                    int(wm_row.get("has_plan_artifact", 0) or 0),
                    int(wm_row.get("swarm_tool_calls", 0) or 0),
                    int(wm_row.get("post_edit_user_turns", 0) or 0),
                    int(wm_row.get("post_edit_approvals", 0) or 0),
                    int(wm_row.get("post_edit_defects", 0) or 0),
                    int(wm_row.get("post_edit_reworks", 0) or 0),
                    int(wm_row.get("post_edit_gates", 0) or 0),
                    wm_row.get("goldfish_verdict"),
                    int(wm_row.get("goldfish_blockers", 0) or 0),
                    int(wm_row.get("goldfish_majors", 0) or 0),
                    int(wm_row.get("goldfish_minors", 0) or 0),
                    int(wm_row.get("verify_cmds", 0) or 0),
                    int(wm_row.get("verify_passes", 0) or 0),
                    int(wm_row.get("verify_fails", 0) or 0),
                    wm_row.get("first_verify_passed"),
                ),
            )
        conn.commit()

    if sync_children and brain_dir is not None:
        try:
            _sync_stale_fleet_children(
                conn,
                root_id=root_id,
                current_cid=cid,
                brain_dir=brain_dir,
                conversations_dir=conversations_dir,
            )
        except Exception:
            pass

    if is_child_sync:
        return diff_res

    # Query fleet rollups across root + subagents
    try:
        fleet_row = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(billed_cost), 0.0) FROM conversations WHERE root_id = ? OR id = ? OR parent_id = ?",
            (root_id, root_id, root_id),
        ).fetchone()
        if fleet_row:
            analysis["fleet_agent_count"] = max(fleet_row[0] or 1, 1)
            analysis["fleet_cost"] = (
                float(fleet_row[1])
                if fleet_row[1] is not None
                else float(analysis.get("billed_cost", 0.0))
            )
    except Exception:
        pass

    # Refresh and cache quota state and activity profile
    try:
        analysis["quota_state"] = sync_and_get_quota_state(
            conn, ttl_seconds=300
        )
        if attach_profile:
            analysis["activity_profile"] = get_hourly_activity_profile(conn)
    except Exception:
        pass

    return diff_res


def sync_to_sqlite(
    cid: str,
    model_name: str,
    analysis: dict,
    *,
    attach_profile: bool = True,
    db_path: Path | None = None,
    conversations_dir: Path | None = None,
    brain_dir: Path | None = None,
    sync_children: bool = True,
):
    """Safely and incrementally syncs session data to SQLite in WAL mode and computes turn diff."""
    diff_res = None
    try:
        target_db = Path(db_path) if db_path else DEFAULT_DB_PATH
        if not target_db:
            return None
        effective_brain_dir = (
            brain_dir
            if brain_dir is not None
            else (DEFAULT_BRAIN_DIR if target_db == DEFAULT_DB_PATH else None)
        )
        effective_sync_children = bool(sync_children and effective_brain_dir is not None)
        db_existed = target_db.exists()
        conn = get_db_connection(target_db, timeout=5.0)
        try:
            if not db_existed:
                init_db(conn)
            try:
                diff_res = _sync_to_sqlite_body(
                    conn,
                    cid,
                    model_name,
                    analysis,
                    attach_profile=attach_profile,
                    conversations_dir=conversations_dir,
                    brain_dir=effective_brain_dir,
                    sync_children=effective_sync_children,
                )
            except sqlite3.OperationalError as exc:
                if not _is_schema_mismatch_error(exc):
                    raise
                conn.rollback()
                init_db(conn)
                diff_res = _sync_to_sqlite_body(
                    conn,
                    cid,
                    model_name,
                    analysis,
                    attach_profile=attach_profile,
                    conversations_dir=conversations_dir,
                    brain_dir=effective_brain_dir,
                    sync_children=effective_sync_children,
                )
        finally:
            conn.close()
        return diff_res
    except Exception:
        # Never break hook execution on db errors
        return diff_res


def _extract_bucket_view(
    buckets: dict[str, dict] | list[dict] | None,
    bucket_id: str,
    default_cap: float = 672.0,
) -> dict[str, Any]:
    b = {}
    if isinstance(buckets, dict):
        b = buckets.get(bucket_id) or {}
    elif isinstance(buckets, list):
        for item in buckets:
            if isinstance(item, dict) and (
                item.get("bucket_id") == bucket_id or item.get("bucketId") == bucket_id
            ):
                b = item
                break

    cap = float(
        b.get("calibrated_capacity")
        if b.get("calibrated_capacity") is not None
        else (b.get("calibratedCapacity") or default_cap)
    )
    rem_raw = (
        b.get("remaining_fraction")
        if b.get("remaining_fraction") is not None
        else b.get("remainingFraction", 1.0)
    )
    rem_pct = float(rem_raw if rem_raw is not None else 1.0) * 100.0
    r_time = str(b.get("reset_time") or b.get("resetTime") or "")
    cd = format_reset_countdown(r_time)
    is_expired = is_reset_expired(r_time)
    if is_expired:
        cd_str = "stale (expired)"
    elif cd:
        cd_str = f"`{cd}` to reset"
    else:
        cd_str = "no reset scheduled"
    return {
        "capacity": cap,
        "remaining_pct": rem_pct,
        "reset_time": r_time,
        "countdown": cd,
        "countdown_str": cd_str,
        "is_expired": is_expired,
    }


def _resolve_quota_and_activity(
    analysis: dict[str, Any],
    db_path: Path | None = None,
    *,
    force_profile: bool = False,
) -> tuple[Any, Any]:
    """Resolve quota state and activity profile from analysis or database fallback."""
    quota_state = analysis.get("quota_state")
    activity_profile = analysis.get("activity_profile")
    target_db = db_path if db_path is not None else DEFAULT_DB_PATH
    need_profile = force_profile or should_generate_artifacts()
    if (
        (quota_state is None or (activity_profile is None and need_profile))
        and target_db
        and target_db.exists()
    ):
        try:
            conn = get_db_connection(target_db, timeout=2.0)
            try:
                if quota_state is None:
                    quota_state = sync_and_get_quota_state(conn, ttl_seconds=300)
                    analysis["quota_state"] = quota_state
                if activity_profile is None and need_profile:
                    activity_profile = get_hourly_activity_profile(conn)
                    analysis["activity_profile"] = activity_profile
            finally:
                conn.close()
        except Exception:
            pass
    return quota_state, activity_profile


def generate_context_usage_report(
    cid: str,
    model_name: str,
    max_tokens: int,
    analysis: dict,
    artifact_dir: Path | None = None,
    diff_res: Any = None,
) -> str:
    try:
        active_model = analysis.get("latest_model", model_name)
        active_max = analysis.get("latest_max_tokens", max_tokens)
        active_tokens = analysis.get(
            "active_context_tokens", analysis.get("total_tokens", 0)
        )
        used_tokens = analysis.get("total_tokens", 0)
        active_pct = (active_tokens / active_max * 100) if active_max else 0.0
        cost = analysis.get("billed_cost", 0.0)
        in_toks = analysis.get("billed_input_tokens", 0)
        out_toks = analysis.get("billed_output_tokens", 0)

        top_steps = sorted(
            analysis.get("steps", []),
            key=lambda s: s.get("characters", 0),
            reverse=True,
        )[:10]

        # Check database for lineage and swarm fleet info
        parent_info = None
        fleet_children = []
        try:
            if DEFAULT_DB_PATH and DEFAULT_DB_PATH.exists():
                c_conn = get_db_connection(DEFAULT_DB_PATH, timeout=2.0)
                with c_conn:
                    cur_row = c_conn.execute(
                        "SELECT parent_id, root_id, depth, subagent_role FROM conversations WHERE id = ?",
                        (cid,),
                    ).fetchone()
                    if cur_row and cur_row["parent_id"]:
                        p_row = c_conn.execute(
                            "SELECT id, title, project FROM conversations WHERE id = ?",
                            (cur_row["parent_id"],),
                        ).fetchone()
                        if p_row:
                            parent_info = {
                                "id": p_row["id"],
                                "title": p_row["title"]
                                or f"Parent ({p_row['id'][:8]})",
                                "role": cur_row["subagent_role"] or "Worker",
                                "depth": cur_row["depth"] or 1,
                            }

                    # Fetch children / descendants
                    ch_rows = c_conn.execute(
                        """
                        SELECT id, title, subagent_role, depth, total_steps, total_tokens, billed_cost
                        FROM conversations
                        WHERE (parent_id = ? OR (root_id = ? AND id != ?))
                        ORDER BY depth ASC, created_at ASC
                    """,
                        (cid, cid, cid),
                    ).fetchall()
                    fleet_children = [dict(r) for r in ch_rows]
                c_conn.close()
        except Exception:
            pass

        # Quota metrics resolution
        quota_state, activity_profile = _resolve_quota_and_activity(
            analysis, force_profile=True
        )

        state_dict: dict[str, dict] = {}
        if quota_state:
            if isinstance(quota_state, dict):
                state_dict = quota_state
            elif isinstance(quota_state, list):
                for item in quota_state:
                    if isinstance(item, dict):
                        bid = item.get("bucket_id") or item.get("bucketId")
                        if bid:
                            state_dict[bid] = item

        session_cost = float(cost)
        latest_step_cost = 0.0
        for s in reversed(analysis.get("steps", [])):
            if s.get("billed_cost", 0.0) > 0:
                latest_step_cost = float(s["billed_cost"])
                break

        quota_metrics = None
        if state_dict:
            try:
                quota_metrics = calculate_quota_metrics(
                    turn_cost=latest_step_cost,
                    thread_cost=session_cost,
                    model_name=active_model,
                    quota_state=state_dict,
                    activity_profile=activity_profile,
                )
            except Exception:
                quota_metrics = None

        turn_pct = float(quota_metrics.get("turn_pct", 0.0)) if quota_metrics else 0.0
        sess_pct = (
            float(
                quota_metrics.get(
                    "session_weekly_pct",
                    quota_metrics.get("thread_weekly_pct", 0.0),
                )
            )
            if quota_metrics
            else 0.0
        )

        gw_view = _extract_bucket_view(state_dict, "gemini-weekly", 672.0)
        g5_view = _extract_bucket_view(state_dict, "gemini-5h", 236.7)
        pw_view = _extract_bucket_view(state_dict, "3p-weekly", 200.0)
        p5_view = _extract_bucket_view(state_dict, "3p-5h", 70.0)

        gw_cap = gw_view["capacity"]
        gw_rem = gw_view["remaining_pct"]
        gw_cd_str = gw_view["countdown_str"]

        g5_rem = g5_view["remaining_pct"]
        g5_cd_str = g5_view["countdown_str"]

        pw_rem = pw_view["remaining_pct"]
        pw_cd_str = pw_view["countdown_str"]

        p5_rem = p5_view["remaining_pct"]
        p5_cd_str = p5_view["countdown_str"]

        weekly_capacity = (
            float(quota_metrics.get("calibrated_weekly_capacity") or 0.0)
            if quota_metrics
            else 0.0
        )
        if weekly_capacity <= 0:
            weekly_capacity = (
                pw_view["capacity"]
                if is_3p_pricing_key(get_pricing_key(active_model))
                else gw_view["capacity"]
            )
        if weekly_capacity <= 0:
            weekly_capacity = 672.0

        lines = [
            "# Live Context Window Usage Report",
            f"\n> **Conversation**: `{cid}`  ",
            f"> **Model**: `{active_model}` ({format_tokens(active_max)} token window limit)  ",
        ]
        if parent_info:
            lines.append(
                f"> **Lineage**: Sub-Agent (Role: `{parent_info['role']}`, Tier: {parent_info['depth']}) spawned by [{parent_info['title']}](conversation://{parent_info['id']})  "
            )
        velocity = analysis.get("velocity")
        if not velocity:
            velocity = compute_active_velocity(
                est_tokens=active_tokens,
                billed_tokens=in_toks + out_toks,
                active_agent_seconds=analysis.get("active_agent_seconds", 0.0),
                active_pairing_seconds=analysis.get("active_pairing_seconds", 0.0),
            )

        vel_dict = velocity or {}
        ctx_tpm = safe_float_metric(vel_dict.get("active_context_tpm"))
        bld_tpm = safe_float_metric(vel_dict.get("active_billed_tpm"))
        bld_tph = safe_float_metric(vel_dict.get("active_billed_tph"))

        lines.extend(
            [
                f"> **Active Context Window**: **{active_pct:.1f}%** ({format_tokens(active_tokens)} / {format_tokens(active_max)} estimated tokens)  ",
                f"> **Active Context Fill Rate**: **{ctx_tpm:,.1f} tok/min**  ",
                f"> **Active Billed Throughput**: **{bld_tpm:,.1f} tok/min** / **{bld_tph:,.1f} tok/hr**  ",
                f"> **Cumulative Disk Footprint**: **{format_tokens(used_tokens)} tokens** across {analysis.get('total_steps', len(analysis.get('steps', [])))} logged steps  ",
                f"> **Session API Value**: **${cost:,.4f}** (~{format_tokens(in_toks)} in / {format_tokens(out_toks)} out)\n",
                "## Subscription & Quota Impact\n",
                f"- Turn Cost: `${latest_step_cost:,.2f}` (`{turn_pct:.2f}%` of weekly quota)",
                f"- Session Cost: `${session_cost:,.2f}` (`{sess_pct:.2f}%` of weekly quota)",
                "- Subscription Quota Status:",
                f"  - Gemini Weekly: `{gw_rem:.1f}%` remaining ({gw_cd_str}, calibrated capacity `${gw_cap:,.2f}`)",
                f"  - Gemini 5-Hour: `{g5_rem:.1f}%` remaining ({g5_cd_str})",
                f"  - Claude & GPT Weekly: `{pw_rem:.1f}%` remaining ({pw_cd_str})",
                f"  - Claude & GPT 5-Hour: `{p5_rem:.1f}%` remaining ({p5_cd_str})\n",
                "## 1. Granular Context Breakdown by Category\n",
                "| Category | Characters | Est. Tokens | Share |",
                "| :--- | :--- | :--- | :--- |",
            ]
        )

        cat_total_chars = sum(analysis.get("category_stats", {}).values())
        for cat, chars in sorted(
            analysis.get("category_stats", {}).items(), key=lambda x: x[1], reverse=True
        ):
            toks = int(chars / CHARS_PER_TOKEN)
            cat_pct = (chars / cat_total_chars * 100) if cat_total_chars else 0.0
            lines.append(
                f"| {cat} | {chars:,} | ~{format_tokens(toks)} | {cat_pct:.1f}% |"
            )

        lines.extend(
            [
                "\n## 2. Top Context-Consuming Steps\n",
                "| Step # | Activity | Source / Tool | Est. Tokens | % Wk Quota | Detail |",
                "| :--- | :--- | :--- | :--- | :--- | :--- |",
            ]
        )

        for s in top_steps:
            step_cost = float(s.get("billed_cost") or s.get("cost") or 0.0)
            step_wk_quota = (
                (step_cost / weekly_capacity * 100.0) if weekly_capacity > 0 else 0.0
            )
            step_index = s.get("step_index", 1)
            activity = s.get("activity", "Turn")
            source = s.get("tool_or_source", "Model")
            est_tokens = s.get("est_tokens", 0)
            detail = s.get("detail", "")
            lines.append(
                f"| #{step_index} | {activity} | {source} | ~{format_tokens(est_tokens)} | {step_wk_quota:.2f}% | {detail} |"
            )

        sec_num = 3
        if diff_res and getattr(diff_res, "compaction_detected", False):
            pruned_indices = getattr(diff_res, "pruned_step_indices", [])
            p_min = min(pruned_indices) if pruned_indices else 0
            p_max = max(pruned_indices) if pruned_indices else 0
            removed_toks = getattr(diff_res, "removed_tokens", 0)
            steps_list = analysis.get("steps", [])
            act_min = steps_list[0]["step_index"] if steps_list else 0
            act_max = steps_list[-1]["step_index"] if steps_list else 0

            lines.extend(
                [
                    f"\n## {sec_num}. Active Context Memory Boundary\n",
                    f"> **Active Memory Window**: Steps #{act_min} to #{act_max} (currently visible to model)  ",
                    f"> **Context Compaction**: {len(pruned_indices)} historical steps pruned (~{format_tokens(removed_toks)} freed across {len(diff_res.removed)} blocks)  ",
                    f"> **Pruned Step Range**: Steps #{p_min} to #{p_max} (older history trimmed to respect context limits)\n",
                ]
            )
            sec_num += 1

        if fleet_children:
            total_fleet_toks = sum(c["total_tokens"] or 0 for c in fleet_children)
            total_fleet_cost = sum(c["billed_cost"] or 0.0 for c in fleet_children)
            total_fleet_steps = sum(c["total_steps"] or 0 for c in fleet_children)

            lines.extend(
                [
                    f"\n## {sec_num}. Delegated Swarm Fleet (Context Shielding)\n",
                    f"> **Dispatched Workers**: {len(fleet_children)} sub-agents  ",
                    f"> **Delegated Fleet Work**: ~{format_tokens(total_fleet_toks)} tokens (${total_fleet_cost:,.4f}) across {total_fleet_steps} steps  ",
                    f"> **Context Shielding Benefit**: Delegating tasks avoided injecting ~{format_tokens(total_fleet_toks)} tokens of verbose sub-task output into this active context window.\n",
                    "| Sub-Agent | Role | Tier | Steps | Tokens | Cost | % Wk Quota |",
                    "| :--- | :--- | :--- | :--- | :--- | :--- | :--- |",
                ]
            )
            for ch in fleet_children:
                ch_title = ch.get("title") or f"Sub-Agent {ch['id'][:8]}"
                ch_role = ch.get("subagent_role") or "Worker"
                ch_depth = ch.get("depth") or 1
                ch_steps = ch.get("total_steps") or 0
                ch_toks = ch.get("total_tokens") or 0
                ch_c = ch.get("billed_cost") or 0.0
                subagent_wk_quota = (
                    (ch_c / weekly_capacity * 100.0) if weekly_capacity > 0 else 0.0
                )
                lines.append(
                    f"| [{ch_title}](conversation://{ch['id']}) | {ch_role} | Tier {ch_depth} | {ch_steps} | ~{format_tokens(ch_toks)} | ${ch_c:,.2f} | {subagent_wk_quota:.2f}% |"
                )

        lines.extend(
            [
                "\n---\n*Report generated automatically by the `context-monitor` plugin.* · [Context Monitor](sidecar://context-monitor/panel/)"
            ]
        )

        report_text = "\n".join(lines) + "\n"
        if artifact_dir is not None:
            artifact_dir = Path(artifact_dir)
            report_file = artifact_dir / "context_usage.md"
            html_file = artifact_dir / "context_usage.html"
            report_file.parent.mkdir(parents=True, exist_ok=True)
            with open(report_file, "w", encoding="utf-8") as f:
                f.write(report_text)

            # Generate companion HTML report (Generative UI card)
            try:
                html_content = generate_html_report(
                    cid, active_model, active_max, analysis, diff_res=diff_res
                )
                with open(html_file, "w", encoding="utf-8") as f:
                    f.write(html_content)
            except Exception:
                pass

        return report_text
    except Exception:
        return ""


generate_artifact_report = generate_context_usage_report


def main():
    try:
        input_data = json.load(sys.stdin)
    except Exception:
        input_data = {}

    transcript_path_str = input_data.get("transcriptPath")
    conversation_id = input_data.get("conversationId", "unknown")

    if not transcript_path_str or not os.path.exists(transcript_path_str):
        print(json.dumps({}))
        return

    # Defensive fallback: resolve conversation_id from brain path if missing or generic
    if (not conversation_id or conversation_id == "unknown") and transcript_path_str:
        p = Path(transcript_path_str)
        parts = p.parts
        if "brain" in parts:
            idx = parts.index("brain")
            if idx + 1 < len(parts):
                conversation_id = parts[idx + 1]

    transcript_path = resolve_preferred_transcript_path(transcript_path_str)
    analysis = analyze_transcript(
        transcript_path,
        cid=conversation_id
        if conversation_id and conversation_id != "unknown"
        else None,
    )
    latest_model = analysis.get("latest_model", DEFAULT_MODEL)
    max_tokens = analysis.get(
        "latest_max_tokens", get_model_context_limit(latest_model)
    )

    diff_res = sync_to_sqlite(
        conversation_id,
        latest_model,
        analysis,
        attach_profile=should_generate_artifacts(),
        brain_dir=_resolve_brain_dir_from_transcript(transcript_path),
    )

    # Refresh latest_model and max_tokens in case sync_to_sqlite resolved an inherited or native model
    latest_model = analysis.get("latest_model", latest_model)
    max_tokens = analysis.get(
        "latest_max_tokens", get_model_context_limit(latest_model)
    )

    # Artifact reports (context_usage.md / .html) are deprecated in favor of the native
    # Antigravity side panel extension. They are disabled by default and only generated
    # if explicitly enabled in ~/.gemini/antigravity/context_monitor_settings.json
    artifact_dir = Path(
        os.path.expanduser(f"~/.gemini/antigravity/brain/{conversation_id}")
    )
    if artifact_dir.exists() and should_generate_artifacts():
        generate_artifact_report(
            conversation_id,
            latest_model,
            max_tokens,
            analysis,
            artifact_dir,
            diff_res=diff_res,
        )

    quota_state, activity_profile = _resolve_quota_and_activity(analysis)

    quota_metrics = None
    turn_wk_pct = None
    if quota_state:
        try:
            session_cost = analysis.get("billed_cost", 0.0)
            latest_step_cost = 0.0
            for s in reversed(analysis.get("steps", [])):
                if s.get("billed_cost", 0.0) > 0:
                    latest_step_cost = float(s["billed_cost"])
                    break

            quota_metrics = calculate_quota_metrics(
                turn_cost=latest_step_cost,
                thread_cost=session_cost,
                model_name=latest_model,
                quota_state=quota_state,
                activity_profile=activity_profile,
            )
            if (
                analysis.get("parent_id") or analysis.get("subagent_role")
            ) and quota_metrics.get("turn_pct", 0) > 0:
                turn_wk_pct = quota_metrics.get("turn_pct")
        except Exception:
            quota_metrics = None

    # Return transient ephemeral message for Antigravity 2.0 UI
    # Invariant: Zero context pollution - ephemeralMessage is never written to transcript.jsonl
    active_tokens = analysis.get(
        "active_context_tokens", analysis.get("total_tokens", 0)
    )
    active_max = analysis.get("latest_max_tokens", max_tokens)
    active_pct = (active_tokens / active_max * 100) if active_max else 0.0
    session_cost_val = analysis.get("billed_cost", 0.0)
    added_tok = getattr(diff_res, "added_tokens", 0) if diff_res else 0

    fleet_agent_count = analysis.get("fleet_agent_count", 1)
    fleet_cost = analysis.get("fleet_cost")
    fleet_wk_pct = None
    if quota_metrics and fleet_cost is not None:
        cal_cap = quota_metrics.get("calibrated_weekly_capacity")
        if cal_cap and cal_cap > 0:
            fleet_wk_pct = (fleet_cost / cal_cap) * 100.0
        elif (
            session_cost_val
            and session_cost_val > 0
            and quota_metrics.get("session_weekly_pct") is not None
        ):
            fleet_wk_pct = (fleet_cost / session_cost_val) * float(
                quota_metrics["session_weekly_pct"]
            )

    ephemeral_msg = format_ephemeral_status(
        active_pct=active_pct,
        active_tokens=active_tokens,
        active_max=active_max,
        added_tok=added_tok,
        turn_cost=session_cost_val,
        session_cost=session_cost_val,
        quota_metrics=quota_metrics,
        turn_wk_pct=turn_wk_pct,
        diff_res=diff_res,
        fleet_cost=fleet_cost,
        fleet_wk_pct=fleet_wk_pct,
        fleet_agent_count=fleet_agent_count,
    )

    output_payload = {"injectSteps": [{"ephemeralMessage": ephemeral_msg}]}
    print(json.dumps(output_payload))


if __name__ == "__main__":
    main()
