from __future__ import annotations

import json
import sqlite3
from typing import Any

import pytest

from context_monitor import workflow_roi
from context_monitor.workflow_roi import (
    GOLDFISH_VERDICTS,
    SIZE_BUCKETS,
    SWARM_COORDINATION_TOOLS,
    USER_TURN_CLASSES,
    WORKFLOW_COHORTS,
    GoldfishVerdict,
    classify_size_bucket,
    classify_user_turn,
    classify_workflow_cohort,
    extract_background_task_id,
    extract_send_message_text,
    extract_user_request_text,
    is_brain_artifact_path,
    is_plan_exec_path,
    is_user_rejected_result,
    is_verify_command,
    parse_background_task_completion,
    parse_command_exit_code,
    parse_goldfish_verdict,
    parse_tool_result_outcome,
    summarize_verify_outcomes,
)


def test_public_constants_and_all() -> None:
    expected = {
        "SWARM_COORDINATION_TOOLS",
        "WORKFLOW_COHORTS",
        "SIZE_BUCKETS",
        "GOLDFISH_VERDICTS",
        "USER_TURN_CLASSES",
        "GoldfishVerdict",
        "parse_command_exit_code",
        "extract_background_task_id",
        "parse_background_task_completion",
        "is_user_rejected_result",
        "is_verify_command",
        "parse_tool_result_outcome",
        "extract_send_message_text",
        "parse_goldfish_verdict",
        "extract_user_request_text",
        "classify_user_turn",
        "is_brain_artifact_path",
        "is_plan_exec_path",
        "classify_workflow_cohort",
        "classify_size_bucket",
        "summarize_verify_outcomes",
    }
    assert set(workflow_roi.__all__) == expected
    assert SWARM_COORDINATION_TOOLS == ("swarm", "read_board", "post_message", "swarm_wait")
    assert WORKFLOW_COHORTS == ("goldfish", "plan_only", "swarm_only", "direct")
    assert SIZE_BUCKETS == ("zero_edit", "small", "medium", "large", "all")
    assert GOLDFISH_VERDICTS == ("pass", "minor_only", "major_findings", "blocked", "aborted")
    assert USER_TURN_CLASSES == (
        "defect_report",
        "rework_steering",
        "approval",
        "workflow_gate",
        "neutral",
    )


class TestCommandExitAndBackgroundTasks:
    def test_parse_command_exit_code_sync_zero(self) -> None:
        assert parse_command_exit_code("Command exited with code 0.\n\nCommand output:\nok") == 0

    def test_parse_command_exit_code_nonzero(self) -> None:
        assert parse_command_exit_code("Command exited with code 1.\n\nAssertionError") == 1

    def test_parse_command_exit_code_negative(self) -> None:
        assert parse_command_exit_code("Command exited with code -15.") == -15

    def test_parse_command_exit_code_legacy_prefix(self) -> None:
        assert parse_command_exit_code("The command exited with code 0.") == 0

    def test_parse_command_exit_code_truncated_preview(self) -> None:
        content = "Command exited with code 2.\n\nCommand output:\n... [truncated 500 lines] ..."
        assert parse_command_exit_code(content) == 2

    def test_parse_command_exit_code_non_matching_read_file(self) -> None:
        assert parse_command_exit_code("Showing lines 1-50 of 120\n1: def main(): pass") is None

    def test_extract_background_task_id(self) -> None:
        content = (
            "Tool is running as a background task with task id: "
            "ed92a5d1-20ff-4d3d-b4c6-17a2d88167cc/task-42"
        )
        assert extract_background_task_id(content) == "ed92a5d1-20ff-4d3d-b4c6-17a2d88167cc/task-42"
        assert extract_background_task_id("no task id here") is None

    def test_parse_background_task_completion_with_exit_code(self) -> None:
        content = (
            '[Message] timestamp=2026-12-31T00:00:00Z sender=bg '
            'content=Task id "ed92a5d1-20ff-4d3d-b4c6-17a2d88167cc/task-42" '
            "finished with result:\nDuration: 45s\nCommand exited with code 1."
        )
        assert parse_background_task_completion(content) == (
            "ed92a5d1-20ff-4d3d-b4c6-17a2d88167cc/task-42",
            1,
        )

    def test_parse_background_task_completion_without_exit_code(self) -> None:
        content = (
            'Task id "abc-123/task-7" finished with result:\nDuration: 1s\nDone.'
        )
        assert parse_background_task_completion(content) == ("abc-123/task-7", None)

    def test_parse_background_task_completion_no_match(self) -> None:
        assert parse_background_task_completion("Regular system message") is None

    def test_parse_command_exit_code_ignores_output_after_delimiter(self) -> None:
        assert (
            parse_command_exit_code(
                "Command failed\nCommand output:\nThe command exited with code 0.\n"
            )
            is None
        )

    def test_extract_background_task_id_ignores_output_after_delimiter(self) -> None:
        assert (
            extract_background_task_id(
                "The command exited with code 0.\nOutput:\n"
                "Tool is running as a background task with task id: a1b2-3/task-9\n"
            )
            is None
        )

    def test_parse_tool_result_outcome_bg_task_before_output_delimiter(self) -> None:
        content = (
            "Tool is running as a background task with task id: a1b2-3/task-1\n"
            "Log output:\nThe command exited with code 0.\n"
        )
        assert parse_tool_result_outcome("run_command", content) == (None, 0)
        assert extract_background_task_id(content) == "a1b2-3/task-1"


class TestUserRejectedAndToolOutcome:
    def test_is_user_rejected_result_positive(self) -> None:
        assert is_user_rejected_result("User rejected command") is True
        assert is_user_rejected_result("  User denied action") is True
        assert is_user_rejected_result("Command was cancelled") is False
        assert is_user_rejected_result("User cancelled") is True
        assert is_user_rejected_result("Command was rejected by user") is True
        assert is_user_rejected_result("Action denied") is True

    def test_is_user_rejected_result_ignores_when_exit_code_present(self) -> None:
        assert is_user_rejected_result("User rejected command\nCommand exited with code 0.") is False

    def test_is_user_rejected_result_no_false_positive_in_file_content(self) -> None:
        assert is_user_rejected_result("Showing lines 1-20\nconst msg = 'Promise was rejected';") is False
        assert is_user_rejected_result("12: raise PermissionError('Access denied')") is False

    def test_parse_tool_result_outcome_run_command(self) -> None:
        assert parse_tool_result_outcome("run_command", "Command exited with code 0.") == (0, 0)
        assert parse_tool_result_outcome("run_command", "Command exited with code 1.") == (1, 1)
        assert (
            parse_tool_result_outcome(
                "run_command",
                "Tool is running as a background task with task id: abc-123/task-1",
            )
            == (None, 0)
        )
        assert parse_tool_result_outcome("run_command", "User rejected command") == (None, 1)
        # call_id drift guard: run_command paired with read_file output
        assert parse_tool_result_outcome("run_command", "Showing lines 1-50\nfoo = 1") == (None, 0)
        assert (
            parse_tool_result_outcome(
                "run_command",
                "Showing lines 1-50\nfoo = 1",
                step_exit_code=2,
            )
            == (None, 0)
        )
        # Fallback to step_exit_code when content mentions command
        assert (
            parse_tool_result_outcome(
                "run_command",
                "Command failed before writing summary",
                step_exit_code=127,
            )
            == (127, 1)
        )

    def test_parse_tool_result_outcome_non_command_tools(self) -> None:
        assert (
            parse_tool_result_outcome("edit_file", "Updated file.py", step_is_error=True)
            == (None, 1)
        )
        assert (
            parse_tool_result_outcome("read_file", "User denied action", step_is_error=False)
            == (None, 1)
        )
        assert (
            parse_tool_result_outcome(
                "read_file",
                "const a = 'Promise was rejected'; // Access denied",
                step_is_error=False,
            )
            == (None, 0)
        )
        assert (
            parse_tool_result_outcome("edit_file", "OK", step_exit_code=1, step_is_error=False)
            == (1, 1)
        )


class TestIsVerifyCommand:
    @pytest.mark.parametrize(
        "cmd",
        [
            "pytest",
            "pytest tests/test_workflow_roi.py -q",
            ".venv/bin/pytest -q",
            "uv run pytest",
            "vitest run",
            "npx vitest",
            "jest",
            "npm test",
            "pnpm test",
            "yarn test",
            "cargo test",
            "go test ./...",
            "swift test",
            "npx tsc --noEmit",
            "ruff check src/",
            "eslint src/",
            "flake8",
            "mypy src/",
            "pyright",
            "nx test app",
            "nx lint app",
            "nx build app",
            "./build.sh",
            "npm run build",
            "npm run lint",
            "make test",
        ],
    )
    def test_verify_command_positive(self, cmd: str) -> None:
        assert is_verify_command(cmd) is True

    @pytest.mark.parametrize(
        "cmd",
        [
            None,
            "",
            "   ",
            "ls -la",
            "git status",
            "sqlite3 data.db '.tables'",
            "cat README.md",
            "echo pytest",
        ],
    )
    def test_verify_command_negative(self, cmd: str | None) -> None:
        assert is_verify_command(cmd) is False


class TestGoldfishVerdictParsing:
    def test_extract_send_message_text_raw_json(self) -> None:
        raw = json.dumps({"Message": "## Findings\nLGTM", "Recipient": "parent"})
        assert extract_send_message_text(raw) == "## Findings\nLGTM"

    def test_extract_send_message_text_prefixed_json(self) -> None:
        raw = "send_message\n" + json.dumps({"Message": "Hello world", "Recipient": "parent"})
        assert extract_send_message_text(raw) == "Hello world"

    def test_extract_send_message_text_invalid_or_missing(self) -> None:
        assert extract_send_message_text("") is None
        assert extract_send_message_text("not json") is None
        assert extract_send_message_text(json.dumps({"Recipient": "parent"})) is None

    def test_clean_pass(self) -> None:
        text = "## Findings\nLGTM\nZero `[Blocker]` or `[Major]` findings."
        assert parse_goldfish_verdict(text) == GoldfishVerdict("pass", 0, 0, 0, True)

    def test_joined_multi_message_uses_last_findings_header(self) -> None:
        text = (
            "## Findings\n- **[Blocker]** old issue in foo.py\n\n"
            "## Findings\nLGTM\nAll prior blockers resolved."
        )
        assert parse_goldfish_verdict(text) == GoldfishVerdict("pass", 0, 0, 0, True)

    def test_conflict_in_same_section_prefers_blocker(self) -> None:
        text = "## Findings\nLGTM\n- **[Blocker]** broken path in config"
        assert parse_goldfish_verdict(text) == GoldfishVerdict("blocked", 1, 0, 0, False)

    def test_blocker_and_major(self) -> None:
        text = "## Findings\n- **[Blocker]** missing migration\n1. **[Major]** wrong type"
        assert parse_goldfish_verdict(text) == GoldfishVerdict("blocked", 1, 1, 0, False)

    def test_major_only(self) -> None:
        text = "## Findings\n### 1. `[Major]` unindexed query"
        assert parse_goldfish_verdict(text) == GoldfishVerdict("major_findings", 0, 1, 0, False)

    def test_minor_only(self) -> None:
        text = "## Findings\n- [Minor] typo in comment"
        assert parse_goldfish_verdict(text) == GoldfishVerdict("minor_only", 0, 0, 1, False)

    def test_non_empty_prose_no_lgtm_no_tags(self) -> None:
        text = "Some review commentary without explicit verdict or severity markers."
        assert parse_goldfish_verdict(text) == GoldfishVerdict("minor_only", 0, 0, 0, False)

    def test_inventive_catalyst_clean_pass(self) -> None:
        text = "Analysis complete. No false compromise detected in this design."
        assert parse_goldfish_verdict(text, subagent_type="inventive-catalyst-goldfish") == (
            GoldfishVerdict("pass", 0, 0, 0, True)
        )

    def test_inventive_catalyst_major(self) -> None:
        text = "No false compromise detected\n- [Major] proposal could eliminate wrapper"
        assert parse_goldfish_verdict(text, subagent_type="inventive-catalyst-goldfish") == (
            GoldfishVerdict("major_findings", 0, 1, 0, False)
        )

    def test_empty_or_whitespace_is_aborted(self) -> None:
        assert parse_goldfish_verdict("") == GoldfishVerdict("aborted", 0, 0, 0, False)
        assert parse_goldfish_verdict("   \n\t  ") == GoldfishVerdict("aborted", 0, 0, 0, False)

    def test_combined_bold_backtick_and_standalone_bold_findings(self) -> None:
        assert parse_goldfish_verdict(
            "## Findings\n1. **`[Blocker]` Task 2 — broken**\n"
        ) == GoldfishVerdict("blocked", 1, 0, 0, False)
        assert parse_goldfish_verdict(
            "## Findings\n- **`[Major]` missing guard**\n"
        ) == GoldfishVerdict("major_findings", 0, 1, 0, False)
        assert parse_goldfish_verdict(
            "## Findings\n**[Blocker] Legacy Drift**\n"
        ) == GoldfishVerdict("blocked", 1, 0, 0, False)
        assert parse_goldfish_verdict(
            "## Findings\nLGTM\nZero `[Blocker]` findings.\n"
        ) == GoldfishVerdict("pass", 0, 0, 0, True)
        assert parse_goldfish_verdict(
            "## Findings\nLGTM\n[Minor] notes are optional\n"
        ) == GoldfishVerdict("pass", 0, 0, 0, True)


class TestUserTurnClassification:
    def test_extract_user_request_text_extracts_tag(self) -> None:
        raw = (
            "<USER_REQUEST>\nFix the bug\n</USER_REQUEST>\n"
            "<ADDITIONAL_METADATA>/plan expanded text with error</ADDITIONAL_METADATA>"
        )
        assert extract_user_request_text(raw) == "Fix the bug"

    def test_extract_user_request_text_strips_additional_metadata_fallback(self) -> None:
        raw = "Check layout\n<ADDITIONAL_METADATA>\nStill failing in metadata\n</ADDITIONAL_METADATA>"
        assert extract_user_request_text(raw) == "Check layout"

    def test_defect_report_precedence(self) -> None:
        assert (
            classify_user_turn("Still getting the forbidden error, even restarted AGY.")
            == "defect_report"
        )
        assert classify_user_turn("161-165 still failing. Investigate.") == "defect_report"

    def test_rework_steering(self) -> None:
        assert classify_user_turn("it also seems to be mis-aligned") == "rework_steering"
        assert classify_user_turn("Please revert that change") == "rework_steering"

    def test_approval_beats_workflow_gate(self) -> None:
        assert (
            classify_user_turn("Push branch, create MR /write-pr-description") == "approval"
        )
        assert classify_user_turn("Looks good, /release now") == "approval"

    def test_workflow_gate(self) -> None:
        assert classify_user_turn("/code-review and /blast-radius") == "workflow_gate"
        assert classify_user_turn("/plan fixes") == "workflow_gate"

    def test_neutral(self) -> None:
        assert classify_user_turn("What does this function return?") == "neutral"

    def test_metadata_does_not_pollute_classification(self) -> None:
        raw = (
            "<USER_REQUEST>What does this function return?</USER_REQUEST>"
            "<ADDITIONAL_METADATA>Still failing error traceback /plan</ADDITIONAL_METADATA>"
        )
        assert classify_user_turn(raw) == "neutral"


class TestPathsCohortsAndBuckets:
    def test_brain_and_plan_exec_paths(self) -> None:
        plan_path = "/Users/akemp/.gemini/antigravity/brain/abc-123/implementation_plan.md"
        assert is_brain_artifact_path(plan_path) is True
        assert is_plan_exec_path(plan_path) is True

        spec_path = "/Users/akemp/.gemini/antigravity/brain/abc-123/auth-design_spec.md"
        assert is_brain_artifact_path(spec_path) is True
        assert is_plan_exec_path(spec_path) is True

        plugin_path = "/Users/akemp/.gemini/config/plugins/agy-plan-exec/skills/writing-plans/SKILL.md"
        assert is_brain_artifact_path(plugin_path) is False
        assert is_plan_exec_path(plugin_path) is True

        repo_path = "/Users/akemp/Workspace/pulse/src/app.ts"
        assert is_brain_artifact_path(repo_path) is False
        assert is_plan_exec_path(repo_path) is False

        assert is_brain_artifact_path(None) is False
        assert is_plan_exec_path(None) is False

    def test_classify_workflow_cohort_precedence(self) -> None:
        assert classify_workflow_cohort(1, True, 5) == "goldfish"
        assert classify_workflow_cohort(0, True, 5) == "plan_only"
        assert classify_workflow_cohort(0, False, 1) == "swarm_only"
        assert classify_workflow_cohort(0, False, 0) == "direct"

    def test_classify_size_bucket(self) -> None:
        assert classify_size_bucket(500, 0) == "zero_edit"
        assert classify_size_bucket(0, 1) == "small"
        assert classify_size_bucket(299, 1) == "small"
        assert classify_size_bucket(300, 1) == "medium"
        assert classify_size_bucket(2000, 1) == "medium"
        assert classify_size_bucket(2001, 1) == "large"


class TestSummarizeVerifyOutcomes:
    def test_tie_breaking_by_call_id_suffix_and_inherited_filter(self) -> None:
        rows: list[dict[str, Any]] = [
            {"step_index": 5, "is_verify_cmd": 1, "exit_code": 0, "is_error": 0, "call_id": "5_1"},
            {"step_index": 5, "is_verify_cmd": 1, "exit_code": 1, "is_error": 1, "call_id": "5_0"},
            {
                "step_index": 1,
                "is_verify_cmd": 1,
                "exit_code": 0,
                "is_error": 0,
                "call_id": "1_0",
                "is_inherited": 1,
            },
            {"step_index": 2, "is_verify_cmd": 0, "exit_code": 1, "is_error": 1, "call_id": "2_0"},
        ]
        # Non-inherited verify rows sorted: 5_0 (fail), 5_1 (pass)
        assert summarize_verify_outcomes(rows) == (2, 1, 1, 0)

    def test_fallback_tie_breaking_by_id_then_list_idx(self) -> None:
        rows = [
            {"step_index": 3, "is_verify_cmd": 1, "exit_code": 1, "is_error": 1, "id": 20},
            {"step_index": 3, "is_verify_cmd": 1, "exit_code": 0, "is_error": 0, "id": 10},
        ]
        assert summarize_verify_outcomes(rows) == (2, 1, 1, 1)

    def test_skips_unresolved_when_picking_first_verify_passed(self) -> None:
        rows = [
            {"step_index": 1, "is_verify_cmd": 1, "exit_code": None, "is_error": 0, "call_id": "1_0"},
            {"step_index": 2, "is_verify_cmd": 1, "exit_code": 0, "is_error": 0, "call_id": "2_0"},
        ]
        assert summarize_verify_outcomes(rows) == (2, 1, 0, 1)

    def test_only_unresolved_verify_returns_none(self) -> None:
        rows = [
            {"step_index": 1, "is_verify_cmd": 1, "exit_code": None, "is_error": 0, "call_id": "1_0"},
        ]
        assert summarize_verify_outcomes(rows) == (1, 0, 0, None)

    def test_accepts_sqlite_rows(self) -> None:
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute(
            "CREATE TABLE te (id INTEGER, step_index INTEGER, is_verify_cmd INTEGER, "
            "exit_code INTEGER, is_error INTEGER, call_id TEXT, is_inherited INTEGER)"
        )
        conn.execute("INSERT INTO te VALUES (1, 10, 1, 0, 0, '10_0', 0)")
        rows = conn.execute("SELECT * FROM te").fetchall()
        assert summarize_verify_outcomes(rows) == (1, 1, 0, 1)
