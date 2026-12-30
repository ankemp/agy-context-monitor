"""
Tool Taxonomy & Argument Extractors
-----------------------------------
Centralized tool-name category constants and safe argument extraction helpers
used across ingestion, backfill, analytics queries, and timing calculations.
"""

from __future__ import annotations

import os
from typing import Any

FILE_VIEW_TOOLS: tuple[str, ...] = ("view_file", "read_file")
FILE_PATTERN_SEARCH_TOOLS: tuple[str, ...] = ("grep_search", "find_by_name")
DIR_LIST_TOOLS: tuple[str, ...] = ("list_dir",)
FILE_SEARCH_TOOLS: tuple[str, ...] = FILE_PATTERN_SEARCH_TOOLS + DIR_LIST_TOOLS
READ_ACTION_TOOLS: tuple[str, ...] = FILE_VIEW_TOOLS + FILE_SEARCH_TOOLS
COMMAND_ACTION_TOOLS: tuple[str, ...] = ("run_command",)
EDIT_ACTION_TOOLS: tuple[str, ...] = (
    "write_to_file",
    "write_file",
    "replace_file_content",
    "edit_file",
    "multi_replace_file_content",
)
SAVED_TIME_TOOLS: tuple[str, ...] = (
    READ_ACTION_TOOLS + COMMAND_ACTION_TOOLS + EDIT_ACTION_TOOLS
)

_TARGET_PATH_KEYS: tuple[str, ...] = (
    "Path",
    "path",
    "TargetFile",
    "target_file",
    "AbsolutePath",
    "SearchPath",
    "DirectoryPath",
    "SearchDirectory",
    "search_directory",
)


def extract_tool_target_path(tc_args: Any) -> str | None:
    """Extract the first non-empty target path string from a tool-call argument dict."""
    if not isinstance(tc_args, dict):
        return None
    for key in _TARGET_PATH_KEYS:
        val = tc_args.get(key)
        if not isinstance(val, (str, os.PathLike)):
            continue
        path_val = os.fspath(val)
        if not isinstance(path_val, str):
            continue
        cleaned = path_val.strip(" \t\r\n\f\v\"'")
        if cleaned:
            return cleaned
    return None


def count_edited_lines(tc_args: Any) -> int:
    """Count replacement lines across single-hunk or multi-hunk edit tool arguments."""
    if not isinstance(tc_args, dict):
        return 0
    edits = tc_args.get("Edits")
    if isinstance(edits, list) and edits:
        total = 0
        for item in edits:
            if not isinstance(item, dict):
                continue
            rep = item.get("Replacement")
            if rep not in (None, ""):
                total += len(str(rep).splitlines())
        return total
    chunks = tc_args.get("ReplacementChunks")
    if isinstance(chunks, list) and chunks:
        total = 0
        for item in chunks:
            if not isinstance(item, dict):
                continue
            rep = item.get("ReplacementContent")
            if rep not in (None, ""):
                total += len(str(rep).splitlines())
        return total
    rep = tc_args.get("Replacement") or tc_args.get("ReplacementContent")
    if rep not in (None, ""):
        return len(str(rep).splitlines())
    return 0


__all__ = [
    "FILE_VIEW_TOOLS",
    "FILE_PATTERN_SEARCH_TOOLS",
    "DIR_LIST_TOOLS",
    "FILE_SEARCH_TOOLS",
    "READ_ACTION_TOOLS",
    "COMMAND_ACTION_TOOLS",
    "EDIT_ACTION_TOOLS",
    "SAVED_TIME_TOOLS",
    "extract_tool_target_path",
    "count_edited_lines",
]
