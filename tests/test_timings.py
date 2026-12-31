"""Unit tests for pure inter-turn human pairing time, agent execution time, and force multiplier."""

import pytest

from context_monitor.timings import (
    AFK_THRESHOLD_SECONDS,
    COMMAND_ACTION_TOOLS,
    EDIT_ACTION_TOOLS,
    FILE_SEARCH_TOOLS,
    FILE_VIEW_TOOLS,
    MAX_AGENT_STEP_DELTA_SECONDS,
    MAX_ASYNC_WAKEUP_DELTA_SECONDS,
    READ_ACTION_TOOLS,
    SAVED_SECONDS_PER_CMD,
    SAVED_SECONDS_PER_EDIT,
    SAVED_SECONDS_PER_READ,
    SAVED_TIME_TOOLS,
    calculate_force_multiplier,
    calculate_saved_seconds,
    compute_session_timings,
    estimate_prompt_pairing_seconds,
)


def test_constants():
    assert AFK_THRESHOLD_SECONDS == 900.0
    assert MAX_AGENT_STEP_DELTA_SECONDS == 1800.0
    assert MAX_ASYNC_WAKEUP_DELTA_SECONDS == 60.0


def test_package_exports():
    import context_monitor
    from context_monitor import timings

    expected_symbols = (
        "AFK_THRESHOLD_SECONDS",
        "MAX_AGENT_STEP_DELTA_SECONDS",
        "MAX_ASYNC_WAKEUP_DELTA_SECONDS",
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
        "calculate_force_multiplier",
        "calculate_saved_seconds",
    )

    for symbol in expected_symbols:
        assert hasattr(timings, symbol)
        assert symbol in timings.__all__
        assert hasattr(context_monitor, symbol)
        assert symbol in context_monitor.__all__


def test_tool_category_constants():
    assert FILE_VIEW_TOOLS == ("view_file", "read_file")
    assert FILE_SEARCH_TOOLS == ("grep_search", "find_by_name", "list_dir")
    assert READ_ACTION_TOOLS == FILE_VIEW_TOOLS + FILE_SEARCH_TOOLS
    assert COMMAND_ACTION_TOOLS == ("run_command",)
    assert EDIT_ACTION_TOOLS == (
        "write_to_file",
        "write_file",
        "replace_file_content",
        "edit_file",
        "multi_replace_file_content",
    )
    assert SAVED_TIME_TOOLS == READ_ACTION_TOOLS + COMMAND_ACTION_TOOLS + EDIT_ACTION_TOOLS
    assert "read_file" in FILE_VIEW_TOOLS
    assert "read_file" in READ_ACTION_TOOLS
    assert "write_file" in EDIT_ACTION_TOOLS
    assert "edit_file" in EDIT_ACTION_TOOLS
    assert len(SAVED_TIME_TOOLS) == len(set(SAVED_TIME_TOOLS))
    assert SAVED_SECONDS_PER_READ == 30
    assert SAVED_SECONDS_PER_CMD == 45
    assert SAVED_SECONDS_PER_EDIT == 120


def test_calculate_saved_seconds():
    assert calculate_saved_seconds(2, 3, 4) == (2 * 30) + (3 * 45) + (4 * 120)
    assert isinstance(calculate_saved_seconds(1, 1, 1), int)
    assert calculate_saved_seconds(0, 0, 0) == 0
    assert calculate_saved_seconds(None, -5, "invalid") == 0
    assert calculate_saved_seconds("2", "3", "4") == (2 * 30) + (3 * 45) + (4 * 120)
    assert calculate_saved_seconds(float("nan"), float("inf"), float("-inf")) == 0
    assert calculate_saved_seconds(2, "invalid", 1) == (2 * 30) + (1 * 120)


def test_estimate_prompt_pairing_seconds():
    # Base 15s + 1s per 5 chars, clamped to [15.0, 900.0]
    assert estimate_prompt_pairing_seconds(0) == 15.0
    assert estimate_prompt_pairing_seconds(100) == 35.0
    assert estimate_prompt_pairing_seconds(50000) == 900.0
    # Edge cases: negative, None, string numbers, invalid strings, floats
    assert estimate_prompt_pairing_seconds(-10) == 15.0
    assert estimate_prompt_pairing_seconds(None) == 15.0
    assert estimate_prompt_pairing_seconds("100") == 35.0
    assert estimate_prompt_pairing_seconds("not_a_number") == 15.0
    assert estimate_prompt_pairing_seconds(100.5) == 35.0


def test_compute_session_timings_root_conversation():
    steps = [
        # Initial user prompt: 100 chars -> 15 + 20 = 35s pairing
        {
            "timestamp": "2026-10-20T10:00:00Z",
            "type": "USER_INPUT",
            "characters": 100,
            "est_tokens": 25,
        },
        # Agent step 1: +10s agent work
        {
            "timestamp": "2026-10-20T10:00:10Z",
            "type": "PLANNER_RESPONSE",
            "characters": 400,
            "est_tokens": 100,
        },
        # Agent step 2: +15s agent work
        {
            "timestamp": "2026-10-20T10:00:25Z",
            "type": "PLANNER_RESPONSE",
            "characters": 800,
            "est_tokens": 200,
        },
        # Human reads output & writes next prompt for 120s (<= 900s AFK threshold) -> +120s pairing
        {
            "timestamp": "2026-10-20T10:02:25Z",
            "type": "USER_INPUT",
            "characters": 50,
            "est_tokens": 12,
        },
        # Agent responds: +20s agent work
        {
            "timestamp": "2026-10-20T10:02:45Z",
            "type": "PLANNER_RESPONSE",
            "characters": 300,
            "est_tokens": 75,
        },
        # Human goes AFK for 1 hour (3600s > 900s), then sends 200-char prompt -> +55s estimated pairing
        {
            "timestamp": "2026-10-20T11:02:45Z",
            "type": "USER_INPUT",
            "characters": 200,
            "est_tokens": 50,
        },
        # Agent responds: +5s agent work
        {
            "timestamp": "2026-10-20T11:02:50Z",
            "type": "PLANNER_RESPONSE",
            "characters": 200,
            "est_tokens": 50,
        },
    ]

    duration_sec, agent_sec, pairing_sec = compute_session_timings(
        steps, is_subagent=False
    )
    assert duration_sec == 3770.0
    assert agent_sec == 10.0 + 15.0 + 20.0 + 5.0
    assert pairing_sec == 35.0 + 120.0 + 55.0


def test_compute_session_timings_subagent_zero_pairing_and_wakeup_exclusion():
    steps = [
        {
            "timestamp": "2026-10-20T10:00:00Z",
            "type": "USER_INPUT",
            "characters": 500,
            "est_tokens": 125,
        },
        {
            "timestamp": "2026-10-20T10:00:12Z",
            "type": "PLANNER_RESPONSE",
            "characters": 400,
            "est_tokens": 100,
        },
        # Parent waits 300s for a subagent wakeup via SYSTEM_MESSAGE (> 60s cap -> excluded!)
        {
            "timestamp": "2026-10-20T10:05:12Z",
            "type": "SYSTEM_MESSAGE",
            "characters": 300,
            "est_tokens": 75,
        },
        # Agent processes wakeup for 8s
        {
            "timestamp": "2026-10-20T10:05:20Z",
            "type": "PLANNER_RESPONSE",
            "characters": 600,
            "est_tokens": 150,
        },
    ]

    # As a subagent: pairing is 0.0, agent work is 12s + 8s = 20s (300s idle wait excluded)
    duration_sec, agent_sec, pairing_sec = compute_session_timings(
        steps, is_subagent=True
    )
    assert duration_sec == 320.0
    assert agent_sec == 20.0
    assert pairing_sec == 0.0


def test_compute_session_timings_system_message_within_cap():
    # SYSTEM_MESSAGE wakeup <= 60s should be credited as active agent work
    steps = [
        {"timestamp": "2026-10-20T10:00:00Z", "type": "USER_INPUT", "characters": 100},
        {"timestamp": "2026-10-20T10:00:10Z", "type": "PLANNER_RESPONSE"},
        # 25s wakeup delta (<= 60s cap) -> credited!
        {"timestamp": "2026-10-20T10:00:35Z", "type": "SYSTEM_MESSAGE"},
        {"timestamp": "2026-10-20T10:00:40Z", "type": "PLANNER_RESPONSE"},
    ]
    dur, agent, pairing = compute_session_timings(steps, is_subagent=False)
    assert dur == 40.0
    assert agent == 10.0 + 25.0 + 5.0  # 40.0s
    assert pairing == 35.0


def test_calculate_force_multiplier():
    # 10m (600s) pairing, 20m (1200s) agent work, 30m (1800s) dev time saved
    # Total output = 3600s, Force Multiplier = 3600 / 600 = 6.0x
    fm, eff_sec, denom_sec = calculate_force_multiplier(600.0, 1200.0, 1800.0)
    assert fm == pytest.approx(6.0)
    assert eff_sec == pytest.approx(3600.0)
    assert denom_sec == pytest.approx(600.0)

    # Zero pairing fallback to agent_seconds
    fm_sub, eff_sub, denom_sub = calculate_force_multiplier(0.0, 300.0, 600.0)
    assert fm_sub == pytest.approx(3.0)
    assert eff_sub == pytest.approx(900.0)
    assert denom_sub == pytest.approx(300.0)

    # Zero pairing and zero agent returns default (1.0, 0.0, 0.0)
    fm_zero, eff_zero, denom_zero = calculate_force_multiplier(0.0, 0.0, 500.0)
    assert fm_zero == 1.0
    assert eff_zero == 0.0
    assert denom_zero == 0.0

    # Robustness against string inputs, NaN, negative values, Inf
    fm_str, eff_str, denom_str = calculate_force_multiplier("600.0", "1200.0", "1800.0")
    assert fm_str == pytest.approx(6.0)
    assert eff_str == pytest.approx(3600.0)
    assert denom_str == pytest.approx(600.0)

    fm_nan, eff_nan, denom_nan = calculate_force_multiplier(
        "invalid", float("nan"), 100.0
    )
    assert fm_nan == 1.0
    assert eff_nan == 0.0
    assert denom_nan == 0.0

    fm_neg, eff_neg, denom_neg = calculate_force_multiplier(-100.0, 50.0, 50.0)
    assert fm_neg == pytest.approx(2.0)
    assert eff_neg == pytest.approx(100.0)
    assert denom_neg == pytest.approx(50.0)


def test_compute_session_timings_edge_cases():
    # Empty steps
    assert compute_session_timings([]) == (0.0, 0.0, 0.0)

    # Ignored steps only
    ignored = [
        {"timestamp": "2026-10-20T10:00:00Z", "type": "EPHEMERAL_MESSAGE"},
        {"timestamp": "2026-10-20T10:01:00Z", "type": "CHECKPOINT"},
        {"timestamp": "2026-10-20T10:02:00Z", "type": "CONVERSATION_HISTORY"},
    ]
    assert compute_session_timings(ignored) == (0.0, 0.0, 0.0)

    # Consecutive USER_INPUT steps credit estimate_prompt_pairing_seconds each
    consecutive_prompts = [
        {"timestamp": "2026-10-20T10:00:00Z", "type": "USER_INPUT", "characters": 100},
        {"timestamp": "2026-10-20T10:00:10Z", "type": "USER_INPUT", "characters": 50},
    ]
    dur, agent, pairing = compute_session_timings(consecutive_prompts)
    assert dur == 10.0
    assert agent == 0.0
    assert pairing == 35.0 + 25.0

    # Delta == 0 fallback for PLANNER_RESPONSE with tokens
    zero_delta_steps = [
        {"timestamp": "2026-10-20T10:00:00Z", "type": "USER_INPUT", "characters": 100},
        {
            "timestamp": "2026-10-20T10:00:00Z",
            "type": "PLANNER_RESPONSE",
            "est_tokens": 160,
            "thinking_tokens": 80,
        },
    ]
    dur, agent, pairing = compute_session_timings(zero_delta_steps)
    # out_tok = 240 -> 240 / 80.0 = 3.0s fallback
    assert agent == 3.0
    assert pairing == 35.0

    # Delta == 0 fallback for PLANNER_RESPONSE with 0 tokens (must be 0.0s when out_tok == 0)
    zero_delta_zero_tokens = [
        {"timestamp": "2026-10-20T10:00:00Z", "type": "USER_INPUT", "characters": 100},
        {
            "timestamp": "2026-10-20T10:00:00Z",
            "type": "PLANNER_RESPONSE",
            "est_tokens": 0,
            "thinking_tokens": 0,
        },
    ]
    dur, agent, pairing = compute_session_timings(zero_delta_zero_tokens)
    assert agent == 0.0
    assert pairing == 35.0

    # First step is PLANNER_RESPONSE with tokens
    first_step_planner = [
        {
            "timestamp": "2026-10-20T10:00:00Z",
            "type": "PLANNER_RESPONSE",
            "est_tokens": 80,
        },
    ]
    dur, agent, pairing = compute_session_timings(first_step_planner)
    assert agent == 1.0
    assert pairing == 0.0

    # First step is PLANNER_RESPONSE with 0 tokens (0.0s when out_tok == 0)
    first_step_zero_tokens = [
        {
            "timestamp": "2026-10-20T10:00:00Z",
            "type": "PLANNER_RESPONSE",
            "est_tokens": 0,
        },
    ]
    dur, agent, pairing = compute_session_timings(first_step_zero_tokens)
    assert agent == 0.0
    assert pairing == 0.0

    # Mixed offset-naive and offset-aware ISO timestamps
    mixed_tz_steps = [
        {"timestamp": "2026-10-20T10:00:00Z", "type": "USER_INPUT", "characters": 100},
        {
            "timestamp": "2026-10-20 10:00:15",
            "type": "PLANNER_RESPONSE",
            "characters": 200,
        },
    ]
    dur, agent, pairing = compute_session_timings(mixed_tz_steps)
    assert dur == 15.0
    assert agent == 15.0
    assert pairing == 35.0

    # Unix epoch timestamps (int and float and string)
    epoch_steps = [
        {"timestamp": 1761000000, "type": "USER_INPUT", "characters": 100},
        {"timestamp": "1761000020", "type": "PLANNER_RESPONSE", "characters": 200},
    ]
    dur, agent, pairing = compute_session_timings(epoch_steps)
    assert dur == 20.0
    assert agent == 20.0
    assert pairing == 35.0

    # Malformed steps in list (None, non-dict, non-int characters)
    malformed_steps = [
        None,
        "corrupted_entry",
        {
            "timestamp": "2026-10-20T10:00:00Z",
            "type": "USER_INPUT",
            "characters": "not_an_int",
        },
        {
            "timestamp": "2026-10-20T10:00:10Z",
            "type": "PLANNER_RESPONSE",
            "est_tokens": "invalid",
        },
    ]
    dur, agent, pairing = compute_session_timings(malformed_steps)
    assert dur == 10.0
    assert agent == 10.0
    assert pairing == 15.0  # Safe fallback for invalid char count

    # Backward compatibility with created_at and step_type keys
    compat_steps = [
        {
            "created_at": "2026-10-20T10:00:00Z",
            "step_type": "USER_INPUT",
            "characters": 100,
        },
        {
            "created_at": "2026-10-20T10:00:15Z",
            "step_type": "PLANNER_RESPONSE",
            "characters": 200,
        },
    ]
    dur, agent, pairing = compute_session_timings(compat_steps)
    assert dur == 15.0
    assert agent == 15.0
    assert pairing == 35.0


def test_compute_edit_phase_timings_partition_invariant():
    from context_monitor import timings

    assert "compute_edit_phase_timings" in timings.__all__

    steps = [
        {"step_index": 0, "timestamp": "2026-10-20T10:00:00Z", "type": "USER_INPUT", "characters": 100},  # 35s pairing
        {"step_index": 1, "timestamp": "2026-10-20T10:00:10Z", "type": "PLANNER_RESPONSE"},  # 10s agent
        {"step_index": 2, "timestamp": "2026-10-20T10:01:10Z", "type": "USER_INPUT", "characters": 50},  # 60s pairing
        {"step_index": 3, "timestamp": "2026-10-20T10:01:30Z", "type": "PLANNER_RESPONSE"},  # 20s agent (first edit step)
        {"step_index": 4, "timestamp": "2026-10-20T10:02:00Z", "type": "USER_INPUT", "characters": 25},  # 30s pairing
        {"step_index": 5, "timestamp": "2026-10-20T10:02:15Z", "type": "PLANNER_RESPONSE"},  # 15s agent
    ]
    _, total_agent, total_pair = compute_session_timings(steps, is_subagent=False)

    # first_repo_edit_step = None -> all in pre_edit
    pre_p, post_p, pre_a, post_a = timings.compute_edit_phase_timings(steps, None)
    assert (pre_p, post_p, pre_a, post_a) == (total_pair, 0.0, total_agent, 0.0)

    # first_repo_edit_step = 0 -> all in post_edit
    pre_p, post_p, pre_a, post_a = timings.compute_edit_phase_timings(steps, 0)
    assert (pre_p, post_p, pre_a, post_a) == (0.0, total_pair, 0.0, total_agent)

    # first_repo_edit_step = 3 -> step 3 itself is counted in post_edit_*
    pre_p, post_p, pre_a, post_a = timings.compute_edit_phase_timings(steps, 3)
    assert pre_p == 95.0
    assert post_p == 30.0
    assert pre_a == 10.0
    assert post_a == 35.0
    assert round(pre_p + post_p, 2) == total_pair
    assert round(pre_a + post_a, 2) == total_agent

    # is_subagent=True zeroes both pre_edit_pairing and post_edit_pairing
    pre_p, post_p, pre_a, post_a = timings.compute_edit_phase_timings(
        steps, 3, is_subagent=True
    )
    assert pre_p == 0.0
    assert post_p == 0.0
    assert pre_a == 10.0
    assert post_a == 35.0

