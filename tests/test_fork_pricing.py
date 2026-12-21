from __future__ import annotations

from context_monitor.pricing import recompute_step_costs


def test_recompute_step_costs_excludes_inherited_billing_and_is_idempotent() -> None:
    steps = [
        # Inherited pre-fork steps (step_index <= 10)
        {
            "step_index": 1,
            "step_type": "USER_INPUT",
            "est_tokens": 5_000,
            "created_at": "2026-12-11T15:00:00Z",
            "model_name": "Gemini 3.1 Pro",
        },
        {
            "step_index": 5,
            "step_type": "CHECKPOINT",
            "est_tokens": 3_000,
            "created_at": "2026-12-11T15:01:00Z",
            "model_name": "Gemini 3.1 Pro",
        },
        {
            "step_index": 10,
            "step_type": "PLANNER_RESPONSE",
            "est_tokens": 1_000,
            "input_tokens": 20_000,
            "cache_read_tokens": 10_000,
            "output_tokens": 1_000,
            "created_at": "2026-12-11T15:02:00Z",
            "model_name": "Gemini 3.1 Pro",
        },
        # Post-fork new steps (step_index > 10)
        {
            "step_index": 11,
            "step_type": "USER_INPUT",
            "est_tokens": 500,
            "created_at": "2026-12-21T17:00:00Z",
            "model_name": "Gemini 3.1 Pro",
        },
        {
            "step_index": 12,
            "step_type": "PLANNER_RESPONSE",
            "est_tokens": 400,
            "created_at": "2026-12-21T17:00:10Z",
            "model_name": "Gemini 3.1 Pro",
        },
    ]

    summary1 = recompute_step_costs(steps, "Gemini 3.1 Pro", fork_step_index=10)

    # Inherited steps are flagged and zero-billed
    for idx in (0, 1, 2):
        assert steps[idx]["is_inherited"] == 1
        assert steps[idx]["billed_cost"] == 0.0
        assert steps[idx]["billed_input_tokens"] == 0
        assert steps[idx]["billed_output_tokens"] == 0
        assert steps[idx]["cache_read_tokens"] == 0
        assert steps[idx]["cache_savings_cost"] == 0.0

    # Inherited CHECKPOINT did not count toward fork's compaction_count/pruned_tokens
    assert summary1["compaction_count"] == 0
    assert summary1["pruned_tokens"] == 0

    # Post-fork step 12 (fallback pricing) sees full running_ctx = 31_000 (from step 10 native) + 500 = 31_500
    assert steps[3]["is_inherited"] == 0
    assert steps[4]["is_inherited"] == 0
    assert steps[4]["billed_input_tokens"] == 31_500
    assert steps[4]["billed_output_tokens"] == 400
    assert steps[4]["billed_cost"] > 0.0

    # Summary totals equal only post-fork step 12
    assert summary1["billed_cost"] == steps[4]["billed_cost"]
    assert summary1["billed_input_tokens"] == 31_500
    assert summary1["billed_output_tokens"] == 400
    # Active live context includes full inherited prefix + new turns (31_500 + 400)
    assert summary1["active_context_tokens"] == 31_900

    # Second pass (e.g. model-fallback recomputation) MUST preserve native cache tokens in running_ctx
    summary2 = recompute_step_costs(steps, "Gemini 3.1 Pro", fork_step_index=10)
    assert summary2["active_context_tokens"] == 31_900
    assert summary2["billed_input_tokens"] == 31_500
    assert abs(summary2["billed_cost"] - summary1["billed_cost"]) < 1e-12
    assert steps[2]["cache_read_tokens"] == 0


def test_recompute_step_costs_fork_with_no_copied_prefix_steps() -> None:
    # Forked swarm worker whose transcript starts after fork_step_index
    steps = [
        {
            "step_index": 880,
            "step_type": "USER_INPUT",
            "est_tokens": 300,
            "created_at": "2026-12-21T17:16:23Z",
            "model_name": "Gemini 3.1 Pro",
        },
        {
            "step_index": 881,
            "step_type": "PLANNER_RESPONSE",
            "est_tokens": 200,
            "input_tokens": 10_000,
            "output_tokens": 200,
            "created_at": "2026-12-21T17:16:25Z",
            "model_name": "Gemini 3.1 Pro",
        },
    ]

    summary = recompute_step_costs(steps, "Gemini 3.1 Pro", fork_step_index=878)
    assert [s["is_inherited"] for s in steps] == [0, 0]
    assert summary["billed_input_tokens"] == 10_000
    assert summary["billed_output_tokens"] == 200
    assert summary["billed_cost"] > 0.0
    assert summary["active_context_tokens"] == 10_200
