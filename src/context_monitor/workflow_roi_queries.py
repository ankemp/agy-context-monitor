"""
Shared Workflow ROI & Resilience SQL Queries
--------------------------------------------
Provides parameterized, WAL-safe aggregation queries shared by both
``context_monitor.dashboard.api_routes`` and ``scripts/analytics_query.py``.
"""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Any
from zoneinfo import ZoneInfo

from context_monitor.db import has_column, has_table, non_inherited_sql
from context_monitor.tools import COMMAND_ACTION_TOOLS, EDIT_ACTION_TOOLS
from context_monitor.workflow_roi import (
    SIZE_BUCKETS,
    WORKFLOW_COHORTS,
    classify_size_bucket,
    classify_workflow_cohort,
    is_brain_artifact_path,
)

__all__ = [
    "query_workflow_roi_data",
    "query_workflow_roi_matrix",
    "query_command_resilience_summary",
    "query_session_workflow_enrichment",
]

_EDIT_TOOL_SET = frozenset(EDIT_ACTION_TOOLS)
_CMD_PLACEHOLDERS = ",".join("?" for _ in COMMAND_ACTION_TOOLS)
_EDIT_PLACEHOLDERS = ",".join("?" for _ in EDIT_ACTION_TOOLS)


def _resolve_tz(tz: str | tzinfo | None) -> tzinfo:
    if isinstance(tz, tzinfo):
        return tz
    if isinstance(tz, str) and tz.strip():
        try:
            return ZoneInfo(tz.strip())
        except Exception:
            pass
    return datetime.now().astimezone().tzinfo or timezone.utc


def _parse_utc_dt(value: Any) -> datetime | None:
    if not value:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    if " " in text and "T" not in text:
        text = text.replace(" ", "T", 1)
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _normalize_bucket(bucket: str | None) -> str:
    if isinstance(bucket, str):
        cand = bucket.strip().lower()
        if cand in SIZE_BUCKETS:
            return cand
    return "medium"


def _normalize_days(days: int | str | None) -> int | None:
    if days is None or isinstance(days, bool):
        return None
    if isinstance(days, str):
        s = days.strip().lower()
        if s in ("", "all", "none"):
            return None
        try:
            val = int(s)
        except ValueError:
            return 30
    else:
        val = int(days)
    if 1 <= val <= 3650:
        return val
    return 30


def _project_filter_clause(
    project: str | None, col: str = "project"
) -> tuple[str, tuple[Any, ...]]:
    if not project or project == "all":
        return ("", ())
    if project == "(unassigned)":
        return (f"({col} IS NULL OR {col} = '')", ())
    return (f"{col} = ?", (project,))


def _pct(num: float | int, den: float | int) -> float | None:
    if not den or den <= 0:
        return None
    return round(100.0 * float(num) / float(den), 1)


def _ratio(num: float | int, den: float | int, ndigits: int = 2) -> float | None:
    if not den or den <= 0:
        return None
    return round(float(num) / float(den), ndigits)


def _is_goldfish_subagent(subagent_type: str | None) -> bool:
    return bool(subagent_type and "goldfish" in subagent_type.lower())


def _normalize_repo_path(path: str | None) -> str:
    if not path:
        return ""
    return path.replace("\\", "/").strip().lower()


def query_command_resilience_summary(
    conn: sqlite3.Connection, project: str | None = None
) -> dict[str, Any]:
    """Return resolved command/verify pass rates and first-pass verify rate."""
    cur = conn.cursor()
    empty = {
        "cmd_total": 0,
        "cmd_failed": 0,
        "cmd_pass_rate": None,
        "verify_total": 0,
        "verify_passed": 0,
        "verify_failed": 0,
        "verify_pass_rate": None,
        "first_pass_verify_rate": None,
    }
    if not has_table(cur, "tool_executions"):
        return empty

    te_non_inh = non_inherited_sql(cur, "tool_executions", "te")
    proj_sql, proj_params = _project_filter_clause(project, col="c.project")
    has_verify_col = has_column(cur, "tool_executions", "is_verify_cmd")
    has_exit_col = has_column(cur, "tool_executions", "exit_code")
    has_err_col = has_column(cur, "tool_executions", "is_error")

    if not has_exit_col and not has_err_col:
        return empty

    exit_expr = "te.exit_code" if has_exit_col else "NULL"
    err_expr = "COALESCE(te.is_error, 0)" if has_err_col else "0"
    resolved_expr = f"({exit_expr} IS NOT NULL OR {err_expr} = 1)"
    failed_expr = f"(({exit_expr} IS NOT NULL AND {exit_expr} != 0) OR {err_expr} = 1)"

    if has_verify_col:
        verify_total_expr = (
            f"SUM(CASE WHEN COALESCE(te.is_verify_cmd, 0) = 1 AND {resolved_expr} THEN 1 ELSE 0 END)"
        )
        verify_failed_expr = (
            f"SUM(CASE WHEN COALESCE(te.is_verify_cmd, 0) = 1 AND {failed_expr} THEN 1 ELSE 0 END)"
        )
    else:
        verify_total_expr = "0"
        verify_failed_expr = "0"

    where_clauses = [f"te.tool_name IN ({_CMD_PLACEHOLDERS})"]
    params: list[Any] = list(COMMAND_ACTION_TOOLS)
    join_sql = ""
    if proj_sql:
        join_sql = "JOIN conversations c ON c.id = te.conversation_id"
        where_clauses.append(proj_sql)
        params.extend(proj_params)

    row = cur.execute(
        f"""
        SELECT
            SUM(CASE WHEN {resolved_expr} THEN 1 ELSE 0 END) AS cmd_total,
            SUM(CASE WHEN {failed_expr} THEN 1 ELSE 0 END) AS cmd_failed,
            {verify_total_expr} AS verify_total,
            {verify_failed_expr} AS verify_failed
        FROM tool_executions te
        {join_sql}
        WHERE {' AND '.join(where_clauses)}{te_non_inh}
        """,
        tuple(params),
    ).fetchone()

    cmd_total = int((row["cmd_total"] if row else 0) or 0)
    cmd_failed = int((row["cmd_failed"] if row else 0) or 0)
    verify_total = int((row["verify_total"] if row else 0) or 0)
    verify_failed = int((row["verify_failed"] if row else 0) or 0)
    verify_passed = max(0, verify_total - verify_failed)

    first_pass_verify_rate: float | None = None
    if has_table(cur, "workflow_metrics"):
        wm_where = ["wm.first_verify_passed IS NOT NULL"]
        wm_params: list[Any] = []
        wm_join = ""
        if proj_sql:
            wm_join = "JOIN conversations c ON c.id = wm.conversation_id"
            wm_where.append(proj_sql)
            wm_params.extend(proj_params)
        wm_row = cur.execute(
            f"""
            SELECT
                SUM(CASE WHEN wm.first_verify_passed = 1 THEN 1 ELSE 0 END) AS passed,
                COUNT(wm.first_verify_passed) AS total
            FROM workflow_metrics wm
            {wm_join}
            WHERE {' AND '.join(wm_where)}
            """,
            tuple(wm_params),
        ).fetchone()
        if wm_row:
            first_pass_verify_rate = _pct(wm_row["passed"] or 0, wm_row["total"] or 0)

    return {
        "cmd_total": cmd_total,
        "cmd_failed": cmd_failed,
        "cmd_pass_rate": _pct(cmd_total - cmd_failed, cmd_total),
        "verify_total": verify_total,
        "verify_passed": verify_passed,
        "verify_failed": verify_failed,
        "verify_pass_rate": _pct(verify_passed, verify_total),
        "first_pass_verify_rate": first_pass_verify_rate,
    }


def _empty_cohort_entry(cohort: str) -> dict[str, Any]:
    return {
        "cohort": cohort,
        "trees": 0,
        "avg_lines": 0.0,
        "avg_prompts": 0.0,
        "avg_pairing_min": 0.0,
        "pre_edit_pairing_min": 0.0,
        "post_edit_pairing_min": 0.0,
        "goldfish_runs_per_tree": 0.0,
        "agent_per_pairing": None,
        "tools_per_prompt": 0.0,
        "tool_err_pct": 0.0,
        "cmd_fail_pct": None,
        "verify_pass_rate": None,
        "first_pass_verify_rate": None,
        "edits_per_file": None,
        "cost_per_1k_lines": None,
        "overhead_cost_pct": 0.0,
        "overhead_time_pct": 0.0,
        "post_edit_approval_rate": None,
        "post_edit_defect_rate": None,
        "post_edit_rework_rate": None,
        "git_matched_trees": 0,
        "git_survival_7d_rate": None,
        "git_followup_fix_rate": None,
        "git_revert_rate": None,
    }


def _load_workflow_roi_trees(
    conn: sqlite3.Connection,
    tz: str | tzinfo | None = None,
    project: str | None = None,
    days: int | str | None = None,
) -> dict[str, Any]:
    cur = conn.cursor()
    eff_days = _normalize_days(days)
    target_tz = _resolve_tz(tz)

    has_wm = has_table(cur, "workflow_metrics")
    has_git = has_table(cur, "git_session_correlations")
    has_backfilled_metrics = bool(
        has_wm and cur.execute("SELECT 1 FROM workflow_metrics LIMIT 1").fetchone()
    )
    has_git_correlations = bool(
        has_git
        and cur.execute(
            "SELECT 1 FROM git_session_correlations WHERE COALESCE(matched_commits, 0) > 0 LIMIT 1"
        ).fetchone()
    )

    conv_rows = cur.execute(
        """
        SELECT
            id,
            COALESCE(NULLIF(root_id, ''), id) AS eff_root_id,
            parent_id,
            project,
            created_at,
            updated_at,
            COALESCE(user_prompts, 0) AS user_prompts,
            COALESCE(tool_calls_count, 0) AS tool_calls_count,
            COALESCE(failed_tool_calls, 0) AS failed_tool_calls,
            COALESCE(lines_written, 0) AS lines_written,
            COALESCE(lines_edited, 0) AS lines_edited,
            COALESCE(billed_cost, 0.0) AS billed_cost,
            COALESCE(active_agent_seconds, 0.0) AS active_agent_seconds,
            COALESCE(active_pairing_seconds, 0.0) AS active_pairing_seconds,
            subagent_type
        FROM conversations
        """
    ).fetchall()

    trees_raw: dict[str, list[sqlite3.Row]] = defaultdict(list)
    for row in conv_rows:
        trees_raw[row["eff_root_id"]].append(row)

    now_utc = datetime.now(timezone.utc)
    cutoff_utc = now_utc - timedelta(days=eff_days) if eff_days is not None else None

    selected_roots: dict[str, dict[str, Any]] = {}
    selected_conv_ids: list[str] = []

    for root_id, members in trees_raw.items():
        root_node = next((m for m in members if m["id"] == root_id), members[0])
        root_proj = root_node["project"]
        if project and project != "all":
            if project == "(unassigned)":
                if root_proj not in (None, ""):
                    continue
            elif root_proj != project:
                continue

        root_ts = root_node["created_at"] or root_node["updated_at"]
        root_dt = _parse_utc_dt(root_ts)
        if cutoff_utc is not None:
            if root_dt is None or root_dt < cutoff_utc:
                continue

        selected_roots[root_id] = {
            "root_dt": root_dt,
            "members": members,
            "lines": 0,
            "prompts": 0,
            "tools": 0,
            "failed_tools": 0,
            "cost": 0.0,
            "agent_s": 0.0,
            "pairing_s": 0.0,
            "gf_runs": 0,
            "gf_cost": 0.0,
            "gf_agent_s": 0.0,
            "gf_subagents": [],
            "pre_edit_pairing_s": 0.0,
            "post_edit_pairing_s": 0.0,
            "has_plan_artifact": False,
            "swarm_tools": 0,
            "post_edit_user_turns": 0,
            "post_edit_approvals": 0,
            "post_edit_defects": 0,
            "post_edit_reworks": 0,
            "verify_passes": 0,
            "verify_fails": 0,
            "first_verify_passed": None,
            "cmd_total": 0,
            "cmd_failed": 0,
            "repo_edits": 0,
            "repo_files": set(),
            "git": None,
        }
        entry = selected_roots[root_id]
        for m in members:
            selected_conv_ids.append(m["id"])
            entry["lines"] += int(m["lines_written"] or 0) + int(m["lines_edited"] or 0)
            entry["prompts"] += int(m["user_prompts"] or 0)
            entry["tools"] += int(m["tool_calls_count"] or 0)
            entry["failed_tools"] += int(m["failed_tool_calls"] or 0)
            c_cost = float(m["billed_cost"] or 0.0)
            c_agent = float(m["active_agent_seconds"] or 0.0)
            c_pair = float(m["active_pairing_seconds"] or 0.0)
            entry["cost"] += c_cost
            entry["agent_s"] += c_agent
            entry["pairing_s"] += c_pair
            if _is_goldfish_subagent(m["subagent_type"]):
                entry["gf_runs"] += 1
                entry["gf_cost"] += c_cost
                entry["gf_agent_s"] += c_agent
                entry["gf_subagents"].append(m)

    conv_to_root = {
        m["id"]: rid
        for rid, entry in selected_roots.items()
        for m in entry["members"]
    }

    wm_by_conv: dict[str, sqlite3.Row] = {}
    if has_wm and selected_conv_ids:
        for i in range(0, len(selected_conv_ids), 900):
            chunk = selected_conv_ids[i : i + 900]
            ph = ",".join("?" for _ in chunk)
            for r in cur.execute(
                f"SELECT * FROM workflow_metrics WHERE conversation_id IN ({ph})",
                tuple(chunk),
            ).fetchall():
                wm_by_conv[r["conversation_id"]] = r

    for rid, entry in selected_roots.items():
        members_sorted = sorted(
            entry["members"],
            key=lambda m: (
                m["created_at"] or m["updated_at"] or "",
                m["id"],
            ),
        )
        for m in members_sorted:
            wm = wm_by_conv.get(m["id"])
            if wm is None:
                continue
            entry["pre_edit_pairing_s"] += float(wm["pre_edit_pairing_seconds"] or 0.0)
            entry["post_edit_pairing_s"] += float(
                wm["post_edit_pairing_seconds"] or 0.0
            )
            if wm["has_plan_artifact"]:
                entry["has_plan_artifact"] = True
            entry["swarm_tools"] += int(wm["swarm_tool_calls"] or 0)
            entry["post_edit_user_turns"] += int(wm["post_edit_user_turns"] or 0)
            entry["post_edit_approvals"] += int(wm["post_edit_approvals"] or 0)
            entry["post_edit_defects"] += int(wm["post_edit_defects"] or 0)
            entry["post_edit_reworks"] += int(wm["post_edit_reworks"] or 0)
            entry["verify_passes"] += int(wm["verify_passes"] or 0)
            entry["verify_fails"] += int(wm["verify_fails"] or 0)
            if (
                entry["first_verify_passed"] is None
                and wm["first_verify_passed"] is not None
            ):
                entry["first_verify_passed"] = int(wm["first_verify_passed"])

    # Query tool_executions for repo_edits, distinct_repo_files, and resolved command counts
    if has_table(cur, "tool_executions") and selected_conv_ids:
        te_non_inh = non_inherited_sql(cur, "tool_executions")
        has_exit = has_column(cur, "tool_executions", "exit_code")
        has_err = has_column(cur, "tool_executions", "is_error")
        has_path = has_column(cur, "tool_executions", "target_path")
        exit_sel = "exit_code" if has_exit else "NULL AS exit_code"
        err_sel = "COALESCE(is_error, 0) AS is_error" if has_err else "0 AS is_error"
        path_sel = "target_path" if has_path else "NULL AS target_path"
        tool_filter = f"({_CMD_PLACEHOLDERS}, {_EDIT_PLACEHOLDERS})"
        tool_params = tuple(COMMAND_ACTION_TOOLS) + tuple(EDIT_ACTION_TOOLS)

        for i in range(0, len(selected_conv_ids), 900):
            chunk = selected_conv_ids[i : i + 900]
            ph = ",".join("?" for _ in chunk)
            rows = cur.execute(
                f"""
                SELECT conversation_id, tool_name, {path_sel}, {exit_sel}, {err_sel}
                FROM tool_executions
                WHERE conversation_id IN ({ph})
                  AND tool_name IN {tool_filter}{te_non_inh}
                """,
                tuple(chunk) + tool_params,
            ).fetchall()
            for r in rows:
                rid = conv_to_root.get(r["conversation_id"])
                if rid is None:
                    continue
                entry = selected_roots[rid]
                tname = r["tool_name"]
                if tname in _EDIT_TOOL_SET:
                    tpath = r["target_path"]
                    if not is_brain_artifact_path(tpath):
                        entry["repo_edits"] += 1
                        norm = _normalize_repo_path(tpath)
                        if norm:
                            entry["repo_files"].add(norm)
                elif tname in COMMAND_ACTION_TOOLS:
                    ec = r["exit_code"]
                    ie = bool(r["is_error"])
                    if ec is not None or ie:
                        entry["cmd_total"] += 1
                        if (ec is not None and ec != 0) or ie:
                            entry["cmd_failed"] += 1

    # Attach git_session_correlations
    if has_git and selected_roots:
        root_ids = list(selected_roots.keys())
        for i in range(0, len(root_ids), 900):
            chunk = root_ids[i : i + 900]
            ph = ",".join("?" for _ in chunk)
            for r in cur.execute(
                f"SELECT * FROM git_session_correlations WHERE root_id IN ({ph})",
                tuple(chunk),
            ).fetchall():
                if r["root_id"] in selected_roots:
                    selected_roots[r["root_id"]]["git"] = r

    return {
        "now_utc": now_utc,
        "target_tz": target_tz,
        "project": project if (project and project != "all") else None,
        "has_backfilled_metrics": has_backfilled_metrics,
        "has_git_correlations": has_git_correlations,
        "selected_roots": selected_roots,
        "wm_by_conv": wm_by_conv,
    }


def _aggregate_workflow_roi_trees(
    loaded: dict[str, Any],
    days: int | str | None = 30,
    bucket: str = "medium",
) -> dict[str, Any]:
    eff_bucket = _normalize_bucket(bucket)
    eff_days = _normalize_days(days)
    now_utc: datetime = loaded["now_utc"]
    cutoff_utc = now_utc - timedelta(days=eff_days) if eff_days is not None else None
    target_tz: tzinfo = loaded["target_tz"]
    selected_roots: dict[str, dict[str, Any]] = loaded["selected_roots"]
    wm_by_conv: dict[str, sqlite3.Row] = loaded["wm_by_conv"]

    # Classify cohort, bucket, and accumulate both bucket-filtered cohorts and all-tree summaries
    cohort_buckets: dict[str, list[dict[str, Any]]] = {c: [] for c in WORKFLOW_COHORTS}

    gf_trees = 0
    gf_total_runs = 0
    gf_cost_sum = 0.0
    gf_time_sum = 0.0
    gf_tree_total_cost = 0.0
    gf_tree_total_agent = 0.0
    pass_count = 0
    minor_only_count = 0
    major_count = 0
    blocked_count = 0
    aborted_count = 0
    total_blockers = 0
    total_majors = 0
    r1_eligible = 0
    r1_pass = 0

    weekly: dict[str, dict[str, Any]] = {}

    for entry in selected_roots.values():
        if cutoff_utc is not None:
            if entry["root_dt"] is None or entry["root_dt"] < cutoff_utc:
                continue

        size_bucket = classify_size_bucket(entry["lines"], entry["repo_edits"])
        cohort = classify_workflow_cohort(
            entry["gf_runs"], entry["has_plan_artifact"], entry["swarm_tools"]
        )

        # Weekly work mix spans ALL trees in (project, days)
        if entry["root_dt"] is not None:
            local_dt = entry["root_dt"].astimezone(target_tz)
            iso_year, iso_week, _ = local_dt.isocalendar()
            wk_key = f"{iso_year}-W{iso_week:02d}"
            w = weekly.setdefault(
                wk_key,
                {
                    "week": wk_key,
                    "zero_edit_trees": 0,
                    "exec_trees": 0,
                    "total_cost": 0.0,
                    "gf_cost": 0.0,
                    "gf_runs": 0,
                },
            )
            if size_bucket == "zero_edit":
                w["zero_edit_trees"] += 1
            else:
                w["exec_trees"] += 1
            w["total_cost"] += entry["cost"]
            w["gf_cost"] += entry["gf_cost"]
            w["gf_runs"] += entry["gf_runs"]

        # Goldfish summary spans ALL trees in (project, days)
        if entry["gf_runs"] > 0:
            gf_trees += 1
            gf_total_runs += entry["gf_runs"]
            gf_cost_sum += entry["gf_cost"]
            gf_time_sum += entry["gf_agent_s"]
            gf_tree_total_cost += entry["cost"]
            gf_tree_total_agent += entry["agent_s"]

            gf_subs_sorted = sorted(
                entry["gf_subagents"],
                key=lambda m: (m["created_at"] or m["updated_at"] or "", m["id"]),
            )
            first_non_aborted_verdict: str | None = None
            for sub in gf_subs_sorted:
                wm = wm_by_conv.get(sub["id"])
                if wm is None:
                    continue
                verdict = (wm["goldfish_verdict"] or "").strip().lower()
                total_blockers += int(wm["goldfish_blockers"] or 0)
                total_majors += int(wm["goldfish_majors"] or 0)
                if verdict == "pass":
                    pass_count += 1
                elif verdict == "minor_only":
                    minor_only_count += 1
                elif verdict == "major_findings":
                    major_count += 1
                elif verdict == "blocked":
                    blocked_count += 1
                elif verdict == "aborted":
                    aborted_count += 1
                if verdict and verdict != "aborted" and first_non_aborted_verdict is None:
                    first_non_aborted_verdict = verdict
            if first_non_aborted_verdict is not None:
                r1_eligible += 1
                if first_non_aborted_verdict == "pass":
                    r1_pass += 1

        # bucket="all" excludes zero_edit trees
        include_in_bucket = (
            size_bucket != "zero_edit"
            if eff_bucket == "all"
            else size_bucket == eff_bucket
        )
        if include_in_bucket:
            cohort_buckets[cohort].append(entry)

    cohorts_out: list[dict[str, Any]] = []
    for cohort in WORKFLOW_COHORTS:
        items = cohort_buckets[cohort]
        n = len(items)
        if n == 0:
            cohorts_out.append(_empty_cohort_entry(cohort))
            continue

        sum_lines = sum(x["lines"] for x in items)
        sum_prompts = sum(x["prompts"] for x in items)
        sum_tools = sum(x["tools"] for x in items)
        sum_failed_tools = sum(x["failed_tools"] for x in items)
        sum_cost = sum(x["cost"] for x in items)
        sum_agent_s = sum(x["agent_s"] for x in items)
        sum_pairing_s = sum(x["pairing_s"] for x in items)
        sum_pre_pair_s = sum(x["pre_edit_pairing_s"] for x in items)
        sum_post_pair_s = sum(x["post_edit_pairing_s"] for x in items)
        sum_gf_runs = sum(x["gf_runs"] for x in items)
        sum_gf_cost = sum(x["gf_cost"] for x in items)
        sum_gf_agent_s = sum(x["gf_agent_s"] for x in items)
        sum_cmd_total = sum(x["cmd_total"] for x in items)
        sum_cmd_failed = sum(x["cmd_failed"] for x in items)
        sum_verify_pass = sum(x["verify_passes"] for x in items)
        sum_verify_fail = sum(x["verify_fails"] for x in items)
        sum_repo_edits = sum(x["repo_edits"] for x in items)
        sum_distinct_files = sum(len(x["repo_files"]) for x in items)
        sum_turns = sum(x["post_edit_user_turns"] for x in items)
        sum_approvals = sum(x["post_edit_approvals"] for x in items)
        sum_defects = sum(x["post_edit_defects"] for x in items)
        sum_reworks = sum(x["post_edit_reworks"] for x in items)

        fpv_vals = [
            x["first_verify_passed"] for x in items if x["first_verify_passed"] is not None
        ]
        fpv_rate = (
            _pct(sum(1 for v in fpv_vals if v == 1), len(fpv_vals))
            if fpv_vals
            else None
        )

        git_items = [
            x["git"]
            for x in items
            if x["git"] is not None and int(x["git"]["matched_commits"] or 0) > 0
        ]
        git_matched = len(git_items)
        git_authored = sum(int(g["lines_authored_7d"] or 0) for g in git_items)
        git_survived = sum(int(g["lines_survived_7d"] or 0) for g in git_items)
        git_followup_trees = sum(
            1 for g in git_items if int(g["followup_fix_commits_48h"] or 0) > 0
        )
        git_revert_trees = sum(
            1 for g in git_items if int(g["revert_commits_48h"] or 0) > 0
        )

        cohorts_out.append(
            {
                "cohort": cohort,
                "trees": n,
                "avg_lines": round(sum_lines / n, 1),
                "avg_prompts": round(sum_prompts / n, 1),
                "avg_pairing_min": round(sum_pairing_s / 60.0 / n, 1),
                "pre_edit_pairing_min": round(sum_pre_pair_s / 60.0 / n, 1),
                "post_edit_pairing_min": round(sum_post_pair_s / 60.0 / n, 1),
                "goldfish_runs_per_tree": round(sum_gf_runs / max(1, n), 1),
                "agent_per_pairing": _ratio(sum_agent_s, sum_pairing_s, ndigits=2),
                "tools_per_prompt": round(sum_tools / max(1, sum_prompts), 1),
                "tool_err_pct": round(100.0 * sum_failed_tools / max(1, sum_tools), 1),
                "cmd_fail_pct": _pct(sum_cmd_failed, sum_cmd_total),
                "verify_pass_rate": _pct(
                    sum_verify_pass, sum_verify_pass + sum_verify_fail
                ),
                "first_pass_verify_rate": fpv_rate,
                "edits_per_file": _ratio(
                    sum_repo_edits, sum_distinct_files, ndigits=2
                ),
                "cost_per_1k_lines": (
                    round((sum_cost / sum_lines) * 1000.0, 2) if sum_lines > 0 else None
                ),
                "overhead_cost_pct": (
                    round(100.0 * sum_gf_cost / sum_cost, 1)
                    if cohort == "goldfish" and sum_cost > 0
                    else 0.0
                ),
                "overhead_time_pct": (
                    round(100.0 * sum_gf_agent_s / sum_agent_s, 1)
                    if cohort == "goldfish" and sum_agent_s > 0
                    else 0.0
                ),
                "post_edit_approval_rate": _pct(sum_approvals, sum_turns),
                "post_edit_defect_rate": _pct(sum_defects, sum_turns),
                "post_edit_rework_rate": _pct(sum_reworks, sum_turns),
                "git_matched_trees": git_matched,
                "git_survival_7d_rate": _pct(git_survived, git_authored),
                "git_followup_fix_rate": _pct(git_followup_trees, git_matched),
                "git_revert_rate": _pct(git_revert_trees, git_matched),
            }
        )

    scored_runs = pass_count + minor_only_count + major_count + blocked_count
    goldfish_summary = {
        "trees": gf_trees,
        "total_runs": gf_total_runs,
        "runs_per_tree": round(gf_total_runs / max(1, gf_trees), 1) if gf_trees else 0.0,
        "cost_share_pct": (
            round(100.0 * gf_cost_sum / gf_tree_total_cost, 1)
            if gf_tree_total_cost > 0
            else 0.0
        ),
        "time_share_pct": (
            round(100.0 * gf_time_sum / gf_tree_total_agent, 1)
            if gf_tree_total_agent > 0
            else 0.0
        ),
        "pass_count": pass_count,
        "minor_only_count": minor_only_count,
        "major_count": major_count,
        "blocked_count": blocked_count,
        "aborted_count": aborted_count,
        "round1_pass_rate": _pct(r1_pass, r1_eligible),
        "catch_rate": (
            _pct(blocked_count + major_count, scored_runs)
            if scored_runs > 0
            else None
        ),
        "total_blockers": total_blockers,
        "total_majors": total_majors,
    }

    work_mix_weekly = []
    for wk_key in sorted(weekly.keys()):
        w = weekly[wk_key]
        total_trees = w["zero_edit_trees"] + w["exec_trees"]
        work_mix_weekly.append(
            {
                "week": wk_key,
                "zero_edit_trees": w["zero_edit_trees"],
                "exec_trees": w["exec_trees"],
                "zero_edit_pct": (
                    round(100.0 * w["zero_edit_trees"] / total_trees, 1)
                    if total_trees > 0
                    else 0.0
                ),
                "goldfish_cost_pct": (
                    round(100.0 * w["gf_cost"] / w["total_cost"], 1)
                    if w["total_cost"] > 0
                    else 0.0
                ),
                "goldfish_runs": w["gf_runs"],
            }
        )

    return {
        "bucket": eff_bucket,
        "days": eff_days,
        "project": loaded["project"],
        "has_backfilled_metrics": loaded["has_backfilled_metrics"],
        "has_git_correlations": loaded["has_git_correlations"],
        "cohorts": cohorts_out,
        "goldfish_summary": goldfish_summary,
        "work_mix_weekly": work_mix_weekly,
    }


def query_workflow_roi_data(
    conn: sqlite3.Connection,
    tz: str | tzinfo | None = None,
    project: str | None = None,
    days: int | str | None = 30,
    bucket: str = "medium",
) -> dict[str, Any]:
    """Return size-bucketed workflow ROI cohorts, Goldfish summary, and weekly work mix."""
    loaded = _load_workflow_roi_trees(conn, tz=tz, project=project, days=days)
    return _aggregate_workflow_roi_trees(loaded, days=days, bucket=bucket)


def query_workflow_roi_matrix(
    conn: sqlite3.Connection,
    tz: str | tzinfo | None = None,
    project: str | None = None,
    days_list: tuple[str, ...] = ("30", "90", "all"),
    buckets: tuple[str, ...] = ("small", "medium", "large", "zero_edit", "all"),
) -> dict[str, dict[str, Any]]:
    """Load workflow ROI trees once and return aggregated payloads for all (days, bucket) keys."""
    norm_days = [_normalize_days(d) for d in days_list]
    max_days: int | None = None if any(d is None for d in norm_days) else max(norm_days)
    loaded = _load_workflow_roi_trees(conn, tz=tz, project=project, days=max_days)
    return {
        f"{d}:{b}": _aggregate_workflow_roi_trees(loaded, days=d, bucket=b)
        for d in days_list
        for b in buckets
    }


def query_session_workflow_enrichment(
    conn: sqlite3.Connection,
    root_id: str,
    swarm_nodes: list[dict[str, Any]],
) -> dict[str, Any]:
    """Return workflow cohort, Goldfish verdicts, edit-phase pairing, verify, steering, and git correlation for a session root tree."""
    cur = conn.cursor()
    conv_ids = [str(n["id"]) for n in swarm_nodes if n.get("id")]
    if not conv_ids and root_id:
        conv_ids = [root_id]

    total_cost = sum(float(n.get("billed_cost") or 0.0) for n in swarm_nodes)
    gf_nodes = [
        n for n in swarm_nodes if _is_goldfish_subagent(n.get("subagent_type"))
    ]
    gf_runs = len(gf_nodes)
    gf_cost = sum(float(n.get("billed_cost") or 0.0) for n in gf_nodes)
    gf_cost_pct = round(100.0 * gf_cost / total_cost, 1) if total_cost > 0 else 0.0

    has_plan_artifact = False
    swarm_tools = 0
    pre_edit_pairing_s = 0.0
    post_edit_pairing_s = 0.0
    verify_cmds = 0
    verify_passes = 0
    verify_fails = 0
    total_turns = 0
    approvals = 0
    defects = 0
    reworks = 0
    gates = 0
    wm_by_conv: dict[str, sqlite3.Row] = {}

    if has_table(cur, "workflow_metrics") and conv_ids:
        for i in range(0, len(conv_ids), 900):
            chunk = conv_ids[i : i + 900]
            ph = ",".join("?" for _ in chunk)
            for r in cur.execute(
                f"SELECT * FROM workflow_metrics WHERE conversation_id IN ({ph})",
                tuple(chunk),
            ).fetchall():
                wm_by_conv[r["conversation_id"]] = r
                if r["has_plan_artifact"]:
                    has_plan_artifact = True
                swarm_tools += int(r["swarm_tool_calls"] or 0)
                pre_edit_pairing_s += float(r["pre_edit_pairing_seconds"] or 0.0)
                post_edit_pairing_s += float(r["post_edit_pairing_seconds"] or 0.0)
                verify_cmds += int(r["verify_cmds"] or 0)
                verify_passes += int(r["verify_passes"] or 0)
                verify_fails += int(r["verify_fails"] or 0)
                total_turns += int(r["post_edit_user_turns"] or 0)
                approvals += int(r["post_edit_approvals"] or 0)
                defects += int(r["post_edit_defects"] or 0)
                reworks += int(r["post_edit_reworks"] or 0)
                gates += int(r["post_edit_gates"] or 0)

    goldfish_verdicts = []
    for n in gf_nodes:
        cid = str(n.get("id") or "")
        wm = wm_by_conv.get(cid)
        goldfish_verdicts.append(
            {
                "conversation_id": cid,
                "subagent_type": str(n.get("subagent_type") or ""),
                "verdict": str(wm["goldfish_verdict"] or "aborted") if wm else "aborted",
                "blockers": int(wm["goldfish_blockers"] or 0) if wm else 0,
                "majors": int(wm["goldfish_majors"] or 0) if wm else 0,
                "minors": int(wm["goldfish_minors"] or 0) if wm else 0,
            }
        )

    neutrals = max(0, total_turns - (approvals + defects + reworks + gates))
    cohort = classify_workflow_cohort(gf_runs, has_plan_artifact, swarm_tools)

    git_correlation: dict[str, Any] | None = None
    if root_id and has_table(cur, "git_session_correlations"):
        gr = cur.execute(
            "SELECT * FROM git_session_correlations WHERE root_id = ?",
            (root_id,),
        ).fetchone()
        if gr is not None:
            authored_7d = int(gr["lines_authored_7d"] or 0)
            survived_7d = int(gr["lines_survived_7d"] or 0)
            git_correlation = {
                "repo_root": str(gr["repo_root"] or ""),
                "matched_commits": int(gr["matched_commits"] or 0),
                "net_lines_added": int(gr["net_lines_added"] or 0),
                "net_lines_deleted": int(gr["net_lines_deleted"] or 0),
                "revert_commits_48h": int(gr["revert_commits_48h"] or 0),
                "followup_fix_commits_48h": int(gr["followup_fix_commits_48h"] or 0),
                "lines_authored_7d": authored_7d,
                "lines_survived_7d": survived_7d,
                "survival_7d_rate": _pct(survived_7d, authored_7d),
            }

    return {
        "workflow_cohort": cohort,
        "goldfish_runs": gf_runs,
        "goldfish_cost_pct": gf_cost_pct,
        "goldfish_verdicts": goldfish_verdicts,
        "pre_edit_pairing_seconds": round(pre_edit_pairing_s, 1),
        "post_edit_pairing_seconds": round(post_edit_pairing_s, 1),
        "verify_cmds": verify_cmds,
        "verify_passed": verify_passes,
        "verify_failed": verify_fails,
        "verify_resolved": verify_passes + verify_fails,
        "verify_pass_rate": _pct(verify_passes, verify_passes + verify_fails),
        "post_edit_steering": {
            "total_turns": total_turns,
            "approvals": approvals,
            "defects": defects,
            "reworks": reworks,
            "gates": gates,
            "neutrals": neutrals,
        },
        "git_correlation": git_correlation,
    }
