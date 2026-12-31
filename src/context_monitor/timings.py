"""
Session Timing & Force Multiplier Calculations
----------------------------------------------
Computes pure human inter-turn pairing time, step-level agent execution time
(excluding long async wait gaps), and developer Force Multiplier metrics.
"""

from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any

from context_monitor.tools import (
    COMMAND_ACTION_TOOLS,
    DIR_LIST_TOOLS,
    EDIT_ACTION_TOOLS,
    FILE_PATTERN_SEARCH_TOOLS,
    FILE_SEARCH_TOOLS,
    FILE_VIEW_TOOLS,
    READ_ACTION_TOOLS,
    SAVED_TIME_TOOLS,
)

AFK_THRESHOLD_SECONDS: float = 900.0
MAX_AGENT_STEP_DELTA_SECONDS: float = 1800.0
MAX_ASYNC_WAKEUP_DELTA_SECONDS: float = 60.0

IGNORED_STEP_TYPES = frozenset(
    {
        "EPHEMERAL_MESSAGE",
        "CHECKPOINT",
        "CONVERSATION_HISTORY",
    }
)

SAVED_SECONDS_PER_READ: int = 30
SAVED_SECONDS_PER_CMD: int = 45
SAVED_SECONDS_PER_EDIT: int = 120


def _safe_int(val: Any) -> int:
    """Safely convert any value to a non-negative int."""
    if val is None:
        return 0
    try:
        i = int(float(val))
        return max(0, i)
    except (ValueError, TypeError, OverflowError):
        return 0


def _safe_float(val: Any) -> float:
    """Safely convert any value to a non-negative finite float."""
    if val is None:
        return 0.0
    try:
        f = float(val)
        if math.isnan(f) or math.isinf(f):
            return 0.0
        return max(0.0, f)
    except (ValueError, TypeError, OverflowError):
        return 0.0


def estimate_prompt_pairing_seconds(char_count: Any) -> float:
    """Estimate human prompt reading/thinking/writing time from character count.

    Uses a 15-second base cognitive overhead plus 1 second per 5 characters
    (~60 WPM effective composition rate), clamped to [15s, 900s].
    """
    safe_chars = _safe_int(char_count)
    return min(AFK_THRESHOLD_SECONDS, max(15.0, 15.0 + (safe_chars / 5.0)))


def _estimate_planner_generation_seconds(step: dict[str, Any]) -> float:
    """Estimate minimal LLM execution time from output and thinking tokens.

    Returns 0.0 if out_tok <= 0, otherwise min(60.0, max(1.0, out_tok / 80.0)).
    """
    out_tok = _safe_int(step.get("est_tokens")) + _safe_int(step.get("thinking_tokens"))
    if out_tok > 0:
        return min(60.0, max(1.0, out_tok / 80.0))
    return 0.0


def _parse_iso_timestamp(ts: Any) -> datetime | None:
    """Parse an ISO 8601 string, Unix epoch number, or datetime into a UTC datetime."""
    if ts is None:
        return None
    if isinstance(ts, datetime):
        return ts if ts.tzinfo is not None else ts.replace(tzinfo=timezone.utc)

    # Check numeric epoch (int or float)
    if isinstance(ts, (int, float)):
        try:
            return datetime.fromtimestamp(float(ts), tz=timezone.utc)
        except (ValueError, OSError, OverflowError):
            return None

    str_ts = str(ts).strip()
    if not str_ts:
        return None

    # Try numeric string epoch (e.g. "1761000000" or "1761000000.5")
    try:
        epoch = float(str_ts)
        return datetime.fromtimestamp(epoch, tz=timezone.utc)
    except (ValueError, OSError, OverflowError):
        pass

    try:
        clean_ts = str_ts.replace("Z", "+00:00")
        dt = datetime.fromisoformat(clean_ts)
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def _compute_timings_breakdown(
    steps: list[dict[str, Any]],
    first_repo_edit_step: int | None = None,
    is_subagent: bool = False,
) -> tuple[float, float, float, float, float]:
    """Return (duration_seconds, pre_agent, post_agent, pre_pairing, post_pairing)."""
    if not steps:
        return (0.0, 0.0, 0.0, 0.0, 0.0)

    start_dt: datetime | None = None
    end_dt: datetime | None = None
    prev_dt: datetime | None = None
    prev_step_type: str | None = None

    pre_agent_seconds: float = 0.0
    post_agent_seconds: float = 0.0
    pre_pairing_seconds: float = 0.0
    post_pairing_seconds: float = 0.0

    for step in steps:
        if not isinstance(step, dict):
            continue

        s_type = str(step.get("type") or step.get("step_type") or "UNKNOWN").strip()
        if s_type in IGNORED_STEP_TYPES:
            continue

        raw_ts = step.get("timestamp") or step.get("created_at")
        dt = _parse_iso_timestamp(raw_ts)
        if dt is None:
            continue

        if start_dt is None:
            start_dt = dt
        end_dt = dt

        is_post_edit = False
        if first_repo_edit_step is not None:
            raw_idx = step.get("step_index")
            if raw_idx is not None:
                try:
                    is_post_edit = int(raw_idx) >= first_repo_edit_step
                except (ValueError, TypeError):
                    is_post_edit = False

        if s_type == "USER_INPUT":
            if not is_subagent:
                chars = _safe_int(step.get("characters") or step.get("char_count"))
                est_prompt_sec = estimate_prompt_pairing_seconds(chars)
                if prev_dt is None or prev_step_type == "USER_INPUT":
                    pairing_delta = est_prompt_sec
                else:
                    gap = (dt - prev_dt).total_seconds()
                    if 0.0 < gap <= AFK_THRESHOLD_SECONDS:
                        pairing_delta = gap
                    else:
                        pairing_delta = est_prompt_sec
                if is_post_edit:
                    post_pairing_seconds += pairing_delta
                else:
                    pre_pairing_seconds += pairing_delta
        else:
            agent_delta = 0.0
            if prev_dt is not None:
                delta = (dt - prev_dt).total_seconds()
                max_delta = (
                    MAX_ASYNC_WAKEUP_DELTA_SECONDS
                    if s_type == "SYSTEM_MESSAGE"
                    else MAX_AGENT_STEP_DELTA_SECONDS
                )
                if 0.0 < delta <= max_delta:
                    agent_delta = delta
                elif delta == 0.0 and s_type == "PLANNER_RESPONSE":
                    agent_delta = _estimate_planner_generation_seconds(step)
            elif s_type == "PLANNER_RESPONSE":
                agent_delta = _estimate_planner_generation_seconds(step)

            if agent_delta > 0.0:
                if is_post_edit:
                    post_agent_seconds += agent_delta
                else:
                    pre_agent_seconds += agent_delta

        prev_dt = dt
        prev_step_type = s_type

    duration_seconds = (
        max(0.0, (end_dt - start_dt).total_seconds())
        if (start_dt is not None and end_dt is not None)
        else 0.0
    )

    if is_subagent:
        pre_pairing_seconds = 0.0
        post_pairing_seconds = 0.0

    total_agent = round(pre_agent_seconds + post_agent_seconds, 2)
    total_pairing = round(pre_pairing_seconds + post_pairing_seconds, 2)
    pre_agent_r = round(pre_agent_seconds, 2)
    post_agent_r = round(total_agent - pre_agent_r, 2) if post_agent_seconds > 0.0 else 0.0
    pre_pairing_r = round(pre_pairing_seconds, 2)
    post_pairing_r = (
        round(total_pairing - pre_pairing_r, 2) if post_pairing_seconds > 0.0 else 0.0
    )

    return (
        round(duration_seconds, 2),
        pre_agent_r,
        post_agent_r,
        pre_pairing_r,
        post_pairing_r,
    )


def compute_session_timings(
    steps: list[dict[str, Any]],
    is_subagent: bool = False,
) -> tuple[float, float, float]:
    """Compute (duration_seconds, active_agent_seconds, active_pairing_seconds).

    - duration_seconds: Wall-clock span from first to last valid step timestamp.
    - active_pairing_seconds:
        * Always 0.0 when is_subagent is True.
        * For root conversations, measures the human gap between the end of an
          agent turn (prev_dt) and the next USER_INPUT step when 0 < gap <= 900s.
        * For the first USER_INPUT, consecutive USER_INPUTs, or gaps > 900s (AFK)
          or <= 0s, credits estimate_prompt_pairing_seconds(characters).
    - active_agent_seconds:
        * Ignores step types in {"EPHEMERAL_MESSAGE", "CHECKPOINT", "CONVERSATION_HISTORY"}.
        * Sums step-to-step deltas for non-USER_INPUT steps.
        * Caps SYSTEM_MESSAGE transitions (subagent/daemon wakeups) at 60s so
          idle waiting for background work is not counted as active execution.
        * Caps normal agent/tool transitions at 1800s.
        * Credits fallback token-based generation time min(60.0, max(1.0, (est_tokens + thinking_tokens) / 80.0))
          when a PLANNER_RESPONSE step has a 0s timestamp delta or no prior timestamp.
    """
    duration, pre_agent, post_agent, pre_pairing, post_pairing = (
        _compute_timings_breakdown(steps, first_repo_edit_step=None, is_subagent=is_subagent)
    )
    return (
        duration,
        round(pre_agent + post_agent, 2),
        round(pre_pairing + post_pairing, 2),
    )


def compute_edit_phase_timings(
    steps: list[dict[str, Any]],
    first_repo_edit_step: int | None,
    is_subagent: bool = False,
) -> tuple[float, float, float, float]:
    """Compute (pre_edit_pairing, post_edit_pairing, pre_edit_agent, post_edit_agent).

    Step deltas with step_index < first_repo_edit_step (or when first_repo_edit_step is
    None) accumulate into pre_edit_*; step_index >= first_repo_edit_step accumulates into
    post_edit_*. Subagents always return 0.0 for both pairing phases.
    """
    _, pre_agent, post_agent, pre_pairing, post_pairing = _compute_timings_breakdown(
        steps, first_repo_edit_step=first_repo_edit_step, is_subagent=is_subagent
    )
    return (pre_pairing, post_pairing, pre_agent, post_agent)


def calculate_force_multiplier(
    pairing_seconds: Any,
    agent_seconds: Any,
    saved_seconds: Any,
) -> tuple[float, float, float]:
    """Calculate (force_multiplier, effective_output_seconds, denominator_seconds).

    Formula:
        Force Multiplier = (Human Pairing + Agent Work + Dev Time Saved) / Human Pairing
    Falls back to agent_seconds (or 1.0) as the denominator if pairing_seconds <= 0.
    """
    safe_pairing = _safe_float(pairing_seconds)
    safe_agent = _safe_float(agent_seconds)
    safe_saved = _safe_float(saved_seconds)

    if safe_pairing > 0.0:
        denominator = safe_pairing
        effective_output = safe_pairing + safe_agent + safe_saved
    elif safe_agent > 0.0:
        denominator = safe_agent
        effective_output = safe_agent + safe_saved
    else:
        return (1.0, 0.0, 0.0)

    force_multiplier = max(1.0, effective_output / denominator)
    return (force_multiplier, effective_output, denominator)


def calculate_saved_seconds(reads_cnt: Any, cmds_cnt: Any, edits_cnt: Any) -> int:
    """Calculate estimated developer seconds saved from tool action counts."""
    return (
        (_safe_int(reads_cnt) * SAVED_SECONDS_PER_READ)
        + (_safe_int(cmds_cnt) * SAVED_SECONDS_PER_CMD)
        + (_safe_int(edits_cnt) * SAVED_SECONDS_PER_EDIT)
    )


__all__ = [
    "AFK_THRESHOLD_SECONDS",
    "MAX_AGENT_STEP_DELTA_SECONDS",
    "MAX_ASYNC_WAKEUP_DELTA_SECONDS",
    "IGNORED_STEP_TYPES",
    "FILE_VIEW_TOOLS",
    "FILE_PATTERN_SEARCH_TOOLS",
    "DIR_LIST_TOOLS",
    "FILE_SEARCH_TOOLS",
    "READ_ACTION_TOOLS",
    "COMMAND_ACTION_TOOLS",
    "EDIT_ACTION_TOOLS",
    "SAVED_TIME_TOOLS",
    "SAVED_SECONDS_PER_READ",
    "SAVED_SECONDS_PER_CMD",
    "SAVED_SECONDS_PER_EDIT",
    "estimate_prompt_pairing_seconds",
    "compute_session_timings",
    "compute_edit_phase_timings",
    "calculate_force_multiplier",
    "calculate_saved_seconds",
]
