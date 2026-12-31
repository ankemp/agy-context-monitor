"""Local read-only git history correlation for workflow ROI outcomes."""

from __future__ import annotations

import collections
import posixpath
import re
import sqlite3
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from context_monitor.db import has_table, non_inherited_sql
from context_monitor.project import ProjectRegistry, load_project_registry
from context_monitor.tools import EDIT_ACTION_TOOLS
from context_monitor.workflow_roi import is_brain_artifact_path

__all__ = [
    "GitCommit",
    "resolve_project_git_root",
    "load_repo_commits",
    "correlate_project_git_history",
    "correlate_all_projects",
]

_COMMIT_MARKER = "__COMMIT__"
_RE_BRACE_RENAME = re.compile(r"\{([^{}]*?)\s*=>\s*([^{}]*?)\}")
_RE_REVERT = re.compile(r"^(?:revert\b|fixup!)", re.IGNORECASE)
_RE_FOLLOWUP_FIX = re.compile(r"^(?:fix(?:\([^)]*\))?:|\bfix\b)", re.IGNORECASE)

_COMMIT_WINDOW_GRACE = timedelta(hours=2)
_FOLLOWUP_WINDOW = timedelta(hours=48)
_SURVIVAL_WINDOW = timedelta(days=7)


@dataclass(frozen=True)
class GitCommit:
    """Parsed non-merge git commit with repo-relative per-file numstat counts."""

    sha: str
    committed_at_utc: datetime
    subject: str
    file_stats: dict[str, tuple[int, int]]


@dataclass
class _TreeState:
    root_id: str
    updated_ts: datetime | None = None
    first_edit_ts: datetime | None = None
    edited_files: set[str] = field(default_factory=set)
    matched_commits: list[GitCommit] = field(default_factory=list)


def _default_excluded_prefixes() -> tuple[str, ...]:
    return (
        str(Path.home() / ".gemini"),
        "/tmp",
        "/var",
        "/private",
    )


def _normalize_slash(path_str: str) -> str:
    return path_str.replace("\\", "/")


def _is_excluded_path(path_str: str, excluded_prefixes: tuple[str, ...]) -> bool:
    if not excluded_prefixes:
        return False
    norm = _normalize_slash(path_str).rstrip("/")
    for prefix in excluded_prefixes:
        p = _normalize_slash(prefix).rstrip("/")
        if not p:
            continue
        if norm == p or norm.startswith(p + "/"):
            return True
    return False


def _has_git_dir(path: Path) -> bool:
    try:
        return (path / ".git").exists()
    except OSError:
        return False


def _find_git_root(target_path: str) -> Path | None:
    if not target_path:
        return None
    p = Path(target_path)
    if not p.is_absolute():
        return None
    candidates = [p] + list(p.parents)
    for candidate in candidates:
        if _has_git_dir(candidate):
            return candidate
    return None


def _parse_iso_utc(raw: str | None) -> datetime | None:
    if not raw:
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _normalize_numstat_path(raw_path: str) -> str:
    path = raw_path.strip()
    if "{" in path and "=>" in path and "}" in path:
        path = _RE_BRACE_RENAME.sub(lambda m: m.group(2).strip(), path)
    elif " => " in path:
        path = path.rsplit(" => ", 1)[1].strip()
    path = _normalize_slash(path)
    path = re.sub(r"/+", "/", path)
    if path.startswith("./"):
        path = path[2:]
    return path.lstrip("/")


def _to_repo_relative(
    target_path: str,
    repo_root: Path,
    repo_root_resolved: Path,
) -> str | None:
    if (
        not target_path
        or not Path(target_path).is_absolute()
        or is_brain_artifact_path(target_path)
    ):
        return None
    norm_target = posixpath.normpath(_normalize_slash(target_path))
    norm_root = posixpath.normpath(_normalize_slash(str(repo_root))).rstrip("/")
    if norm_target.startswith(norm_root + "/"):
        rel = norm_target[len(norm_root) + 1 :]
        return re.sub(r"/+", "/", rel) if rel else None

    try:
        resolved_target = Path(target_path).resolve()
        rel_path = resolved_target.relative_to(repo_root_resolved)
    except (OSError, ValueError):
        return None
    rel = _normalize_slash(str(rel_path))
    return rel if rel and rel != "." else None


def resolve_project_git_root(
    conn: sqlite3.Connection,
    project: str,
    registry: ProjectRegistry | None = None,
    *,
    excluded_prefixes: tuple[str, ...] | None = None,
) -> Path | None:
    """Resolve the local git repository root for a project."""
    if not project:
        return None

    reg = registry if registry is not None else load_project_registry()
    folders = reg.git_folders.get(project)
    if folders is None and reg.active:
        canonical = reg.lookup_name(project)
        if canonical is not None:
            folders = reg.git_folders.get(canonical)
    if folders is None:
        proj_lower = project.lower()
        for key, val in reg.git_folders.items():
            if key.lower() == proj_lower:
                folders = val
                break
    for folder in folders or ():
        candidate = Path(folder)
        if _has_git_dir(candidate):
            return candidate

    prefixes = (
        _default_excluded_prefixes()
        if excluded_prefixes is None
        else excluded_prefixes
    )
    cur = conn.cursor()
    te_non_inh = non_inherited_sql(cur, "tool_executions", "te")

    if project == "(unassigned)":
        proj_clause = "(c.project IS NULL OR c.project = '')"
        params: tuple[str, ...] = ()
    else:
        proj_clause = "c.project = ?"
        params = (project,)

    rows = cur.execute(
        f"""
        SELECT te.target_path
        FROM tool_executions te
        JOIN conversations c ON c.id = te.conversation_id
        WHERE {proj_clause}
          AND te.target_path IS NOT NULL
          AND te.target_path != ''
          {te_non_inh}
        """,
        params,
    ).fetchall()

    counts: collections.Counter[Path] = collections.Counter()
    root_cache: dict[str, Path | None] = {}
    for row in rows:
        target = row[0]
        if not target or is_brain_artifact_path(target):
            continue
        target_path = Path(target)
        if not target_path.is_absolute():
            continue
        if _is_excluded_path(target, prefixes):
            continue
        parent_key = str(target_path.parent)
        if parent_key not in root_cache:
            root_cache[parent_key] = _find_git_root(parent_key)
        found = root_cache[parent_key]
        if found is not None and not _is_excluded_path(str(found), prefixes):
            counts[found] += 1

    if not counts:
        return None
    return min(counts.items(), key=lambda kv: (-kv[1], str(kv[0])))[0]


def load_repo_commits(
    repo_root: Path,
    *,
    since_iso: str | None = None,
    timeout_seconds: float = 15.0,
) -> list[GitCommit]:
    """Load non-merge commits and numstat file deltas via a single git log invocation."""
    if not _has_git_dir(repo_root):
        return []

    cmd = [
        "git",
        "-c",
        "core.quotepath=false",
        "-C",
        str(repo_root),
        "log",
        "--no-merges",
        f"--format={_COMMIT_MARKER}%x1f%H%x1f%cI%x1f%s",
        "--numstat",
    ]
    if since_iso:
        cmd.append(f"--since={since_iso}")

    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_seconds,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []

    if result.returncode != 0 or not result.stdout:
        return []

    commits: list[GitCommit] = []
    cur_sha: str | None = None
    cur_dt: datetime | None = None
    cur_subject = ""
    cur_stats: dict[str, tuple[int, int]] = {}

    def _flush() -> None:
        if cur_sha and cur_dt is not None:
            commits.append(
                GitCommit(
                    sha=cur_sha,
                    committed_at_utc=cur_dt,
                    subject=cur_subject,
                    file_stats=cur_stats,
                )
            )

    for line in result.stdout.split("\n"):
        if line.startswith(_COMMIT_MARKER + "\x1f"):
            _flush()
            parts = line.split("\x1f", 3)
            cur_sha = parts[1] if len(parts) > 1 else None
            cur_dt = _parse_iso_utc(parts[2]) if len(parts) > 2 else None
            cur_subject = parts[3] if len(parts) > 3 else ""
            cur_stats = {}
            continue

        if cur_sha is None or not line.strip():
            continue

        tab_parts = line.split("\t", 2)
        if len(tab_parts) != 3:
            continue
        added_raw, deleted_raw, path_raw = tab_parts
        rel_path = _normalize_numstat_path(path_raw)
        if not rel_path:
            continue
        try:
            added = 0 if added_raw == "-" else int(added_raw)
            deleted = 0 if deleted_raw == "-" else int(deleted_raw)
        except ValueError:
            continue
        if rel_path in cur_stats:
            prev_a, prev_d = cur_stats[rel_path]
            cur_stats[rel_path] = (prev_a + added, prev_d + deleted)
        else:
            cur_stats[rel_path] = (added, deleted)

    _flush()
    return commits


def _empty_summary() -> dict[str, int]:
    return {
        "projects_processed": 0,
        "roots_evaluated": 0,
        "roots_matched": 0,
        "matched_commits": 0,
    }


def correlate_project_git_history(
    conn: sqlite3.Connection,
    project: str,
    repo_root: Path | None = None,
    *,
    since_days: int = 90,
    registry: ProjectRegistry | None = None,
    now_utc: datetime | None = None,
) -> dict[str, int]:
    """Correlate a project's root execution trees with local git commit history."""
    summary = _empty_summary()
    summary["projects_processed"] = 1

    if not project or not has_table(conn, "git_session_correlations"):
        return summary

    resolved_root = (
        repo_root
        if repo_root is not None
        else resolve_project_git_root(conn, project, registry=registry)
    )
    if resolved_root is None or not _has_git_dir(resolved_root):
        return summary

    ref_now = (
        datetime.now(timezone.utc)
        if now_utc is None
        else (
            now_utc.replace(tzinfo=timezone.utc)
            if now_utc.tzinfo is None
            else now_utc.astimezone(timezone.utc)
        )
    )
    cutoff_utc = ref_now - timedelta(days=since_days)
    maturity_cutoff = ref_now - _SURVIVAL_WINDOW

    cur = conn.cursor()
    if project == "(unassigned)":
        proj_clause = "(project IS NULL OR project = '')"
        proj_params: tuple[str, ...] = ()
    else:
        proj_clause = "project = ?"
        proj_params = (project,)

    conv_rows = cur.execute(
        f"""
        SELECT id, COALESCE(NULLIF(root_id, ''), id) AS root_id, created_at, updated_at
        FROM conversations
        WHERE {proj_clause}
        """,
        proj_params,
    ).fetchall()

    if not conv_rows:
        return summary

    trees: dict[str, _TreeState] = {}
    conv_to_root: dict[str, str] = {}
    conv_fallback_ts: dict[str, datetime | None] = {}

    for row in conv_rows:
        cid = row[0]
        rid = row[1]
        c_dt = _parse_iso_utc(row[2])
        u_dt = _parse_iso_utc(row[3]) or c_dt
        conv_to_root[cid] = rid
        conv_fallback_ts[cid] = c_dt or u_dt
        tree = trees.setdefault(rid, _TreeState(root_id=rid))
        if u_dt is not None and (tree.updated_ts is None or u_dt > tree.updated_ts):
            tree.updated_ts = u_dt

    te_non_inh = non_inherited_sql(cur, "tool_executions", "te")
    edit_placeholders = ",".join("?" for _ in EDIT_ACTION_TOOLS)
    conv_proj_clause = (
        "(c.project IS NULL OR c.project = '')"
        if project == "(unassigned)"
        else "c.project = ?"
    )
    edit_rows = cur.execute(
        f"""
        SELECT te.conversation_id, te.target_path, s.created_at
        FROM tool_executions te
        JOIN conversations c ON c.id = te.conversation_id
        LEFT JOIN steps s
          ON s.conversation_id = te.conversation_id
         AND s.step_index = te.step_index
        WHERE {conv_proj_clause}
          AND te.tool_name IN ({edit_placeholders})
          AND te.target_path IS NOT NULL
          AND te.target_path != ''
          {te_non_inh}
        """,
        proj_params + EDIT_ACTION_TOOLS,
    ).fetchall()

    repo_root_resolved = resolved_root.resolve()
    for row in edit_rows:
        cid, target_path, step_created_at = row[0], row[1], row[2]
        rid = conv_to_root.get(cid)
        if rid is None:
            continue
        rel_path = _to_repo_relative(target_path, resolved_root, repo_root_resolved)
        if rel_path is None:
            continue
        tree = trees[rid]
        tree.edited_files.add(rel_path)
        edit_dt = _parse_iso_utc(step_created_at) or conv_fallback_ts.get(cid)
        if edit_dt is not None and (
            tree.first_edit_ts is None or edit_dt < tree.first_edit_ts
        ):
            tree.first_edit_ts = edit_dt

    active_trees = [
        t
        for t in trees.values()
        if t.edited_files
        and t.first_edit_ts is not None
        and t.updated_ts is not None
        and t.updated_ts >= cutoff_utc
    ]
    if not active_trees:
        return summary

    earliest_edit = min(t.first_edit_ts for t in active_trees if t.first_edit_ts)
    commits = load_repo_commits(
        resolved_root,
        since_iso=earliest_edit.isoformat(),
    )

    commits_by_file: dict[str, list[GitCommit]] = collections.defaultdict(list)
    for commit in commits:
        for rel_path in commit.file_stats:
            commits_by_file[rel_path].append(commit)

    for file_commits in commits_by_file.values():
        file_commits.sort(key=lambda c: c.committed_at_utc)

    for commit in commits:
        candidates: list[tuple[int, float, str, _TreeState]] = []
        for tree in active_trees:
            if tree.first_edit_ts is None or tree.updated_ts is None:
                continue
            if not (
                tree.first_edit_ts
                <= commit.committed_at_utc
                <= tree.updated_ts + _COMMIT_WINDOW_GRACE
            ):
                continue
            overlap_count = len(tree.edited_files.intersection(commit.file_stats))
            if overlap_count <= 0:
                continue
            candidates.append(
                (
                    -overlap_count,
                    -tree.first_edit_ts.timestamp(),
                    tree.root_id,
                    tree,
                )
            )
        if candidates:
            _, _, _, winner = min(candidates, key=lambda item: (item[0], item[1], item[2]))
            winner.matched_commits.append(commit)

    computed_at = ref_now.isoformat()
    repo_root_str = str(resolved_root)
    upsert_rows: list[tuple] = []

    for tree in active_trees:
        matched = tree.matched_commits
        matched_shas = {c.sha for c in matched}
        net_added = 0
        net_deleted = 0
        revert_48h = 0
        followup_fix_48h = 0
        lines_authored_7d = 0
        lines_survived_7d = 0
        seen_followup_shas: set[str] = set()

        for mc in matched:
            overlapping_files = tree.edited_files.intersection(mc.file_stats)
            for rel_path in overlapping_files:
                added, deleted = mc.file_stats[rel_path]
                net_added += added
                net_deleted += deleted

                if mc.committed_at_utc <= maturity_cutoff:
                    window_end = mc.committed_at_utc + _SURVIVAL_WINDOW
                    deleted_7d = 0
                    for sub in commits_by_file.get(rel_path, ()):
                        if sub.committed_at_utc <= mc.committed_at_utc:
                            continue
                        if sub.committed_at_utc > window_end:
                            break
                        deleted_7d += sub.file_stats[rel_path][1]
                    lines_authored_7d += added
                    lines_survived_7d += max(0, added - deleted_7d)

            followup_end = mc.committed_at_utc + _FOLLOWUP_WINDOW
            for rel_path in tree.edited_files:
                for sub in commits_by_file.get(rel_path, ()):
                    if sub.committed_at_utc <= mc.committed_at_utc:
                        continue
                    if sub.committed_at_utc > followup_end:
                        break
                    if sub.sha in matched_shas or sub.sha in seen_followup_shas:
                        continue
                    seen_followup_shas.add(sub.sha)
                    if _RE_REVERT.search(sub.subject):
                        revert_48h += 1
                    elif _RE_FOLLOWUP_FIX.search(sub.subject):
                        followup_fix_48h += 1

        summary["roots_evaluated"] += 1
        if matched:
            summary["roots_matched"] += 1
            summary["matched_commits"] += len(matched)

        upsert_rows.append(
            (
                tree.root_id,
                project,
                repo_root_str,
                len(matched),
                net_added,
                net_deleted,
                revert_48h,
                followup_fix_48h,
                lines_authored_7d,
                lines_survived_7d,
                computed_at,
            )
        )

    if upsert_rows:
        conn.executemany(
            """
            INSERT OR REPLACE INTO git_session_correlations (
                root_id,
                project,
                repo_root,
                matched_commits,
                net_lines_added,
                net_lines_deleted,
                revert_commits_48h,
                followup_fix_commits_48h,
                lines_authored_7d,
                lines_survived_7d,
                computed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            upsert_rows,
        )
        conn.commit()

    return summary


def correlate_all_projects(
    conn: sqlite3.Connection,
    *,
    since_days: int = 90,
    project: str | None = None,
    registry: ProjectRegistry | None = None,
    now_utc: datetime | None = None,
) -> dict[str, int]:
    """Correlate git history for a single project or all known projects."""
    if project:
        return correlate_project_git_history(
            conn,
            project,
            since_days=since_days,
            registry=registry,
            now_utc=now_utc,
        )

    totals = _empty_summary()
    if not has_table(conn, "git_session_correlations"):
        return totals

    rows = conn.execute(
        """
        SELECT DISTINCT project
        FROM conversations
        WHERE project IS NOT NULL AND project != ''
        ORDER BY project
        """
    ).fetchall()

    reg = registry if registry is not None else load_project_registry()
    for row in rows:
        proj_stats = correlate_project_git_history(
            conn,
            row[0],
            since_days=since_days,
            registry=reg,
            now_utc=now_utc,
        )
        for key in totals:
            totals[key] += proj_stats[key]

    return totals
