"""Unified Project Extraction, Normalization, and DB Backfill Module.

Handles loading the strict ~/.gemini/config/projects registry, extracting project
names from Antigravity worktrees, workspace paths, <user_information> blocks, and
tool arguments, as well as bidirectionally propagating projects across subagent
swarms and backfilling historical database records.
"""

from __future__ import annotations

import collections
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import sqlite3
import threading
from typing import Any
from urllib.parse import unquote

__all__ = [
    "ProjectRegistry",
    "ProjectTracker",
    "load_project_registry",
    "resolve_project_name",
    "normalize_project_name",
    "extract_project_from_text",
    "extract_project_from_tool_args",
    "backfill_db_projects",
]

# Pre-compiled regex patterns for project extraction
_USER_INFO_BLOCK_RE = re.compile(
    r"<user_information>(.*?)(?:</user_information>|$)",
    re.DOTALL,
)

_USER_INFO_ARROW_RE = re.compile(
    r"(?:/Users/[^\s]+)\s*->\s*[^\s]+/([^\s/\"\'<>`(),;:?&#=]+)"
)

_USER_INFO_WORKSPACE_RE = re.compile(
    r"(?:Active Workspaces:\s*(?:\n|\r\n)\s*-\s*|Command Working Directory:\s*)([^\r\n]+)"
)

_WORKTREE_PATH_RE = re.compile(
    r"[/\\]+\.gemini[/\\]+antigravity[/\\]+worktrees[/\\]+([^/\\\"'\s<>`(),;:?&#=]+)"
)

_WORKSPACE_PATH_RE = re.compile(
    r"(?:(?:file://)?(?:~|[A-Za-z]:[/\\]Users[/\\][^/\\\"'\s<>`]+|[A-Za-z]:|/Users/[^/\\\"'\s<>`]+|/home/[^/\\\"'\s<>`]+|/[a-zA-Z0-9_.-]+)?[/\\]+)[Ww]orkspaces?[/\\]+([^/\\\"'\s<>`(),;:?&#=]+)"
)

_WORKSPACE_REL_PATH_RE = re.compile(r"/workspaces?/(.+)$")

_GENERIC_ROOT_PATHS = re.compile(
    r"^(?:/Users/[^/]+|/home/[^/]+|~|[A-Za-z]:[/\\]Users[/\\][^/\\]+|/tmp|/var/tmp|/)$"
)

_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)

_DOTTED_SYMBOL_RE = re.compile(r"^workspaces?\.[A-Za-z_]", re.IGNORECASE)

_TRUNCATED_AFTER_RE = re.compile(
    r"[^\S\r\n]*(?:\r?\n[^\S\r\n]*<truncated\b|<truncated\b)"
)

_LEADING_PUNCT_STRIP_CHARS = " \"'`,;:()[]{}<>\\/"
_TRAILING_PUNCT_STRIP_CHARS = " \"'`.,;:()[]{}<>\\/"

_INVALID_PROJECT_EXTENSIONS = (
    ".md", ".json", ".ts", ".js", ".py", ".txt", ".yaml", ".yml",
    ".html", ".toml", ".lock", ".sh", ".rs", ".go"
)
_INVALID_PROJECT_NAMES = {
    "tmp", "temp", "project", "workspace", "workspaces", "worktree", "worktrees",
    "n", "src", "dist", "build", "node_modules", "vendor", "outside of project",
}

_REGISTRY_CACHE_LOCK = threading.Lock()
_REGISTRY_CACHE: dict[str, tuple[tuple[tuple[str, int, int], ...], ProjectRegistry]] = {}


def _normalize_fs_path(path_str: str) -> str:
    """Normalizes a filesystem path or file:// URI into a clean slash path."""
    p = str(path_str).strip().strip("\"'`")
    if not p:
        return ""
    is_file_uri = p.lower().startswith("file://")
    if is_file_uri:
        if p.lower().startswith("file://localhost/"):
            p = "/" + p[len("file://localhost/") :]
        else:
            p = p[7:]
        p = p.split("?", 1)[0].split("#", 1)[0]
        p = unquote(p)
    p = p.replace("\\", "/")
    p = re.sub(r"^/([A-Za-z]:/)", r"\1", p)
    p = re.sub(r"/+", "/", p)
    if len(p) > 1 and not re.match(r"^[A-Za-z]:/$", p):
        p = p.rstrip("/")
    return p


@dataclass
class ProjectRegistry:
    """Strict project allowlist and path index built from Antigravity project configs."""

    active: bool
    projects: tuple[str, ...]
    name_map: dict[str, str]
    path_map: dict[str, str]
    folder_name_map: dict[str, str]
    rel_path_map: dict[str, str]
    git_folders: dict[str, tuple[str, ...]] = field(default_factory=dict)
    _sorted_path_items: tuple[tuple[str, str], ...] = field(
        init=False, repr=False, compare=False
    )
    _sorted_rel_items: tuple[tuple[str, str], ...] = field(
        init=False, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        self._sorted_path_items = tuple(
            sorted(self.path_map.items(), key=lambda kv: len(kv[0]), reverse=True)
        )
        self._sorted_rel_items = tuple(
            sorted(self.rel_path_map.items(), key=lambda kv: len(kv[0]), reverse=True)
        )

    def match_path(self, path_str: str) -> str | None:
        """Matches a filesystem path or URI against configured resource/environment paths."""
        if not self.active or not path_str:
            return None

        norm = _normalize_fs_path(path_str)
        if not norm:
            return None
        norm_lower = norm.lower()

        for cfg_path, canonical in self._sorted_path_items:
            if norm_lower == cfg_path or norm_lower.startswith(cfg_path + "/"):
                return canonical

        m = _WORKSPACE_REL_PATH_RE.search(norm_lower)
        if m:
            rel = m.group(1).strip("/")
            for cfg_rel, canonical in self._sorted_rel_items:
                if rel == cfg_rel or rel.startswith(cfg_rel + "/"):
                    return canonical

        return None

    def match_in_text(self, text: str) -> str | None:
        """Matches the longest configured resource/environment path occurring in `text`."""
        if not self.active or not text or not self._sorted_path_items:
            return None

        text_norm_lower = text.replace("\\", "/").lower()
        for cfg_path, canonical in self._sorted_path_items:
            start = 0
            while True:
                idx = text_norm_lower.find(cfg_path, start)
                if idx == -1:
                    break
                end = idx + len(cfg_path)
                left_ok = (
                    idx == 0
                    or text_norm_lower[idx - 1] in " \t\r\n\"'`([<=:,;"
                    or (idx >= 7 and text_norm_lower[idx - 7 : idx] == "file://")
                )
                right_ok = (
                    end == len(text_norm_lower)
                    or text_norm_lower[end] in "/ \t\r\n\"'`)]}>.,;:?&#"
                )
                if left_ok and right_ok and not _is_truncated_at(text, end):
                    return canonical
                start = idx + 1

        return None

    def lookup_name(self, normalized: str) -> str | None:
        """Resolves a normalized project, folder, or relative workspace name against the registry."""
        if not self.active or not normalized:
            return None

        lower_norm = normalized.lower()
        if lower_norm in self.name_map:
            return self.name_map[lower_norm]
        if lower_norm in self.folder_name_map:
            return self.folder_name_map[lower_norm]
        if lower_norm in self.rel_path_map:
            return self.rel_path_map[lower_norm]

        return None


def _inactive_registry() -> ProjectRegistry:
    return ProjectRegistry(
        active=False,
        projects=(),
        name_map={},
        path_map={},
        folder_name_map={},
        rel_path_map={},
    )


def _extract_resource_uris(data: dict[str, Any]) -> tuple[list[str], list[str]]:
    """Extracts (project_resource_uris, environment_uris) from a project config dict."""
    resource_uris: list[str] = []
    env_uris: list[str] = []

    pr = data.get("projectResources")
    if isinstance(pr, dict):
        resources = pr.get("resources")
        if isinstance(resources, list):
            for res in resources:
                if not isinstance(res, dict):
                    continue
                uri = None
                if isinstance(res.get("gitFolder"), dict):
                    uri = res["gitFolder"].get("folderUri")
                elif isinstance(res.get("folder"), dict):
                    uri = res["folder"].get("folderUri")
                if not uri:
                    uri = res.get("folderUri")
                if isinstance(uri, str) and uri.strip():
                    resource_uris.append(uri.strip())

    envs = data.get("environments")
    if isinstance(envs, dict):
        env_list = envs.get("environments")
        if isinstance(env_list, list):
            for env in env_list:
                if not isinstance(env, dict):
                    continue
                res_obj = env.get("resources")
                if isinstance(res_obj, dict):
                    res_list = res_obj.get("resources")
                    if isinstance(res_list, list):
                        for res in res_list:
                            if not isinstance(res, dict):
                                continue
                            uri = res.get("folderUri")
                            if not uri and isinstance(res.get("gitFolder"), dict):
                                uri = res["gitFolder"].get("folderUri")
                            if isinstance(uri, str) and uri.strip():
                                env_uris.append(uri.strip())

    return resource_uris, env_uris


def _extract_git_folder_uris(data: dict[str, Any]) -> list[str]:
    """Extracts folderUri strings strictly from gitFolder entries in project/env resources."""
    git_uris: list[str] = []

    pr = data.get("projectResources")
    if isinstance(pr, dict):
        resources = pr.get("resources")
        if isinstance(resources, list):
            for res in resources:
                if not isinstance(res, dict):
                    continue
                gf = res.get("gitFolder")
                if isinstance(gf, dict):
                    uri = gf.get("folderUri")
                    if isinstance(uri, str) and uri.strip():
                        git_uris.append(uri.strip())

    envs = data.get("environments")
    if isinstance(envs, dict):
        env_list = envs.get("environments")
        if isinstance(env_list, list):
            for env in env_list:
                if not isinstance(env, dict):
                    continue
                res_obj = env.get("resources")
                if isinstance(res_obj, dict):
                    res_list = res_obj.get("resources")
                    if isinstance(res_list, list):
                        for res in res_list:
                            if not isinstance(res, dict):
                                continue
                            gf = res.get("gitFolder")
                            if isinstance(gf, dict):
                                uri = gf.get("folderUri")
                                if isinstance(uri, str) and uri.strip():
                                    git_uris.append(uri.strip())

    return git_uris


def load_project_registry(projects_dir: Path | str | None = None) -> ProjectRegistry:
    """Loads and caches the configured project allowlist from ~/.gemini/config/projects.

    Respects the AGY_PROJECTS_DIR environment variable when `projects_dir` is None.
    Returns an inactive ProjectRegistry when the directory does not exist.
    """
    if projects_dir is not None:
        target_dir = Path(projects_dir).expanduser()
    else:
        env_dir = os.environ.get("AGY_PROJECTS_DIR", "").strip()
        if env_dir:
            target_dir = Path(env_dir).expanduser()
        else:
            target_dir = Path.home() / ".gemini" / "config" / "projects"

    if not target_dir.is_dir():
        return _inactive_registry()

    entries: list[tuple[Path, int, int]] = []
    try:
        candidates = sorted(target_dir.iterdir(), key=lambda p: p.name)
    except OSError:
        return _inactive_registry()

    for entry in candidates:
        if not entry.name.endswith(".json") or entry.name == "outside-of-project.json":
            continue
        try:
            if not entry.is_file():
                continue
            st = entry.stat()
        except OSError:
            continue
        entries.append((entry, st.st_mtime_ns, st.st_size))

    signature = tuple((p.name, mtime_ns, size) for p, mtime_ns, size in entries)
    cache_key = str(target_dir)

    with _REGISTRY_CACHE_LOCK:
        cached = _REGISTRY_CACHE.get(cache_key)
        if cached is not None and cached[0] == signature:
            return cached[1]

    canonical_names: set[str] = set()
    name_map: dict[str, str] = {}
    path_map: dict[str, str] = {}
    folder_name_map: dict[str, str] = {}
    rel_path_map: dict[str, str] = {}
    git_folders_acc: dict[str, list[str]] = {}
    ambiguous_folders: set[str] = set()

    for entry, _, _ in entries:
        try:
            data = json.loads(entry.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, ValueError):
            continue

        if not isinstance(data, dict):
            continue
        if data.get("id") == "outside-of-project":
            continue
        if data.get("sidecar"):
            continue

        raw_name = data.get("name")
        if not isinstance(raw_name, str):
            continue
        canonical = raw_name.strip()
        if not canonical or canonical.lower() in _INVALID_PROJECT_NAMES:
            continue

        canonical_names.add(canonical)
        name_map[canonical.lower()] = canonical

        resource_uris, env_uris = _extract_resource_uris(data)

        for uri in resource_uris:
            norm_path = _normalize_fs_path(uri)
            if not norm_path:
                continue
            norm_lower = norm_path.lower()
            path_map[norm_lower] = canonical

            folder_name = norm_lower.rsplit("/", 1)[-1]
            if (
                folder_name
                and not folder_name.startswith(".")
                and not _UUID_RE.match(folder_name)
                and folder_name not in _INVALID_PROJECT_NAMES
            ):
                if folder_name not in ambiguous_folders:
                    if (
                        folder_name in folder_name_map
                        and folder_name_map[folder_name] != canonical
                    ):
                        del folder_name_map[folder_name]
                        ambiguous_folders.add(folder_name)
                    else:
                        folder_name_map[folder_name] = canonical

            m_rel = _WORKSPACE_REL_PATH_RE.search(norm_lower)
            if m_rel:
                rel = m_rel.group(1).strip("/")
                if rel:
                    rel_path_map[rel] = canonical

        for uri in env_uris:
            norm_path = _normalize_fs_path(uri)
            if norm_path:
                path_map[norm_path.lower()] = canonical

        for uri in _extract_git_folder_uris(data):
            norm_path = _normalize_fs_path(uri)
            if not norm_path:
                continue
            bucket = git_folders_acc.setdefault(canonical, [])
            if norm_path not in bucket:
                bucket.append(norm_path)

    reg = ProjectRegistry(
        active=True,
        projects=tuple(sorted(canonical_names, key=lambda s: (s.lower(), s))),
        name_map=name_map,
        path_map=path_map,
        folder_name_map=folder_name_map,
        rel_path_map=rel_path_map,
        git_folders={k: tuple(v) for k, v in git_folders_acc.items()},
    )

    with _REGISTRY_CACHE_LOCK:
        _REGISTRY_CACHE[cache_key] = (signature, reg)

    return reg


def normalize_project_name(raw: str | None) -> str | None:
    """Normalizes a raw project name string.

    Strips surrounding whitespace, quotes, backticks, escaped quotes, and trailing
    punctuation (periods, commas, parens, brackets, colons).
    Returns None if the resulting string is empty, starts with '.', is a UUID or
    dotted symbol, contains query delimiters, matches '(unassigned)', is a single
    character, or has a file extension.
    """
    if raw is None:
        return None

    val = str(raw).strip()
    if not val:
        return None

    # Strip surrounding quotes, backticks, escaped slashes
    val = re.sub(r"^(?:[\"\'`\\]+)", "", val)
    val = re.sub(r"(?:[\"\'`\\]+)$", "", val)

    # Strip leading non-dot punctuation first so hidden dotfiles like '.gemini' fail cleanly
    val = val.lstrip(_LEADING_PUNCT_STRIP_CHARS)
    if not val or val.startswith("."):
        return None

    # Strip trailing punctuation characters (including periods)
    val = val.rstrip(_TRAILING_PUNCT_STRIP_CHARS)

    if not val or val.lower() in ("(unassigned)", "unassigned"):
        return None

    # Reject URL query/fragment characters
    if any(ch in val for ch in ("?", "&", "=")):
        return None

    # Reject UUIDs and dotted API/symbol tokens (e.g. workspaces.CreateForkedWorkspaces)
    if _UUID_RE.match(val) or _DOTTED_SYMBOL_RE.match(val):
        return None

    # Must contain at least one alphanumeric character
    if not re.search(r"[A-Za-z0-9]", val):
        return None

    # Reject single-character names or generic invalid tokens
    lower_val = val.lower()
    if len(val) <= 1 or lower_val in _INVALID_PROJECT_NAMES:
        return None

    # Reject file paths or file names with extensions
    if any(lower_val.endswith(ext) for ext in _INVALID_PROJECT_EXTENSIONS):
        return None

    return val


def resolve_project_name(
    raw: str | None, *, registry: ProjectRegistry | None = None
) -> str | None:
    """Normalizes `raw` and resolves it against `registry` when active."""
    if raw is None:
        return None

    reg = registry if registry is not None else load_project_registry()

    if reg.active and isinstance(raw, str) and ("/" in raw or "\\" in raw):
        matched = reg.match_path(raw)
        if matched:
            return matched

    norm = normalize_project_name(raw)
    if norm is None:
        return None

    if not reg.active:
        return norm

    return reg.lookup_name(norm)


def _is_truncated_at(text: str, end_idx: int) -> bool:
    """Returns True if `end_idx` is immediately followed by a `<truncated` marker."""
    return _TRUNCATED_AFTER_RE.match(text, end_idx) is not None


def _iter_user_info_paths(block: str) -> list[str]:
    """Extracts candidate paths from Active Workspaces bullets and Command Working Directory."""
    paths: list[str] = []
    in_active_ws = False
    for line in block.splitlines():
        m_aw = re.match(r"^\s*Active Workspaces:\s*(.*)$", line, re.IGNORECASE)
        if m_aw:
            in_active_ws = True
            rest = m_aw.group(1).strip()
            if rest and not rest.startswith("-"):
                paths.append(rest)
            continue

        if in_active_ws:
            m_bullet = re.match(r"^\s*-\s+(.+)$", line)
            if m_bullet:
                paths.append(m_bullet.group(1).strip())
                continue
            if not line.strip():
                continue
            in_active_ws = False

        m_cwd = re.match(r"^\s*Command Working Directory:\s*(.+)$", line, re.IGNORECASE)
        if m_cwd:
            paths.append(m_cwd.group(1).strip())

    # Preserve fallback for any regex-only edge cases
    if not paths:
        for m in _USER_INFO_WORKSPACE_RE.finditer(block):
            paths.append(m.group(1).strip())

    return paths


def extract_project_from_text(
    text: str | None, *, registry: ProjectRegistry | None = None
) -> str | None:
    """Extracts, normalizes, and resolves a project name from text content.

    Matches:
    1. <user_information> blocks (arrow syntax, Active Workspaces, Command Working Directory)
    2. Longest configured resource/environment paths in `registry.path_map` (when active)
    3. Antigravity worktrees: .../.gemini/antigravity/worktrees/<project>/...
    4. Workspace paths (case-insensitive): .../[Ww]orkspaces?/<project>/...
    """
    if not text:
        return None

    s = str(text)
    reg = registry if registry is not None else load_project_registry()

    # 1. <user_information> blocks
    if "<user_information>" in s:
        for block_match in _USER_INFO_BLOCK_RE.finditer(s):
            block = block_match.group(1)

            for m in _USER_INFO_ARROW_RE.finditer(block):
                if _is_truncated_at(block, m.end()):
                    continue
                proj = resolve_project_name(m.group(1), registry=reg)
                if proj:
                    return proj

            for raw_path in _iter_user_info_paths(block):
                clean_path = raw_path.strip().strip("\"'`").rstrip("/\\")
                if not clean_path or _GENERIC_ROOT_PATHS.match(clean_path):
                    continue

                if reg.active:
                    matched = reg.match_path(clean_path)
                    if matched:
                        return matched

                for m_sub in _WORKTREE_PATH_RE.finditer(clean_path):
                    proj = resolve_project_name(m_sub.group(1), registry=reg)
                    if proj:
                        return proj

                for m_sub in _WORKSPACE_PATH_RE.finditer(clean_path):
                    proj = resolve_project_name(m_sub.group(1), registry=reg)
                    if proj:
                        return proj

                base = clean_path.replace("\\", "/").rsplit("/", 1)[-1]
                proj = resolve_project_name(base, registry=reg)
                if proj:
                    return proj

    # 2. Longest-matching configured resource path in registry.path_map
    matched = reg.match_in_text(s)
    if matched:
        return matched

    # 3. Antigravity worktrees
    for m in _WORKTREE_PATH_RE.finditer(s):
        if _is_truncated_at(s, m.end()):
            continue
        proj = resolve_project_name(m.group(1), registry=reg)
        if proj:
            return proj

    # 4. Workspace paths
    for m in _WORKSPACE_PATH_RE.finditer(s):
        if _is_truncated_at(s, m.end()):
            continue
        if reg.active:
            tail_m = re.match(r"[^\s\"'<>`(),;?&#]+", s[m.start():])
            if tail_m:
                matched = reg.match_path(tail_m.group(0))
                if matched:
                    return matched
        proj = resolve_project_name(m.group(1), registry=reg)
        if proj:
            return proj

    return None


def extract_project_from_tool_args(
    tc_args: Any, *, registry: ProjectRegistry | None = None
) -> str | None:
    """Extracts project name from tool call arguments dict or string."""
    if not tc_args:
        return None

    reg = registry if registry is not None else load_project_registry()

    if isinstance(tc_args, dict):
        # Priority check on standard path keys
        for key in (
            "Path",
            "path",
            "TargetFile",
            "target_file",
            "AbsolutePath",
            "SearchPath",
            "DirectoryPath",
            "SearchDirectory",
            "search_directory",
            "TargetDirectory",
            "target_directory",
            "Cwd",
            "cwd",
            "CommandLine",
            "command_line",
        ):
            val = tc_args.get(key)
            if val:
                proj = extract_project_from_text(str(val), registry=reg)
                if proj:
                    return proj

        # Fallback to stringifying the entire dictionary
        try:
            return extract_project_from_text(json.dumps(tc_args), registry=reg)
        except Exception:
            return extract_project_from_text(str(tc_args), registry=reg)

    elif isinstance(tc_args, str):
        return extract_project_from_text(tc_args, registry=reg)

    return None


class ProjectTracker:
    """Tracks tiered project candidates across conversation steps and tool calls."""

    def __init__(self, registry: ProjectRegistry | None = None) -> None:
        self.registry = registry if registry is not None else load_project_registry()
        self._user_info_project: str | None = None
        self._primary_project: str | None = None
        self._fallback_project: str | None = None

    def observe_step(self, step_type: str, content: str | None) -> None:
        """Records project candidates from a transcript step according to tier rules."""
        if not content:
            return

        if "<user_information>" in content and not self._user_info_project:
            for m in _USER_INFO_BLOCK_RE.finditer(content):
                cand = extract_project_from_text(m.group(0), registry=self.registry)
                if cand:
                    self._user_info_project = cand
                    break

        if step_type == "USER_INPUT" and not self._primary_project:
            self._primary_project = extract_project_from_text(
                content, registry=self.registry
            )
        elif step_type in ("SYSTEM_MESSAGE", "GENERIC") and not self._fallback_project:
            self._fallback_project = extract_project_from_text(
                content, registry=self.registry
            )

    def observe_tool_args(self, tc_args: Any) -> None:
        """Records a primary-tier project candidate from tool call arguments."""
        if not self._primary_project:
            self._primary_project = extract_project_from_tool_args(
                tc_args, registry=self.registry
            )

    def resolve(self) -> str | None:
        """Returns the highest-priority resolved project candidate observed so far."""
        return self._user_info_project or self._primary_project or self._fallback_project


class _DisjointSet:
    """Disjoint Set Union (DSU) for grouping conversations into swarms."""

    def __init__(self) -> None:
        self.parent: dict[str, str] = {}

    def find(self, item: str) -> str:
        if item not in self.parent:
            self.parent[item] = item
            return item
        if self.parent[item] != item:
            self.parent[item] = self.find(self.parent[item])
        return self.parent[item]

    def union(self, item1: str, item2: str) -> None:
        root1 = self.find(item1)
        root2 = self.find(item2)
        if root1 != root2:
            self.parent[root1] = root2


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    cur = conn.cursor()
    return (
        cur.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table_name,)
        ).fetchone()
        is not None
    )


def backfill_db_projects(
    conn: sqlite3.Connection,
    *,
    projects_dir: Path | str | None = None,
    commit: bool = True,
) -> int:
    """Repairs, extracts, and bidirectionally propagates project names across conversations in the DB.

    Returns the total number of conversation rows updated.
    """
    if not _table_exists(conn, "conversations"):
        return 0

    registry = load_project_registry(projects_dir)
    orig_factory = conn.row_factory
    try:
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()

        conv_rows = cur.execute(
            "SELECT id, title, project, parent_id, root_id, depth FROM conversations"
        ).fetchall()

        if not conv_rows:
            return 0

        updated_cids: set[str] = set()
        updates_to_apply: dict[str, str | None] = {}
        current_projects: dict[str, str] = {}

        # 1. Normalize/resolve existing non-empty project names
        for row in conv_rows:
            cid = row["id"]
            proj = row["project"]
            if proj:
                resolved = resolve_project_name(proj, registry=registry)
                if resolved != proj:
                    # If resolved is None (e.g. '(unassigned)', UUID, unregistered), schedule NULL
                    # If resolved is a canonical name (e.g. 'Ledger' -> 'ledger', 'cortex-ui' -> 'DPS'), schedule update
                    updates_to_apply[cid] = resolved
                if resolved:
                    current_projects[cid] = resolved

        # Flush Step 1 updates before Step 3 so SQL queries for unassigned rows see cleared NULLs
        if updates_to_apply:
            cur.executemany(
                "UPDATE conversations SET project = ? WHERE id = ?",
                [(proj, cid) for cid, proj in updates_to_apply.items()],
            )
            updated_cids.update(updates_to_apply.keys())
            updates_to_apply.clear()

        # 2. Identify unassigned conversations
        unassigned_cids = {
            row["id"] for row in conv_rows if row["id"] not in current_projects
        }

        if unassigned_cids:
            def _scan_and_extract(
                table_name: str,
                query: str,
                col_names: tuple[str, ...],
                id_col: str = "conversation_id",
            ) -> None:
                if not _table_exists(conn, table_name):
                    return
                for r in cur.execute(query).fetchall():
                    cid = r[id_col]
                    if cid in unassigned_cids and cid not in current_projects:
                        for col in col_names:
                            val = r[col]
                            if val:
                                proj = extract_project_from_text(val, registry=registry)
                                if proj:
                                    current_projects[cid] = proj
                                    updates_to_apply[cid] = proj
                                    break

            # 3a. Highest priority: <user_information> in transcript_blocks and steps
            _scan_and_extract(
                "transcript_blocks",
                """
                SELECT conversation_id, content
                FROM transcript_blocks
                WHERE conversation_id IN (
                    SELECT id FROM conversations
                    WHERE project IS NULL OR project = '' OR lower(project) IN ('(unassigned)', 'unassigned')
                )
                AND content LIKE '%<user_information>%'
                """,
                ("content",),
            )
            _scan_and_extract(
                "steps",
                """
                SELECT conversation_id, detail
                FROM steps
                WHERE conversation_id IN (
                    SELECT id FROM conversations
                    WHERE project IS NULL OR project = '' OR lower(project) IN ('(unassigned)', 'unassigned')
                )
                AND detail IS NOT NULL
                AND detail LIKE '%<user_information>%'
                """,
                ("detail",),
            )

            # 3b. Extract from tool_executions (target_path, command_line)
            _scan_and_extract(
                "tool_executions",
                """
                SELECT conversation_id, target_path, command_line
                FROM tool_executions
                WHERE conversation_id IN (
                    SELECT id FROM conversations
                    WHERE project IS NULL OR project = '' OR lower(project) IN ('(unassigned)', 'unassigned')
                )
                AND (target_path IS NOT NULL OR command_line IS NOT NULL)
                """,
                ("target_path", "command_line"),
            )

            # 3c. Extract from remaining transcript_blocks (content)
            _scan_and_extract(
                "transcript_blocks",
                """
                SELECT conversation_id, content
                FROM transcript_blocks
                WHERE conversation_id IN (
                    SELECT id FROM conversations
                    WHERE project IS NULL OR project = '' OR lower(project) IN ('(unassigned)', 'unassigned')
                )
                AND (
                    content LIKE '%Workspace%'
                    OR content LIKE '%workspace%'
                    OR content LIKE '%worktree%'
                )
                """,
                ("content",),
            )

            # 3d. Extract from remaining steps (detail)
            _scan_and_extract(
                "steps",
                """
                SELECT conversation_id, detail
                FROM steps
                WHERE conversation_id IN (
                    SELECT id FROM conversations
                    WHERE project IS NULL OR project = '' OR lower(project) IN ('(unassigned)', 'unassigned')
                )
                AND detail IS NOT NULL
                AND (
                    detail LIKE '%Workspace%'
                    OR detail LIKE '%workspace%'
                    OR detail LIKE '%worktree%'
                )
                """,
                ("detail",),
            )

            # 3e. Extract from conversations (title)
            _scan_and_extract(
                "conversations",
                """
                SELECT id, title
                FROM conversations
                WHERE (project IS NULL OR project = '' OR lower(project) IN ('(unassigned)', 'unassigned'))
                AND title IS NOT NULL
                AND (
                    title LIKE '%Workspace%'
                    OR title LIKE '%workspace%'
                    OR title LIKE '%worktree%'
                )
                """,
                ("title",),
                id_col="id",
            )

        # 4. Bidirectional swarm propagation using resolved canonical projects
        dsu = _DisjointSet()
        for row in conv_rows:
            cid = row["id"]
            dsu.find(cid)
            p_id = row["parent_id"]
            r_id = row["root_id"]
            if p_id:
                dsu.union(cid, p_id)
            if r_id:
                dsu.union(cid, r_id)

        components: dict[str, list[sqlite3.Row]] = collections.defaultdict(list)
        for row in conv_rows:
            root_key = dsu.find(row["id"])
            components[root_key].append(row)

        for _, members in components.items():
            swarm_project = None
            # First preference: Root conversation's project
            for m in members:
                m_cid = m["id"]
                if (m["depth"] == 0 or not m["parent_id"]) and m_cid in current_projects:
                    swarm_project = current_projects[m_cid]
                    break

            # Second preference: Any member's project
            if not swarm_project:
                for m in members:
                    m_cid = m["id"]
                    if m_cid in current_projects:
                        swarm_project = current_projects[m_cid]
                        break

            if swarm_project:
                for m in members:
                    m_cid = m["id"]
                    if m_cid not in current_projects:
                        current_projects[m_cid] = swarm_project
                        updates_to_apply[m_cid] = swarm_project

        # 5. Apply remaining batch updates and commit
        if updates_to_apply:
            params = [(proj, cid) for cid, proj in updates_to_apply.items()]
            cur.executemany("UPDATE conversations SET project = ? WHERE id = ?", params)
            updated_cids.update(updates_to_apply.keys())

        if updated_cids and commit:
            conn.commit()

        return len(updated_cids)
    finally:
        conn.row_factory = orig_factory
