"""
Native AGY Fork Detection Module
--------------------------------
Decodes read-only `~/.gemini/antigravity/conversations/<cid>.db` `parent_references`
protobuf rows to detect conversation forks and their parent branch point.
"""

from __future__ import annotations

from pathlib import Path
import sqlite3
from typing import NamedTuple

from context_monitor.subagent import DEFAULT_CONVERSATIONS_DIR, parse_pb_fields

__all__ = ["ForkInfo", "extract_native_fork_info"]

_MAX_VALID_STEP_INDEX = 1 << 63


class ForkInfo(NamedTuple):
    """Represents the direct parent conversation and fork step boundary."""

    forked_from_id: str
    fork_step_index: int


def extract_native_fork_info(
    cid: str,
    conversations_dir: Path | None = None,
) -> ForkInfo | None:
    """
    Extracts direct fork lineage from the native AGY SQLite database
    `parent_references` table (`~/.gemini/antigravity/conversations/<cid>.db`).

    Ignores self-references (`parent_cid == cid`) and sentinel step indices
    (`step_idx >= (1 << 63)`, e.g. `uint64(-1)`). Returns the latest valid
    external parent reference in ascending `idx` order, or `None` if absent.
    """
    if not cid or not isinstance(cid, str):
        return None

    cid_clean = cid[:-3] if cid.endswith(".db") else cid
    base_dir = (
        Path(conversations_dir)
        if conversations_dir is not None
        else DEFAULT_CONVERSATIONS_DIR
    )
    db_path = base_dir / f"{cid_clean}.db"

    try:
        if not db_path.is_file() or db_path.stat().st_size == 0:
            return None
    except OSError:
        return None

    conn = None
    latest: ForkInfo | None = None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1.0)
        rows = conn.execute(
            "SELECT idx, data FROM parent_references ORDER BY idx ASC"
        ).fetchall()
        for _idx, raw_data in rows:
            if not raw_data or not isinstance(raw_data, (bytes, bytearray, memoryview)):
                continue

            fields = parse_pb_fields(bytes(raw_data))
            step_idx: int | None = None
            parent_cid = ""
            for field_num, wire_type, val in fields:
                if field_num == 2 and wire_type == 0 and isinstance(val, int):
                    step_idx = val
                elif (
                    field_num == 6
                    and wire_type == 2
                    and isinstance(val, (bytes, bytearray))
                ):
                    parent_cid = bytes(val).decode("utf-8", "ignore").strip()

            if (
                parent_cid
                and parent_cid != cid_clean
                and step_idx is not None
                and 0 <= step_idx < _MAX_VALID_STEP_INDEX
            ):
                latest = ForkInfo(
                    forked_from_id=parent_cid,
                    fork_step_index=step_idx,
                )
        return latest
    except (sqlite3.DatabaseError, sqlite3.OperationalError):
        return None
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
