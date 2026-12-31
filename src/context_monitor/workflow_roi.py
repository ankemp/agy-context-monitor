"""
Workflow ROI Parsers & Classifiers
----------------------------------
Pure, schema-independent parsers and classifiers for command exit codes,
background task completions, verification commands, Goldfish review verdicts,
post-edit user steering turns, workflow cohorts, and edit-size buckets.
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from context_monitor.tools import COMMAND_ACTION_TOOLS

SWARM_COORDINATION_TOOLS: tuple[str, ...] = (
    "swarm",
    "read_board",
    "post_message",
    "swarm_wait",
)
WORKFLOW_COHORTS: tuple[str, ...] = ("goldfish", "plan_only", "swarm_only", "direct")
SIZE_BUCKETS: tuple[str, ...] = ("zero_edit", "small", "medium", "large", "all")
GOLDFISH_VERDICTS: tuple[str, ...] = (
    "pass",
    "minor_only",
    "major_findings",
    "blocked",
    "aborted",
)
USER_TURN_CLASSES: tuple[str, ...] = (
    "defect_report",
    "rework_steering",
    "approval",
    "workflow_gate",
    "neutral",
)

_RE_CMD_EXIT = re.compile(r"\b(?:The )?[Cc]ommand exited with code (-?\d+)\.")
_RE_BG_TASK_ID = re.compile(r"task id:\s*([a-f0-9-]+/task-\d+)", re.I)
_RE_OUTPUT_DELIMITER = re.compile(
    r"^\s*(?:Command\s+output|Log\s+output|Output):",
    re.I | re.M,
)
_RE_BG_COMPLETION = re.compile(
    r'Task id "([a-f0-9-]+/task-\d+)" finished with result:(.*)',
    re.S,
)
_RE_USER_REJECTED = re.compile(
    r"^\s*(?:user\s+(?:rejected|denied|cancelled)|"
    r"(?:command|action|tool)\s+(?:was\s+)?(?:rejected|denied))\b",
    re.I,
)

_RE_VERIFY_CMD = re.compile(
    r"(?:^|(?:&&|\|\||[;|])\s*)"
    r"(?:[A-Za-z_][A-Za-z0-9_]*=\S*\s+)*"
    r"(?:(?:\S*/)?(?:uv\s+run\s+(?:--no-project\s+)?|npx\s+|pnpm\s+exec\s+|python3?\s+-m\s+))?"
    r"(?:"
    r"(?:\S*/)?(?:pytest|vitest|jest|ruff|eslint|flake8|mypy|pyright|tsc)\b"
    r"|(?:npm|pnpm|yarn)\s+(?:run\s+)?(?:test|lint|build|typecheck|check)\b"
    r"|(?:cargo|go|swift)\s+test\b"
    r"|nx\s+(?:test|lint|build|typecheck)\b"
    r"|make\s+(?:test|lint|build|check)\b"
    r"|(?:\./|\S*/)?build\.sh\b"
    r")",
    re.I,
)

_RE_FINDINGS_HEADER = re.compile(r"^##\s+Findings\s*$", re.M)
_RE_CLEAN_PASS = re.compile(
    r"(?:^\s*(?:\*\*)?LGTM(?:\*\*)?\b|\bNo false compromise detected\b)",
    re.I | re.M,
)
_RE_FINDING_ITEM = re.compile(
    r"^\s*(?:"
    r"(?:[-*]|\d+\.|#{2,4}(?:\s+\d+\.)?)\s*(?:\*\*|`)*\[(Blocker|Major|Minor)\](?:`|\*\*)*"
    r"|"
    r"(?:\*\*`?|`\*\*)\[(Blocker|Major|Minor)\]`?(?:[^*\n]*\*\*)?"
    r")",
    re.M | re.I,
)

_RE_USER_REQUEST = re.compile(r"<USER_REQUEST>(.*?)</USER_REQUEST>", re.S)
_RE_ADDITIONAL_METADATA = re.compile(r"<ADDITIONAL_METADATA>.*", re.S)

_RE_TURN_DEFECT = re.compile(
    r"\b(?:still failing|failing|failed|broken|broke|doesn['’]t work|"
    r"didn['’]t work|not working|forbidden error|error|exception|traceback|"
    r"crash|bug|regression|wrong output|not being applied|not seeing)\b",
    re.I,
)
_RE_TURN_REWORK = re.compile(
    r"\b(?:revert|undo|rollback|mis-?aligned|mistake|too bright|"
    r"doesn['’]t fit|needs to be improved|try again|don['’]t think it looks|"
    r"instead of|wrong file|redo)\b",
    re.I,
)
_RE_TURN_APPROVAL = re.compile(
    r"(?:\b(?:merge it|push branch|create (?:a )?(?:mr|pr)|make a (?:mr|pr)|"
    r"squash all commits|ship it|looks good|lgtm|proceed|go ahead|approved?|"
    r"yes,\s*make the updates)\b|(?:^|\s)/release\b)",
    re.I,
)
_RE_TURN_GATE = re.compile(
    r"(?:^|\s)/(?:code-review|blast-radius|plan|wave-exec|serial-exec|"
    r"compact|grill-me|review-board|verify)\b",
    re.I,
)

_RE_CALL_ID_ORDINAL = re.compile(r"_(\d+)$")


@dataclass(frozen=True)
class GoldfishVerdict:
    verdict: str
    blockers: int
    majors: int
    minors: int
    is_clean_pass: bool


def _extract_result_header(content: str) -> str:
    if not content:
        return ""
    match = _RE_OUTPUT_DELIMITER.search(content)
    return content[: match.start()] if match else content


def parse_command_exit_code(content: str) -> int | None:
    if not content:
        return None
    match = _RE_CMD_EXIT.search(_extract_result_header(content))
    if not match:
        return None
    return int(match.group(1))


def extract_background_task_id(content: str) -> str | None:
    if not content:
        return None
    match = _RE_BG_TASK_ID.search(_extract_result_header(content))
    return match.group(1) if match else None


def parse_background_task_completion(content: str) -> tuple[str, int | None] | None:
    if not content:
        return None
    match = _RE_BG_COMPLETION.search(content)
    if not match:
        return None
    task_id = match.group(1)
    exit_code = parse_command_exit_code(match.group(2))
    return (task_id, exit_code)


def is_user_rejected_result(content: str) -> bool:
    if not content or parse_command_exit_code(content) is not None:
        return False
    return bool(_RE_USER_REJECTED.search(content))


def is_verify_command(command_line: str | None) -> bool:
    if not command_line:
        return False
    stripped = command_line.strip()
    if not stripped:
        return False
    return bool(_RE_VERIFY_CMD.search(stripped))


def parse_tool_result_outcome(
    tool_name: str,
    content: str,
    step_exit_code: int | None = None,
    step_is_error: bool = False,
) -> tuple[int | None, int]:
    text = content or ""
    if tool_name in COMMAND_ACTION_TOOLS:
        header = _extract_result_header(text)
        exit_m = _RE_CMD_EXIT.search(header)
        bg_m = _RE_BG_TASK_ID.search(header)
        if bg_m is not None and (exit_m is None or bg_m.start() < exit_m.start()):
            return (None, 0)
        if exit_m is not None:
            code = int(exit_m.group(1))
            return (code, 1 if code != 0 else 0)
        if is_user_rejected_result(text):
            return (None, 1)
        if step_exit_code is not None and "command" in header.lower():
            return (step_exit_code, 1 if step_exit_code != 0 else 0)
        return (None, 0)

    is_err = (
        step_is_error
        or (step_exit_code is not None and step_exit_code != 0)
        or is_user_rejected_result(text)
    )
    return (step_exit_code, 1 if is_err else 0)


def extract_send_message_text(block_content: str) -> str | None:
    if not block_content:
        return None
    raw = block_content.strip()
    if raw.startswith("send_message\n"):
        raw = raw[len("send_message\n") :].strip()
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    msg = payload.get("Message")
    return msg if isinstance(msg, str) else None


def parse_goldfish_verdict(
    message_text: str,
    subagent_type: str = "",
) -> GoldfishVerdict:
    if not message_text or not message_text.strip():
        return GoldfishVerdict("aborted", 0, 0, 0, False)

    if "inventive-catalyst" not in (subagent_type or "").lower():
        matches = list(_RE_FINDINGS_HEADER.finditer(message_text))
        scope = message_text[matches[-1].end() :] if matches else message_text
    else:
        scope = message_text

    blockers = 0
    majors = 0
    minors = 0
    for match in _RE_FINDING_ITEM.finditer(scope):
        level = (match.group(1) or match.group(2) or "").lower()
        if level == "blocker":
            blockers += 1
        elif level == "major":
            majors += 1
        elif level == "minor":
            minors += 1

    clean_pass = bool(_RE_CLEAN_PASS.search(scope))
    if blockers > 0:
        return GoldfishVerdict("blocked", blockers, majors, minors, False)
    if majors > 0:
        return GoldfishVerdict("major_findings", blockers, majors, minors, False)
    if clean_pass:
        return GoldfishVerdict("pass", blockers, majors, minors, True)
    return GoldfishVerdict("minor_only", blockers, majors, minors, False)


def extract_user_request_text(raw_content: str) -> str:
    if not raw_content:
        return ""
    match = _RE_USER_REQUEST.search(raw_content)
    if match:
        return match.group(1).strip()
    return _RE_ADDITIONAL_METADATA.sub("", raw_content).strip()


def classify_user_turn(raw_content: str) -> str:
    text = extract_user_request_text(raw_content)
    if not text:
        return "neutral"
    if _RE_TURN_DEFECT.search(text):
        return "defect_report"
    if _RE_TURN_REWORK.search(text):
        return "rework_steering"
    if _RE_TURN_APPROVAL.search(text):
        return "approval"
    if text.startswith("/") or _RE_TURN_GATE.search(text):
        return "workflow_gate"
    return "neutral"


def is_brain_artifact_path(path: str | None) -> bool:
    if not path:
        return False
    normalized = path.replace("\\", "/").lower()
    return "/.gemini/antigravity/brain/" in normalized


def is_plan_exec_path(path: str | None) -> bool:
    if not path:
        return False
    normalized = path.replace("\\", "/").lower()
    if "/agy-plan-exec/" in normalized:
        return True
    basename = normalized.rsplit("/", 1)[-1]
    return basename in ("design_spec.md", "implementation_plan.md") or basename.endswith(
        ("-design_spec.md", "-implementation_plan.md")
    )


def classify_workflow_cohort(
    goldfish_runs: int,
    has_plan_artifact: bool,
    swarm_tools: int,
) -> str:
    if goldfish_runs > 0:
        return "goldfish"
    if has_plan_artifact:
        return "plan_only"
    if swarm_tools > 0:
        return "swarm_only"
    return "direct"


def classify_size_bucket(total_lines: int, repo_edits: int) -> str:
    if repo_edits <= 0:
        return "zero_edit"
    if total_lines < 300:
        return "small"
    if total_lines <= 2000:
        return "medium"
    return "large"


def _row_get(row: Mapping[str, Any] | sqlite3.Row, key: str, default: Any = None) -> Any:
    if isinstance(row, sqlite3.Row):
        return row[key] if key in row.keys() else default
    return row.get(key, default)


def _parse_call_id_ordinal(call_id: str | None) -> tuple[int, int]:
    if not call_id:
        return (1, 0)
    match = _RE_CALL_ID_ORDINAL.search(str(call_id))
    return (0, int(match.group(1))) if match else (1, 0)


def summarize_verify_outcomes(
    tool_execs: Sequence[Mapping[str, Any] | sqlite3.Row],
) -> tuple[int, int, int, int | None]:
    verify_rows: list[tuple[tuple[int, int, int, int, int], int | None, bool]] = []
    for list_idx, row in enumerate(tool_execs):
        if _row_get(row, "is_inherited", 0):
            continue
        if not _row_get(row, "is_verify_cmd", 0):
            continue
        step_index = int(_row_get(row, "step_index", 0) or 0)
        call_id = _row_get(row, "call_id")
        has_missing_ordinal, call_ordinal = _parse_call_id_ordinal(call_id)
        row_id = _row_get(row, "id")
        sort_key = (
            step_index,
            has_missing_ordinal,
            call_ordinal,
            int(row_id) if row_id is not None else list_idx,
            list_idx,
        )
        exit_code = _row_get(row, "exit_code")
        is_error = bool(_row_get(row, "is_error", 0))
        verify_rows.append((sort_key, exit_code, is_error))

    verify_rows.sort(key=lambda item: item[0])

    verify_cmds = len(verify_rows)
    verify_passes = 0
    verify_fails = 0
    first_verify_passed: int | None = None

    for _, exit_code, is_error in verify_rows:
        if exit_code == 0 and not is_error:
            verify_passes += 1
            if first_verify_passed is None:
                first_verify_passed = 1
        elif (exit_code is not None and exit_code != 0) or is_error:
            verify_fails += 1
            if first_verify_passed is None:
                first_verify_passed = 0

    return (verify_cmds, verify_passes, verify_fails, first_verify_passed)


__all__ = [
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
]
