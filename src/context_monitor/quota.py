"""
Antigravity Quota Client & Dynamic Capacity Calibration Engine
--------------------------------------------------------------
Discovers the local Antigravity Language Server RPC endpoint, fetches
live bucket fractions (gemini-weekly, gemini-5h, 3p-weekly, 3p-5h),
caches them in SQLite (quota_state table) with a 60s TTL, and dynamically
calibrates subscription window capacity against recorded step costs.
"""

from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import subprocess
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from context_monitor.db import (
    ensure_rollups_synced,
    get_db_connection,
    get_latest_quota_reset,
    get_quota_state,
    insert_quota_reset_events,
    non_inherited_sql,
    upsert_quota_state,
)
from context_monitor.pricing import get_pricing_key, is_3p_pricing_key
from context_monitor.settings import (
    get_3p_5h_capacity,
    get_3p_weekly_capacity,
    get_gemini_5h_capacity,
    get_gemini_weekly_capacity,
    get_quota_cache_ttl,
    get_quota_request_timeout,
)

__all__ = [
    "discover_language_server_credentials",
    "discover_language_server",
    "fetch_raw_quota_summary",
    "fetch_live_quota_from_ls",
    "IDLE_REMAINING_THRESHOLD",
    "MIN_REMAINING_JUMP",
    "FULL_RESET_REMAINING_FLOOR",
    "SCHEDULED_TOLERANCE_SECONDS",
    "RESET_TIME_SHIFT_THRESHOLD_SECONDS",
    "detect_quota_reset_event",
    "calibrate_capacity",
    "compute_weekly_cycle_capacities",
    "get_cached_quota_state",
    "get_capacity_for_timestamp",
    "sync_and_get_quota_state",
    "calculate_quota_metrics",
    "calculate_quota_pacing",
    "format_reset_countdown",
    "format_quota_pct",
    "is_reset_expired",
    "QuotaStateList",
    "CAPACITY_BOUNDS",
    "MIN_USED_FRACTION",
    "MAX_EMA_UPWARD_RATIO",
    "get_capacity_bounds",
    "MIN_PROFILE_STEPS",
    "LAPLACE_ALPHA",
    "get_hourly_activity_profile",
    "invalidate_activity_profile_cache",
    "invalidate_weekly_cycle_cache",
    "normalize_activity_profile",
    "_CACHED_LS_CREDS",
]

IDLE_REMAINING_THRESHOLD: float = 0.99
MIN_REMAINING_JUMP: float = 0.05
FULL_RESET_REMAINING_FLOOR: float = 0.90
SCHEDULED_TOLERANCE_SECONDS: int = 900
RESET_TIME_SHIFT_THRESHOLD_SECONDS: int = 900

MIN_PROFILE_STEPS: int = 50
LAPLACE_ALPHA: float = 0.15

DEFAULT_LOG_PATH = Path(
    os.path.expanduser("~/Library/Logs/Antigravity/language_server.log")
)

_CACHED_LS_CREDS: tuple[int | None, str | None, float] = (None, None, 0.0)
_LS_CREDS_LOCK = threading.Lock()
_QUOTA_SYNC_LOCK = threading.Lock()
_LAST_QUOTA_SYNC_TIMES: dict[str, float] = {}
LS_CREDS_CACHE_TTL = 60.0
_LS_NEGATIVE_CACHE_TTL_SECONDS = 30.0


class QuotaStateList(list):
    """List of quota state dictionaries supporting bucket_id key indexing and dict-like inspection."""

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, str):
            for item in self:
                if isinstance(item, dict) and (
                    item.get("bucket_id") == key or item.get("bucketId") == key
                ):
                    return item
            raise KeyError(f"Bucket '{key}' not found in quota state")
        return super().__getitem__(key)

    def __contains__(self, key: Any) -> bool:
        if isinstance(key, str):
            return any(
                isinstance(item, dict)
                and (item.get("bucket_id") == key or item.get("bucketId") == key)
                for item in self
            )
        return super().__contains__(key)

    def get(self, key: Any, default: Any = None) -> Any:
        if isinstance(key, str):
            for item in self:
                if isinstance(item, dict) and (
                    item.get("bucket_id") == key or item.get("bucketId") == key
                ):
                    return item
            return default
        if isinstance(key, int):
            if 0 <= key < len(self):
                return self[key]
            return default
        return default

    def keys(self) -> list[str]:
        """Returns bucket_id keys for all buckets in the list."""
        return [
            item.get("bucket_id") or item.get("bucketId", "")
            for item in self
            if isinstance(item, dict)
            and (item.get("bucket_id") or item.get("bucketId"))
        ]

    def values(self) -> list[dict]:
        """Returns bucket dictionaries in the list."""
        return [item for item in self if isinstance(item, dict)]

    def items(self) -> list[tuple[str, dict]]:
        """Returns (bucket_id, bucket_dict) tuples."""
        return [
            (item.get("bucket_id") or item.get("bucketId", ""), item)
            for item in self
            if isinstance(item, dict)
            and (item.get("bucket_id") or item.get("bucketId"))
        ]

    def to_dict(self) -> dict[str, dict]:
        """Converts list of bucket records into a dict keyed by bucket_id."""
        return {
            (item.get("bucket_id") or item.get("bucketId", "")): item
            for item in self
            if isinstance(item, dict)
            and (item.get("bucket_id") or item.get("bucketId"))
        }


def _to_utc_datetime(
    val: str | datetime | None,
    default_now: bool = False,
) -> datetime | None:
    """Normalizes a datetime, ISO string, or None into a timezone-aware UTC datetime."""
    if val is None or val == "":
        return datetime.now(timezone.utc) if default_now else None
    if isinstance(val, datetime):
        if val.tzinfo is None:
            return val.replace(tzinfo=timezone.utc)
        return val.astimezone(timezone.utc)
    if isinstance(val, str):
        try:
            s = val.strip()
            if s.endswith(("z", "Z")):
                s = s[:-1] + "+00:00"
            dt = datetime.fromisoformat(s)
            if dt.tzinfo is None:
                return dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except Exception:
            return datetime.now(timezone.utc) if default_now else None
    return datetime.now(timezone.utc) if default_now else None


def _get_default_capacity(bucket_id: str) -> float:
    """Returns baseline capacity from settings for a given bucket_id."""
    bid = (bucket_id or "").lower()
    if bid == "gemini-weekly":
        return get_gemini_weekly_capacity()
    if bid == "gemini-5h":
        return get_gemini_5h_capacity()
    if bid == "3p-weekly":
        return get_3p_weekly_capacity()
    if bid == "3p-5h":
        return get_3p_5h_capacity()
    if "weekly" in bid:
        return (
            get_gemini_weekly_capacity()
            if "gemini" in bid
            else get_3p_weekly_capacity()
        )
    return get_gemini_5h_capacity() if "gemini" in bid else get_3p_5h_capacity()


def discover_language_server_credentials(
    log_path: Path | str | None = None,
    force_refresh: bool = False,
) -> tuple[int | None, str | None]:
    """
    Discovers the Antigravity Language Server HTTP port and CSRF token.

    Returns:
        tuple[int | None, str | None]: (http_port, csrf_token) or (None, None) on failure.
    """
    global _CACHED_LS_CREDS
    now = time.monotonic()

    if log_path is None and not force_refresh:
        with _LS_CREDS_LOCK:
            port, token, ts = _CACHED_LS_CREDS
            if port is not None and token is not None and (now - ts) < LS_CREDS_CACHE_TTL:
                return port, token
            if (
                ts > 0.0
                and (port is None or token is None)
                and (now - ts) < _LS_NEGATIVE_CACHE_TTL_SECONDS
            ):
                return port, token

    token = _discover_csrf_token()
    port = _discover_http_port(log_path)

    if log_path is None:
        with _LS_CREDS_LOCK:
            if port is not None and token is not None:
                _CACHED_LS_CREDS = (port, token, time.monotonic())
            elif not token:
                _CACHED_LS_CREDS = (port, None, time.monotonic())
            else:
                _CACHED_LS_CREDS = (None, token, time.monotonic())

    return port, token


discover_language_server = discover_language_server_credentials


def _parse_ls_address_port(raw_addr: str) -> int | None:
    """Extracts a valid TCP port from ANTIGRAVITY_LS_ADDRESS (e.g. 'localhost:60090')."""
    addr = (raw_addr or "").strip()
    if not addr:
        return None
    try:
        parsed = urlparse(addr if "://" in addr else f"http://{addr}")
        port = parsed.port
        if port is not None and 1 <= port <= 65535:
            return int(port)
    except Exception:
        return None
    return None


def _discover_csrf_token() -> str | None:
    """Discovers CSRF token from AGY/Antigravity env vars or running language_server args."""
    for env_key in ("AGY_CSRF_TOKEN", "ANTIGRAVITY_CSRF_TOKEN"):
        env_token = os.environ.get(env_key)
        if env_token and env_token.strip():
            return env_token.strip()

    ps_commands = [
        ["ps", "-ww", "-eo", "pid,command"],
        ["ps", "aux"],
        ["ps", "-ef"],
    ]

    for cmd in ps_commands:
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=2.0,
                check=False,
            )
            if proc.returncode == 0:
                for line in reversed(proc.stdout.splitlines()):
                    if "language_server" not in line or "grep" in line:
                        continue
                    m = re.search(r"--csrf_token(?:=|\s+)([^\s]+)", line)
                    if m:
                        return m.group(1).strip().strip("'\"")
        except Exception:
            continue

    return None


def _discover_http_port(log_file: Path | str | None = None) -> int | None:
    r"""
    Discovers HTTP port from AGY_HTTP_PORT, ANTIGRAVITY_LS_ADDRESS, or
    language_server.log matching 'listening on random port at (\d+) for HTTP\b'.
    Searches backward from the end of the file to handle large logs efficiently.
    """
    env_port = os.environ.get("AGY_HTTP_PORT")
    if env_port:
        try:
            return int(env_port)
        except ValueError:
            pass

    if log_file is None:
        ls_addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS")
        if ls_addr:
            addr_port = _parse_ls_address_port(ls_addr)
            if addr_port is not None:
                return addr_port

    if log_file is not None:
        path = Path(log_file)
        if not path.exists() or not path.is_file():
            return None
    else:
        for candidate in [
            DEFAULT_LOG_PATH,
            Path(os.path.expanduser("~/.config/Antigravity/logs/language_server.log")),
            Path(
                os.path.expanduser(
                    "~/.local/state/Antigravity/logs/language_server.log"
                )
            ),
        ]:
            if candidate.exists() and candidate.is_file():
                path = candidate
                break
        else:
            return None

    try:
        file_size = path.stat().st_size
        chunk_size = 65536  # 64 KB chunks
        max_bytes_to_scan = (
            100 * 1024 * 1024
        )  # Scan up to 100MB backward (handles long-running sessions)

        pattern = re.compile(rb"listening on random port at (\d+) for HTTP\b")

        with open(path, "rb") as f:
            bytes_scanned = 0
            offset = file_size
            remainder = b""

            while offset > 0 and bytes_scanned < max_bytes_to_scan:
                read_len = min(chunk_size, offset)
                offset -= read_len
                f.seek(offset)
                chunk = f.read(read_len) + remainder
                bytes_scanned += read_len

                matches = pattern.findall(chunk)
                if matches:
                    return int(matches[-1].decode("ascii"))

                remainder = chunk[:128]
    except Exception:
        return None

    return None


def fetch_raw_quota_summary(
    port: int,
    csrf_token: str,
    timeout: float | None = None,
) -> dict[str, Any] | None:
    """
    POSTs to RetrieveUserQuotaSummary on local Language Server ConnectRPC endpoint.

    Args:
        port: Local HTTP port.
        csrf_token: CSRF token.
        timeout: Socket timeout in seconds (default 1.5s).

    Returns:
        Parsed JSON dictionary or None on failure/timeout without raising.
    """
    if not port or not csrf_token:
        return None

    if timeout is None:
        timeout = get_quota_request_timeout()

    url = f"http://127.0.0.1:{port}/exa.language_server_pb.LanguageServerService/RetrieveUserQuotaSummary"
    req = urllib.request.Request(
        url,
        data=b"{}",
        headers={
            "Content-Type": "application/json",
            "x-codeium-csrf-token": csrf_token,
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            if response.status == 200:
                raw_bytes = response.read()
                return json.loads(raw_bytes.decode("utf-8"))
    except Exception:
        return None

    return None


fetch_live_quota_from_ls = fetch_raw_quota_summary


# Clamping bounds for dynamically calibrated subscription capacities (min_usd, max_usd)
MIN_USED_FRACTION: float = 0.05
MAX_EMA_UPWARD_RATIO: float = 3.0

CAPACITY_BOUNDS: dict[str, tuple[float, float]] = {
    "gemini-weekly": (350.0, math.inf),
    "gemini-5h": (100.0, math.inf),
    "3p-weekly": (100.0, math.inf),
    "3p-5h": (35.0, math.inf),
    "claude-weekly": (100.0, math.inf),
    "claude-5h": (35.0, math.inf),
}


def get_capacity_bounds(bucket_id: str) -> tuple[float, float]:
    """Returns (min_capacity, max_capacity) clamping bounds for a given bucket family."""
    bid = (bucket_id or "").strip().lower().replace("_", "-")
    if bid in CAPACITY_BOUNDS:
        return CAPACITY_BOUNDS[bid]
    is_5h = "5h" in bid
    is_3p = "3p" in bid or "claude" in bid or "gpt" in bid
    if is_3p:
        return (35.0, math.inf) if is_5h else (100.0, math.inf)
    return (100.0, math.inf) if is_5h else (350.0, math.inf)


def _sum_window_billed_cost(
    conn: sqlite3.Connection,
    start_dt: datetime,
    end_dt: datetime,
    is_3p: bool,
) -> float | None:
    """Sums steps.billed_cost in [start_dt, end_dt] filtered to 3P or Gemini models."""
    idx_start = start_dt.strftime("%Y-%m-%d")
    start_norm = start_dt.strftime("%Y-%m-%dT%H:%M:%S")
    end_norm = end_dt.strftime("%Y-%m-%dT%H:%M:%S") + "z"
    total_billed_cost = 0.0
    try:
        sql_where = (
            "WHERE created_at >= ?"
            " AND created_at <= ?"
            " AND substr(replace(created_at, ' ', 'T'), 1, 19) >= ?"
            " AND replace(created_at, ' ', 'T') <= ?"
            f"{non_inherited_sql(conn, 'steps')}"
            " GROUP BY model_name"
        )
        params = (idx_start, end_norm, start_norm, end_norm)
        try:
            cur = conn.execute(
                f"SELECT model_name, SUM(billed_cost) FROM steps INDEXED BY idx_steps_created_cost {sql_where}",
                params,
            )
        except sqlite3.OperationalError:
            cur = conn.execute(
                f"SELECT model_name, SUM(billed_cost) FROM steps {sql_where}",
                params,
            )

        for r in cur.fetchall():
            m_name = r[0] or ""
            cost = float(r[1] or 0.0)
            pkey = get_pricing_key(m_name)
            if is_3p and is_3p_pricing_key(pkey):
                total_billed_cost += cost
            elif not is_3p and not is_3p_pricing_key(pkey):
                total_billed_cost += cost
        return total_billed_cost
    except Exception:
        return None


def get_cached_quota_state(conn: sqlite3.Connection | None) -> list[dict[str, Any]]:
    """Returns cached quota_state rows from SQLite without throwing on read failures."""
    if conn is None:
        return []
    try:
        return get_quota_state(conn)
    except Exception:
        return []


def _sum_window_billed_cost_via_rollups(
    conn: sqlite3.Connection,
    start_dt: datetime,
    end_dt: datetime,
    is_3p: bool,
) -> float | None:
    """Sums billed_cost in [start_dt, end_dt] using hourly_model_rollups for full interior UTC hours.

    Partial start/end boundary slices delegate to ``_sum_window_billed_cost`` for exact parity.
    Falls back directly to ``_sum_window_billed_cost`` when no full interior hours exist or
    when ``hourly_model_rollups`` is missing or empty.
    """
    s_utc = (
        start_dt.astimezone(timezone.utc)
        if start_dt.tzinfo is not None
        else start_dt.replace(tzinfo=timezone.utc)
    )
    e_utc = (
        end_dt.astimezone(timezone.utc)
        if end_dt.tzinfo is not None
        else end_dt.replace(tzinfo=timezone.utc)
    )

    start_on_hour = s_utc.minute == 0 and s_utc.second == 0 and s_utc.microsecond == 0
    if start_on_hour:
        start_hour_next = s_utc.replace(minute=0, second=0, microsecond=0)
    else:
        start_hour_next = s_utc.replace(minute=0, second=0, microsecond=0) + timedelta(
            hours=1
        )
    end_hour_floor = e_utc.replace(minute=0, second=0, microsecond=0)

    if start_hour_next >= end_hour_floor:
        return _sum_window_billed_cost(conn, s_utc, e_utc, is_3p)

    if not getattr(conn, "in_transaction", False):
        try:
            ensure_rollups_synced(conn)
        except Exception:
            pass

    try:
        has_rollups = (
            conn.execute("SELECT 1 FROM hourly_model_rollups LIMIT 1").fetchone()
            is not None
        )
    except sqlite3.OperationalError:
        has_rollups = False

    if not has_rollups:
        return _sum_window_billed_cost(conn, s_utc, e_utc, is_3p)

    interior_cost = 0.0
    try:
        cur = conn.execute(
            "SELECT model_name, SUM(billed_cost) FROM hourly_model_rollups"
            " WHERE hour_key >= ? AND hour_key < ? GROUP BY model_name",
            (
                start_hour_next.strftime("%Y-%m-%dT%H"),
                end_hour_floor.strftime("%Y-%m-%dT%H"),
            ),
        )
        for r in cur.fetchall():
            m_name = r[0] or ""
            cost = float(r[1] or 0.0)
            pkey = get_pricing_key(m_name)
            if is_3p and is_3p_pricing_key(pkey):
                interior_cost += cost
            elif not is_3p and not is_3p_pricing_key(pkey):
                interior_cost += cost
    except Exception:
        return _sum_window_billed_cost(conn, s_utc, e_utc, is_3p)

    left_cost: float | None = 0.0
    if not start_on_hour:
        left_cost = _sum_window_billed_cost(
            conn, s_utc, start_hour_next - timedelta(seconds=1), is_3p
        )

    right_cost = _sum_window_billed_cost(conn, end_hour_floor, e_utc, is_3p)

    if left_cost is None or right_cost is None:
        return None
    return round(interior_cost + left_cost + right_cost, 6)


def is_reset_expired(
    reset_time_iso: str | datetime | None,
    now: datetime | str | None = None,
) -> bool:
    """Returns True if reset_time_iso is a valid timestamp at or before now."""
    if not reset_time_iso:
        return False
    reset_dt = _to_utc_datetime(reset_time_iso)
    if reset_dt is None:
        return False
    now_dt = _to_utc_datetime(now, default_now=True)
    if now_dt is None:
        now_dt = datetime.now(timezone.utc)
    return reset_dt <= now_dt


def _pick_field(row: dict[str, Any], *keys: str) -> Any:
    """Returns the first non-None value found among keys in row."""
    for key in keys:
        val = row.get(key)
        if val is not None:
            return val
    return None


def detect_quota_reset_event(
    old_row: dict | None,
    new_row: dict,
    detected_at: datetime | str | None = None,
    source: str = "python",
) -> dict | None:
    """Detects and classifies a quota reset or top-up transition between persisted and live quota rows."""
    if old_row is None or not isinstance(old_row, dict) or not isinstance(new_row, dict):
        return None

    raw_bid = _pick_field(new_row, "bucket_id", "bucketId") or _pick_field(
        old_row, "bucket_id", "bucketId"
    )
    bucket_id = str(raw_bid).strip() if raw_bid is not None else ""
    if not bucket_id:
        return None

    raw_old_reset = _pick_field(old_row, "reset_time", "resetTime")
    old_reset_time = str(raw_old_reset).strip() if raw_old_reset is not None else ""
    if not old_reset_time:
        return None

    raw_old_rem = _pick_field(old_row, "remaining_fraction", "remainingFraction")
    raw_new_rem = _pick_field(new_row, "remaining_fraction", "remainingFraction")
    try:
        old_rem = float(raw_old_rem) if raw_old_rem is not None else None
        new_rem = float(raw_new_rem) if raw_new_rem is not None else None
    except (ValueError, TypeError):
        return None
    if (
        old_rem is None
        or new_rem is None
        or not math.isfinite(old_rem)
        or not math.isfinite(new_rem)
    ):
        return None

    if old_rem >= IDLE_REMAINING_THRESHOLD:
        return None

    raw_new_reset = _pick_field(new_row, "reset_time", "resetTime")
    new_reset_time = str(raw_new_reset).strip() if raw_new_reset is not None else ""

    detected_dt = _to_utc_datetime(detected_at, default_now=True) or datetime.now(
        timezone.utc
    )
    old_reset_dt = _to_utc_datetime(old_reset_time)
    new_reset_dt = _to_utc_datetime(new_reset_time)

    delta = new_rem - old_rem
    reset_advanced = (
        new_reset_dt is not None
        and old_reset_dt is not None
        and (new_reset_dt - old_reset_dt).total_seconds()
        > RESET_TIME_SHIFT_THRESHOLD_SECONDS
    )
    near_or_past_old_reset = (
        old_reset_dt is not None
        and old_reset_dt <= detected_dt + timedelta(seconds=SCHEDULED_TOLERANCE_SECONDS)
    )
    # 1e-9 tolerance prevents IEEE-754 representation artifacts (e.g. 0.35 - 0.30 = 0.04999999999999999)
    delta_jump = delta + 1e-9 >= MIN_REMAINING_JUMP

    if not (
        delta_jump or (reset_advanced and (near_or_past_old_reset or delta > 0.005))
    ):
        return None

    if near_or_past_old_reset:
        event_type = "scheduled"
        reset_at = old_reset_time
    else:
        shift_seconds = (
            abs((new_reset_dt - old_reset_dt).total_seconds())
            if (new_reset_dt is not None and old_reset_dt is not None)
            else 0.0
        )
        has_reset_shift = shift_seconds > RESET_TIME_SHIFT_THRESHOLD_SECONDS

        if new_rem >= FULL_RESET_REMAINING_FLOOR or has_reset_shift:
            event_type = "early_reset"
            window_delta = (
                timedelta(hours=5) if "5h" in bucket_id.lower() else timedelta(days=7)
            )
            old_fetched_dt = _to_utc_datetime(
                _pick_field(old_row, "fetched_at", "fetchedAt", "updated_at", "updatedAt")
            )
            reset_at = detected_dt.isoformat()
            if new_reset_dt is not None:
                inferred_dt = new_reset_dt - window_delta
                if (
                    old_fetched_dt is None or inferred_dt >= old_fetched_dt
                ) and inferred_dt <= detected_dt:
                    reset_at = inferred_dt.isoformat()
        elif delta_jump and new_rem < FULL_RESET_REMAINING_FLOOR and not has_reset_shift:
            event_type = "top_up"
            reset_at = detected_dt.isoformat()
        else:
            return None

    raw_grp = _pick_field(new_row, "group_name", "groupName", "displayName")
    if raw_grp is None:
        raw_grp = _pick_field(old_row, "group_name", "groupName", "displayName")
    group_name = str(raw_grp) if raw_grp is not None else ""

    raw_win = new_row.get("window") or old_row.get("window")
    window = (
        str(raw_win).strip()
        if raw_win
        else ("5h" if "5h" in bucket_id.lower() else "weekly")
    )

    eff_source = (str(source).strip() if source is not None else "") or "python"

    return {
        "bucket_id": bucket_id,
        "group_name": group_name,
        "window": window,
        "event_type": event_type,
        "reset_at": reset_at,
        "detected_at": detected_dt.isoformat(),
        "old_remaining_fraction": old_rem,
        "new_remaining_fraction": new_rem,
        "delta_fraction": round(delta, 8),
        "old_reset_time": old_reset_time,
        "new_reset_time": new_reset_time,
        "source": eff_source,
    }


def calibrate_capacity(
    conn: sqlite3.Connection,
    bucket_id: str,
    remaining_fraction: float,
    reset_time: str,
    fallback_capacity: float,
    *,
    ignore_prior: bool = False,
) -> float:
    """
    Calibrates window compute capacity against steps recorded in SQLite:
        raw_calibrated = sum(billed_cost) / (1 - remaining_fraction)

    Stabilization safeguards:
    - If used_fraction < MIN_USED_FRACTION (0.05) or sum(billed_cost) < 0.50:
      returns existing persisted calibrated_capacity if > 0 else fallback_capacity
      (clamped to bucket bounds).
    - Applies Exponential Moving Average (EMA) smoothing when a valid prior
      persisted_capacity > 0 exists (unless ignore_prior=True), clamping upward
      single-tick outliers to MAX_EMA_UPWARD_RATIO (3.0) * prior_clamped:
          raw_for_ema = min(raw_calibrated, prior_clamped * MAX_EMA_UPWARD_RATIO)
          calibrated = 0.80 * prior_clamped + 0.20 * raw_for_ema
      Otherwise uses raw_calibrated directly for initial/re-anchored calibration.
    - Applies floor-only sanity clamping (floating freely above) based on bucket family:
      * Gemini Weekly: [350.00, inf)
      * Gemini 5-Hour: [100.00, inf)
      * 3P Weekly: [100.00, inf)
      * 3P 5-Hour: [35.00, inf)
    - Returns round(calibrated, 2).
    """
    bid = (bucket_id or "").strip().lower().replace("_", "-")
    is_5h = "5h" in bid
    min_cap, max_cap = get_capacity_bounds(bucket_id)

    persisted_capacity = 0.0
    try:
        cur = conn.execute(
            "SELECT calibrated_capacity FROM quota_state WHERE bucket_id = ? OR LOWER(bucket_id) = ? OR LOWER(REPLACE(bucket_id, '_', '-')) = ?",
            (bucket_id, (bucket_id or "").lower(), bid),
        )
        row = cur.fetchone()
        if row and row[0] is not None:
            persisted_capacity = float(row[0])
            if (
                math.isnan(persisted_capacity)
                or math.isinf(persisted_capacity)
                or persisted_capacity <= 0
            ):
                persisted_capacity = 0.0
    except Exception:
        persisted_capacity = 0.0

    raw_fallback = persisted_capacity if persisted_capacity > 0 else fallback_capacity
    fallback_float: float | None = None
    if raw_fallback is not None and not isinstance(raw_fallback, bool):
        try:
            candidate = float(raw_fallback)
            if math.isfinite(candidate) and candidate > 0:
                fallback_float = candidate
        except (ValueError, TypeError, OverflowError):
            fallback_float = None
    if fallback_float is None:
        fallback_float = _get_default_capacity(bucket_id)

    fallback_val = round(max(min_cap, min(max_cap, fallback_float)), 2)

    reset_dt = _to_utc_datetime(reset_time)
    if reset_dt is None:
        return fallback_val

    now_utc = datetime.now(timezone.utc)
    window_delta = timedelta(hours=5) if is_5h else timedelta(days=7)
    start_dt = max(reset_dt - window_delta, now_utc - window_delta)

    latest_reset: dict[str, Any] | None = None
    try:
        latest_reset = get_latest_quota_reset(
            conn, bucket_id, since=start_dt.isoformat()
        )
    except sqlite3.OperationalError:
        latest_reset = None

    if latest_reset is not None:
        event_type = latest_reset.get("event_type")
        if event_type == "top_up":
            return fallback_val
        if event_type in ("early_reset", "scheduled"):
            reset_at_dt = _to_utc_datetime(latest_reset.get("reset_at"))
            if reset_at_dt is not None:
                start_dt = max(start_dt, reset_at_dt)

    end_dt = min(reset_dt, now_utc) if reset_dt > start_dt else now_utc

    try:
        rem_val = float(remaining_fraction) if remaining_fraction is not None else 1.0
        if math.isnan(rem_val) or math.isinf(rem_val):
            rem_val = 1.0
    except (ValueError, TypeError):
        rem_val = 1.0

    used_fraction = 1.0 - rem_val
    if used_fraction < (MIN_USED_FRACTION - 1e-9):
        return fallback_val

    is_3p = "3p" in bid or "claude" in bid or "gpt" in bid
    total_billed_cost = _sum_window_billed_cost(conn, start_dt, end_dt, is_3p)
    if total_billed_cost is None or total_billed_cost < 0.50:
        return fallback_val

    raw_calibrated = total_billed_cost / used_fraction
    if not math.isfinite(raw_calibrated) or raw_calibrated <= 0:
        return fallback_val

    if persisted_capacity > 0 and not ignore_prior:
        prior_clamped = max(min_cap, min(max_cap, persisted_capacity))
        raw_for_ema = min(raw_calibrated, prior_clamped * MAX_EMA_UPWARD_RATIO)
        calibrated = 0.80 * prior_clamped + 0.20 * raw_for_ema
    else:
        calibrated = raw_calibrated

    calibrated = max(min_cap, min(max_cap, calibrated))

    return round(calibrated, 2)


_RESET_DEDUP_WINDOW_SECONDS: float = 2 * 3600.0
_WEEKLY_CYCLES_CACHE_LOCK = threading.Lock()
_WEEKLY_CYCLES_CACHE: dict[tuple[str, str], dict[str, Any]] = {}
_WEEKLY_CYCLES_CACHE_MAX_ENTRIES: int = 256


def invalidate_weekly_cycle_cache(
    db_path: str | Path | sqlite3.Connection | None = None,
) -> None:
    """Invalidates the in-memory weekly cycle capacity cache.

    If ``db_path`` is provided (a database path or connection), removes entries
    for that specific database across all buckets. Otherwise clears all entries.
    """
    with _WEEKLY_CYCLES_CACHE_LOCK:
        if db_path is not None:
            if isinstance(db_path, sqlite3.Connection):
                extracted = _extract_db_path(db_path)
                target_key = extracted if extracted else f"conn_{id(db_path)}"
            else:
                target_key = str(Path(db_path).resolve())
            for k in [k for k in _WEEKLY_CYCLES_CACHE if k[0] == target_key]:
                _WEEKLY_CYCLES_CACHE.pop(k, None)
        else:
            _WEEKLY_CYCLES_CACHE.clear()


def compute_weekly_cycle_capacities(
    conn: sqlite3.Connection | None,
    bucket_id: str,
    quota_state: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Returns chronological weekly cycle capacity windows for ``bucket_id``.

    Closed historical cycles are derived from ``quota_reset_events`` using
    ``sum(billed_cost) / (start_remaining_fraction - old_remaining_fraction)``.
    Duplicate detections of the same reset (same non-empty ``new_reset_time`` or
    within 2 hours) are collapsed so they never create bogus micro-cycles.
    The active cycle (from the latest reset onward) uses the live
    ``calibrated_capacity`` stored in ``quota_state``.
    """
    if conn is None:
        return []

    bid = (bucket_id or "").strip().lower().replace("_", "-")
    is_3p = "3p" in bid or "claude" in bid or "gpt" in bid
    min_cap, max_cap = get_capacity_bounds(bid)

    had_error = False
    try:
        raw_rows = conn.execute(
            """
            SELECT reset_at, old_remaining_fraction, new_remaining_fraction,
                   old_reset_time, new_reset_time, event_type
            FROM quota_reset_events
            WHERE LOWER(REPLACE(bucket_id, '_', '-')) = ?
              AND event_type IN ('scheduled', 'early_reset')
            ORDER BY reset_at ASC
            """,
            (bid,),
        ).fetchall()
    except sqlite3.OperationalError as exc:
        if "no such table" not in str(exc).lower():
            had_error = True
        raw_rows = []

    dedup: list[dict[str, Any]] = []
    for row in raw_rows:
        if isinstance(row, sqlite3.Row) or hasattr(row, "keys"):
            reset_at = row["reset_at"]
            old_rem = row["old_remaining_fraction"]
            new_rem = row["new_remaining_fraction"]
            old_rt = row["old_reset_time"]
            new_rt = row["new_reset_time"]
        else:
            reset_at, old_rem, new_rem, old_rt, new_rt = row[:5]

        dt = _to_utc_datetime(reset_at)
        if dt is None:
            continue

        entry = {
            "reset_dt": dt,
            "old_remaining": float(old_rem) if old_rem is not None else 1.0,
            "new_remaining": float(new_rem) if new_rem is not None else 1.0,
            "old_reset_time": str(old_rt or "").strip(),
            "new_reset_time": str(new_rt or "").strip(),
        }

        if dedup:
            prev = dedup[-1]
            same_new_rt = bool(
                entry["new_reset_time"]
                and prev["new_reset_time"]
                and entry["new_reset_time"] == prev["new_reset_time"]
            )
            close_in_time = (
                abs((dt - prev["reset_dt"]).total_seconds())
                < _RESET_DEDUP_WINDOW_SECONDS
            )
            if same_new_rt or close_in_time:
                dedup[-1] = entry
                continue

        dedup.append(entry)

    dedup_sig = tuple(
        (
            ev["reset_dt"].isoformat(),
            ev["old_remaining"],
            ev["new_remaining"],
            ev["old_reset_time"],
            ev["new_reset_time"],
        )
        for ev in dedup
    )
    in_tx = bool(getattr(conn, "in_transaction", False))
    db_path: str | None = None
    fp: tuple[
        int | None, int | None, int | None, int | None, int | None, int | None, int
    ] | None = None
    closed_cycles: list[dict[str, Any]] | None = None

    if not in_tx:
        try:
            ensure_rollups_synced(conn)
        except Exception:
            pass
        db_path = _extract_db_path(conn)
        if db_path is not None:
            fp = _get_conn_db_fingerprint(conn, db_path)
            with _WEEKLY_CYCLES_CACHE_LOCK:
                cached = _WEEKLY_CYCLES_CACHE.get((db_path, bid))
                if (
                    cached is not None
                    and cached["dedup_sig"] == dedup_sig
                    and cached["fp"] == fp
                ):
                    closed_cycles = [dict(c) for c in cached["closed_cycles"]]

    if closed_cycles is None:
        closed_cycles = []
        for idx, ev in enumerate(dedup):
            end_dt = ev["reset_dt"]
            if idx == 0:
                old_rt_dt = _to_utc_datetime(ev["old_reset_time"])
                if old_rt_dt is not None and (old_rt_dt - timedelta(days=7)) < end_dt:
                    start_dt = old_rt_dt - timedelta(days=7)
                else:
                    start_dt = end_dt - timedelta(days=7)
                start_rem = 1.0
            else:
                start_dt = dedup[idx - 1]["reset_dt"]
                start_rem = dedup[idx - 1]["new_remaining"]

            if end_dt <= start_dt:
                continue

            end_rem = ev["old_remaining"]
            used_fraction = max(0.0, start_rem - end_rem)
            if used_fraction < (MIN_USED_FRACTION - 1e-9):
                continue

            cost = _sum_window_billed_cost_via_rollups(conn, start_dt, end_dt, is_3p)
            if cost is None:
                had_error = True
                continue
            if cost < 0.50:
                continue

            raw_cap = cost / used_fraction
            if not math.isfinite(raw_cap) or raw_cap <= 0:
                continue

            clamped_cap = round(max(min_cap, min(max_cap, raw_cap)), 2)
            closed_cycles.append(
                {
                    "start": start_dt,
                    "end": end_dt,
                    "capacity": clamped_cap,
                    "is_active": False,
                }
            )

        if not in_tx and not had_error and db_path is not None and fp is not None:
            post_fp = _get_conn_db_fingerprint(conn, db_path)
            if post_fp == fp:
                cache_key = (db_path, bid)
                with _WEEKLY_CYCLES_CACHE_LOCK:
                    if (
                        cache_key not in _WEEKLY_CYCLES_CACHE
                        and len(_WEEKLY_CYCLES_CACHE)
                        >= _WEEKLY_CYCLES_CACHE_MAX_ENTRIES
                    ):
                        oldest_key = next(iter(_WEEKLY_CYCLES_CACHE))
                        _WEEKLY_CYCLES_CACHE.pop(oldest_key, None)
                    _WEEKLY_CYCLES_CACHE[cache_key] = {
                        "dedup_sig": dedup_sig,
                        "fp": fp,
                        "closed_cycles": [dict(c) for c in closed_cycles],
                    }

    cycles: list[dict[str, Any]] = list(closed_cycles)

    qs_rows = quota_state
    if qs_rows is None:
        try:
            qs_rows = get_quota_state(conn)
        except Exception:
            qs_rows = []

    qs_entry = None
    for row in qs_rows or []:
        row_bid = (
            str(row.get("bucket_id") or row.get("bucketId") or "")
            .strip()
            .lower()
            .replace("_", "-")
        )
        if row_bid == bid:
            qs_entry = row
            break

    active_cap = _get_default_capacity(bid)
    if qs_entry is not None:
        raw_active = qs_entry.get("calibrated_capacity")
        try:
            cand = float(raw_active) if raw_active is not None else 0.0
            if math.isfinite(cand) and cand > 0:
                active_cap = cand
        except (ValueError, TypeError):
            pass
    active_cap = round(max(min_cap, min(max_cap, active_cap)), 2)

    active_start: datetime | None = None
    if dedup:
        active_start = dedup[-1]["reset_dt"]
    elif qs_entry is not None:
        rt_dt = _to_utc_datetime(qs_entry.get("reset_time"))
        if rt_dt is not None:
            active_start = rt_dt - timedelta(days=7)

    if active_start is not None:
        cycles.append(
            {
                "start": active_start,
                "end": None,
                "capacity": active_cap,
                "is_active": True,
            }
        )

    return cycles


def get_capacity_for_timestamp(
    cycles: list[dict[str, Any]],
    dt_utc: datetime,
    fallback: float,
) -> float:
    """Resolves the weekly capacity in effect at ``dt_utc`` from cycle records."""
    if not cycles:
        return fallback
    for c in cycles:
        start = c.get("start")
        end = c.get("end")
        if start is None:
            continue
        if end is None:
            if dt_utc >= start:
                return float(c["capacity"])
        elif start <= dt_utc < end:
            return float(c["capacity"])
    # Before the earliest recorded cycle: use the earliest measured cycle
    # rather than distorting history with a newer active cycle's capacity.
    return float(cycles[0]["capacity"])


def _quota_rows_differ(
    rows_to_upsert: list[dict[str, Any]],
    cached_rows: list[dict[str, Any]],
    cached_by_id: dict[str, dict[str, Any]],
) -> bool:
    """Returns True if new quota rows differ materially from cached rows."""
    if not cached_rows or len(rows_to_upsert) != len(cached_rows):
        return True
    for new_r in rows_to_upsert:
        bid = str(new_r.get("bucket_id") or "").strip().lower()
        old_r = cached_by_id.get(bid)
        if old_r is None:
            return True
        try:
            new_rem = float(new_r.get("remaining_fraction", 0.0))
            old_rem = float(old_r.get("remaining_fraction", 0.0))
            if (
                not math.isfinite(new_rem)
                or not math.isfinite(old_rem)
                or abs(new_rem - old_rem) > 1e-4
            ):
                return True
        except (ValueError, TypeError):
            return True

        new_reset = str(new_r.get("reset_time", "") or "").strip()
        old_reset = str(old_r.get("reset_time", "") or "").strip()
        if new_reset != old_reset:
            return True

        try:
            new_cap = float(new_r.get("calibrated_capacity", 0.0))
            old_cap = float(old_r.get("calibrated_capacity", 0.0))
            if (
                not math.isfinite(new_cap)
                or not math.isfinite(old_cap)
                or abs(new_cap - old_cap) > 1e-2
            ):
                return True
        except (ValueError, TypeError):
            return True
    return False


def sync_and_get_quota_state(
    conn: sqlite3.Connection | None = None,
    force_refresh: bool = False,
    ttl_seconds: int | None = None,
    ls_fetcher: Any = None,
    recalibrate: bool = False,
) -> QuotaStateList:
    """
    Checks cached quota_state from db. If cached rows exist, are younger than TTL (60s),
    and not force_refresh/recalibrate, returns them.
    Otherwise attempts discovery and RPC fetch under a single-flight lock.
    If fetch succeeds, calibrates capacity (bypassing EMA when recalibrate=True) and upserts
    into quota_state only if remaining_fraction, reset_time, or calibrated_capacity changed (write suppression).
    If fetch fails, returns cached rows (even if expired) or synthesizes fallback rows.
    """
    if conn is None:
        from context_monitor.db import get_db_connection

        with get_db_connection() as managed_conn:
            return sync_and_get_quota_state(
                conn=managed_conn,
                force_refresh=force_refresh,
                ttl_seconds=ttl_seconds,
                ls_fetcher=ls_fetcher,
                recalibrate=recalibrate,
            )

    if ttl_seconds is None:
        ttl_seconds = get_quota_cache_ttl()

    db_path = _extract_db_path(conn)
    cache_key = db_path if db_path else f"conn_{id(conn)}"

    try:
        cached_rows = get_quota_state(conn)
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower():
            return QuotaStateList([])
        raise

    def _check_freshness(rows):
        if not rows:
            return False
        if ls_fetcher is None:
            last_sync = _LAST_QUOTA_SYNC_TIMES.get(cache_key)
            if last_sync is not None and (time.monotonic() - last_sync) < ttl_seconds:
                return True
        now = datetime.now(timezone.utc)
        for r in rows:
            fetched_at_str = r.get("fetched_at") or r.get("updated_at")
            if not fetched_at_str:
                return False
            fetched_dt = _to_utc_datetime(fetched_at_str)
            if fetched_dt is None or (now - fetched_dt).total_seconds() > ttl_seconds:
                return False
            reset_str = r.get("reset_time") or r.get("resetTime")
            if reset_str:
                reset_dt = _to_utc_datetime(reset_str)
                if reset_dt is not None and reset_dt <= now and fetched_dt < reset_dt:
                    return False
        return True

    if not force_refresh and not recalibrate and _check_freshness(cached_rows):
        return QuotaStateList(cached_rows)

    global _CACHED_LS_CREDS
    with _QUOTA_SYNC_LOCK:
        # Double-check freshness under lock
        try:
            cached_rows = get_quota_state(conn)
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc).lower():
                return QuotaStateList([])
            raise
        if not force_refresh and not recalibrate and _check_freshness(cached_rows):
            return QuotaStateList(cached_rows)

        raw_payload = None
        if ls_fetcher is not None:
            try:
                raw_payload = ls_fetcher()
            except Exception:
                raw_payload = None
        else:
            try:
                port, token = discover_language_server_credentials(force_refresh=force_refresh)
                if port and token:
                    raw_payload = fetch_raw_quota_summary(port, token)
                    if raw_payload is None:
                        with _LS_CREDS_LOCK:
                            _CACHED_LS_CREDS = (None, None, 0.0)
            except Exception:
                raw_payload = None

        if raw_payload and isinstance(raw_payload, dict):
            _LAST_QUOTA_SYNC_TIMES[cache_key] = time.monotonic()
            response_data = (
                raw_payload.get("response")
                if isinstance(raw_payload.get("response"), dict)
                else raw_payload
            )
            groups = response_data.get("groups", [])
            now_iso = datetime.now(timezone.utc).isoformat()
            parsed_buckets: list[dict[str, Any]] = []

            for grp in groups:
                if not isinstance(grp, dict):
                    continue
                group_name = grp.get("displayName") or grp.get("group_name", "")
                for b in grp.get("buckets", []):
                    if not isinstance(b, dict):
                        continue
                    bucket_id = b.get("bucketId") or b.get("bucket_id")
                    if not bucket_id:
                        continue
                    window = b.get("window", "")
                    raw_rem = (
                        b.get("remainingFraction")
                        if b.get("remainingFraction") is not None
                        else b.get("remaining_fraction", 1.0)
                    )
                    try:
                        rem_frac = float(raw_rem) if raw_rem is not None else 1.0
                    except (ValueError, TypeError):
                        rem_frac = 1.0
                    reset_time = b.get("resetTime") or b.get("reset_time") or ""
                    parsed_buckets.append(
                        {
                            "bucket_id": bucket_id,
                            "group_name": group_name,
                            "window": window,
                            "remaining_fraction": rem_frac,
                            "reset_time": reset_time,
                            "fetched_at": now_iso,
                        }
                    )

            if parsed_buckets:
                started_tx = False
                if not getattr(conn, "in_transaction", False):
                    try:
                        conn.execute("BEGIN IMMEDIATE")
                        started_tx = True
                    except sqlite3.OperationalError:
                        started_tx = False

                try:
                    cached_rows = get_quota_state(conn)
                    cached_by_id = {
                        (r.get("bucket_id") or r.get("bucketId") or "").strip().lower(): r
                        for r in cached_rows
                    }

                    detected_events: list[dict[str, Any]] = []
                    for pb in parsed_buckets:
                        bid = str(pb.get("bucket_id") or "").strip().lower()
                        old_r = cached_by_id.get(bid)
                        ev = detect_quota_reset_event(
                            old_r,
                            pb,
                            detected_at=now_iso,
                            source="python",
                        )
                        if ev is not None:
                            detected_events.append(ev)

                    if detected_events:
                        try:
                            insert_quota_reset_events(conn, detected_events)
                        except sqlite3.OperationalError as exc:
                            if "no such table" not in str(exc).lower():
                                raise

                    rows_to_upsert: list[dict[str, Any]] = []
                    for pb in parsed_buckets:
                        bucket_id = pb["bucket_id"]
                        rem_frac = pb["remaining_fraction"]
                        reset_time = pb["reset_time"]
                        fallback_cap = _get_default_capacity(bucket_id)
                        calibrated = calibrate_capacity(
                            conn=conn,
                            bucket_id=bucket_id,
                            remaining_fraction=rem_frac,
                            reset_time=reset_time,
                            fallback_capacity=fallback_cap,
                            ignore_prior=recalibrate,
                        )
                        rows_to_upsert.append(
                            {
                                "bucket_id": bucket_id,
                                "group_name": pb["group_name"],
                                "window": pb["window"],
                                "remaining_fraction": rem_frac,
                                "reset_time": reset_time,
                                "calibrated_capacity": calibrated,
                                "fetched_at": now_iso,
                            }
                        )

                    should_write = bool(detected_events) or _quota_rows_differ(
                        rows_to_upsert, cached_rows, cached_by_id
                    )

                    if should_write:
                        upsert_quota_state(conn, rows_to_upsert)
                        if started_tx and getattr(conn, "in_transaction", False):
                            conn.commit()
                        fresh_rows = get_quota_state(conn)
                        return QuotaStateList(fresh_rows)
                    else:
                        if started_tx and getattr(conn, "in_transaction", False):
                            conn.commit()
                        return QuotaStateList(cached_rows)
                except Exception:
                    if started_tx and getattr(conn, "in_transaction", False):
                        try:
                            conn.rollback()
                        except Exception:
                            pass
                    raise
        elif ls_fetcher is None:
            _LAST_QUOTA_SYNC_TIMES[cache_key] = (
                time.monotonic()
                - max(0.0, ttl_seconds - _LS_NEGATIVE_CACHE_TTL_SECONDS)
            )

        if cached_rows:
            return QuotaStateList(cached_rows)

    # Synthesize fallback rows if no cache exists
    now_iso = datetime.now(timezone.utc).isoformat()
    fallback_rows = [
        {
            "bucket_id": "gemini-weekly",
            "group_name": "Gemini Models",
            "window": "weekly",
            "remaining_fraction": 1.0,
            "reset_time": "",
            "calibrated_capacity": get_gemini_weekly_capacity(),
            "fetched_at": now_iso,
        },
        {
            "bucket_id": "gemini-5h",
            "group_name": "Gemini Models",
            "window": "5h",
            "remaining_fraction": 1.0,
            "reset_time": "",
            "calibrated_capacity": get_gemini_5h_capacity(),
            "fetched_at": now_iso,
        },
        {
            "bucket_id": "3p-weekly",
            "group_name": "Claude and GPT models",
            "window": "weekly",
            "remaining_fraction": 1.0,
            "reset_time": "",
            "calibrated_capacity": get_3p_weekly_capacity(),
            "fetched_at": now_iso,
        },
        {
            "bucket_id": "3p-5h",
            "group_name": "Claude and GPT models",
            "window": "5h",
            "remaining_fraction": 1.0,
            "reset_time": "",
            "calibrated_capacity": get_3p_5h_capacity(),
            "fetched_at": now_iso,
        },
    ]
    try:
        upsert_quota_state(conn, fallback_rows)
        fresh_rows = get_quota_state(conn)
        if fresh_rows:
            return QuotaStateList(fresh_rows)
    except Exception:
        pass
    return QuotaStateList(fallback_rows)


def _classify_pacing_status(projected_pct: float) -> str:
    """Classifies projected end-of-window consumption into pacing status."""
    if projected_pct <= 80.0:
        return "on_track"
    elif projected_pct <= 100.0:
        return "moderate"
    return "exceeding"


def _integrate_profile_weight(
    weights: list[list[float]],
    start_dt: datetime | str | None,
    end_dt: datetime | str | None,
) -> float:
    """
    Integrates hourly weights over interval [start_dt, end_dt] with sub-hour precision.
    Boundary partial hours are weighted by elapsed overlap seconds (delta_t / 3600.0).
    """
    if (
        not weights
        or not isinstance(weights, (list, tuple))
        or len(weights) != 7
        or any(not isinstance(r, (list, tuple)) or len(r) != 24 for r in weights)
    ):
        return 0.0

    start = _to_utc_datetime(start_dt)
    end = _to_utc_datetime(end_dt)
    if start is None or end is None or start >= end:
        return 0.0

    cur = start
    total_weight = 0.0

    while cur < end:
        next_hour = cur.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
        segment_end = min(next_hour, end)
        delta_sec = (segment_end - cur).total_seconds()
        frac_hour = delta_sec / 3600.0

        d = cur.weekday()
        h = cur.hour
        if 0 <= d < 7 and 0 <= h < 24:
            total_weight += frac_hour * float(weights[d][h])

        cur = segment_end

    return total_weight


def _estimate_hours_until_exhaustion_weighted(
    weights: list[list[float]],
    now_dt: datetime | str | None,
    needed_weight: float,
    max_hours: float = 336.0,
) -> float | None:
    """
    Steps forward from now_dt hour-by-hour accumulating hourly weights until
    needed_weight is reached, returning estimated wall-clock hours (or None if
    exhaustion exceeds max_hours).
    """
    if (
        not weights
        or not isinstance(weights, (list, tuple))
        or len(weights) != 7
        or any(not isinstance(r, (list, tuple)) or len(r) != 24 for r in weights)
    ):
        return None

    now = _to_utc_datetime(now_dt)
    if now is None:
        return None

    try:
        w_needed = float(needed_weight)
        if math.isnan(w_needed) or math.isinf(w_needed):
            return None
    except (ValueError, TypeError):
        return None

    if w_needed <= 0.0:
        return 0.0

    try:
        eff_max_hours = float(max_hours)
        if math.isnan(eff_max_hours) or eff_max_hours <= 0:
            return None
    except (ValueError, TypeError):
        return None

    cur = now
    accumulated_weight = 0.0
    max_seconds = eff_max_hours * 3600.0

    while True:
        elapsed_sec = (cur - now).total_seconds()
        if elapsed_sec >= max_seconds:
            return None

        next_hour = cur.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
        max_dt = now + timedelta(seconds=max_seconds)
        segment_end = min(next_hour, max_dt)
        delta_sec = (segment_end - cur).total_seconds()
        if delta_sec <= 0:
            return None

        frac_hour = delta_sec / 3600.0
        d = cur.weekday()
        h = cur.hour
        w_hour = float(weights[d][h]) if (0 <= d < 7 and 0 <= h < 24) else (1.0 / 168.0)
        seg_weight = frac_hour * w_hour

        if accumulated_weight + seg_weight >= w_needed:
            rem_weight = w_needed - accumulated_weight
            if w_hour > 0:
                frac_needed = max(0.0, min(frac_hour, rem_weight / w_hour))
                sec_needed = frac_needed * 3600.0
                total_sec = elapsed_sec + sec_needed
                return total_sec / 3600.0
            else:
                return elapsed_sec / 3600.0

        accumulated_weight += seg_weight
        cur = segment_end


def calculate_quota_pacing(
    remaining_fraction: float | None,
    reset_time_iso: str | None,
    window_hours: float = 168.0,
    calibrated_capacity: float = 672.0,
    now: datetime | None = None,
    activity_profile: dict[str, Any] | list[list[float]] | None = None,
    *,
    conn: sqlite3.Connection | None = None,
    db_path: Path | str | None = None,
    billed_tokens: int | None = None,
    est_tokens: int | None = None,
    bucket_id: str | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """
    Calculates quota pacing, burn rate, and projected end-of-window consumption.

    Args:
        remaining_fraction: Fraction of quota remaining in current cycle (0.0 to 1.0).
        reset_time_iso: ISO-8601 UTC reset timestamp.
        window_hours: Cycle duration in hours (e.g., 168.0 for weekly, 5.0 for 5h).
        calibrated_capacity: Calibrated compute capacity in dollars for the window.
        now: Optional reference datetime (defaults to current UTC time).
        activity_profile: Optional 7x24 empirical activity matrix or profile dict.

    Returns:
        dict containing:
            used_pct: Percentage of quota consumed so far.
            projected_pct: Projected percentage consumption at window reset.
            projected_cost: Projected dollar cost consumed at window reset.
            burn_rate_pct_per_hour: Current burn rate in % per hour.
            elapsed_hours: Hours elapsed since current cycle began.
            remaining_hours: Hours remaining until cycle reset.
            status: 'calibrating' | 'on_track' | 'moderate' | 'exceeding'.
            hours_until_exhaustion: Estimated hours until 100% quota exhausted, or None.
            days_until_exhaustion: Estimated days until 100% quota exhausted, or None.
            is_calibrating: True if within early-cycle guard window.
            elapsed_activity_pct: Percentage of expected window activity elapsed.
            linear_projected_pct: Unweighted wall-clock projection for comparison.
            weighting_mode: 'activity_weighted' or 'linear'.
    """
    try:
        rem_val = float(remaining_fraction) if remaining_fraction is not None else 1.0
        if math.isnan(rem_val) or math.isinf(rem_val):
            rem_val = 1.0
    except (ValueError, TypeError):
        rem_val = 1.0
    rem_val = max(0.0, min(1.0, rem_val))
    used_fraction = 1.0 - rem_val
    used_pct = round(used_fraction * 100.0, 2)

    try:
        cap = float(calibrated_capacity) if calibrated_capacity is not None else 672.0
        if math.isnan(cap) or math.isinf(cap) or cap <= 0:
            cap = 672.0
    except (ValueError, TypeError):
        cap = 672.0

    try:
        eff_window = float(window_hours) if window_hours is not None else 168.0
    except (ValueError, TypeError):
        eff_window = 168.0
    if eff_window <= 0:
        eff_window = 168.0

    now_dt = _to_utc_datetime(now, default_now=True)

    has_valid_reset = False
    remaining_hours = eff_window
    reset_dt = _to_utc_datetime(reset_time_iso)
    if reset_dt is not None:
        diff_sec = (reset_dt - now_dt).total_seconds()
        remaining_hours = max(0.0, diff_sec / 3600.0)
        has_valid_reset = True

    if not has_valid_reset:
        elapsed_hours = 0.0
        elapsed_fraction = 0.0
    else:
        elapsed_hours = max(0.0, min(eff_window, eff_window - remaining_hours))
        elapsed_fraction = elapsed_hours / eff_window if eff_window > 0 else 0.0

    # Early-cycle safety guard (proportional to window length: min(2.5h, 10% of window)
    # or elapsed_fraction < 0.015, or missing reset time)
    min_elapsed_hours = min(2.5, eff_window * 0.1)
    is_calibrating = (
        (not has_valid_reset)
        or (elapsed_hours < min_elapsed_hours)
        or (elapsed_fraction < 0.015)
    )

    burn_rate_pct_per_hour = (
        round(used_pct / elapsed_hours, 4) if elapsed_hours > 0 else 0.0
    )

    # Linear baseline projection
    if is_calibrating or elapsed_fraction <= 0:
        linear_projected_pct = used_pct
    else:
        linear_projected_pct = round((used_fraction / elapsed_fraction) * 100.0, 2)

    # Activity profile weighting
    weights, _ = normalize_activity_profile(activity_profile)
    use_activity_weights = False
    f_activity = 0.0
    w_elapsed = 0.0

    if weights is not None and has_valid_reset and reset_dt is not None:
        start_dt = reset_dt - timedelta(hours=eff_window)
        clamped_now = max(start_dt, min(reset_dt, now_dt))
        w_elapsed = _integrate_profile_weight(weights, start_dt, clamped_now)
        w_remaining = _integrate_profile_weight(weights, clamped_now, reset_dt)
        w_window = w_elapsed + w_remaining
        if w_window > 0 and w_elapsed > 0:
            f_activity = min(1.0, max(0.0, w_elapsed / w_window))
            use_activity_weights = True

    if use_activity_weights and weights is not None and reset_dt is not None:
        weighting_mode = "activity_weighted"
        elapsed_activity_pct = round(f_activity * 100.0, 2)
        if is_calibrating:
            projected_pct = used_pct
            status = "calibrating"
            hours_until_exhaustion = None
            days_until_exhaustion = None
        else:
            projected_pct = round((used_fraction / f_activity) * 100.0, 2)
            status = _classify_pacing_status(projected_pct)

            if projected_pct > 100.0 and used_fraction > 0:
                w_needed = (1.0 - used_fraction) * (w_elapsed / used_fraction)
                est_hours = _estimate_hours_until_exhaustion_weighted(
                    weights, clamped_now, w_needed
                )
                if est_hours is not None:
                    hours_until_exhaustion = round(est_hours, 1)
                    days_until_exhaustion = round(hours_until_exhaustion / 24.0, 1)
                else:
                    hours_until_exhaustion = None
                    days_until_exhaustion = None
            else:
                hours_until_exhaustion = None
                days_until_exhaustion = None
    else:
        weighting_mode = "linear"
        elapsed_activity_pct = round(elapsed_fraction * 100.0, 2)
        if is_calibrating:
            projected_pct = used_pct
            status = "calibrating"
            hours_until_exhaustion = None
            days_until_exhaustion = None
        else:
            projected_pct = linear_projected_pct
            status = _classify_pacing_status(projected_pct)

            if projected_pct > 100.0 and burn_rate_pct_per_hour > 0:
                rem_quota_pct = max(0.0, 100.0 - used_pct)
                hours_until_exhaustion = round(
                    rem_quota_pct / burn_rate_pct_per_hour, 1
                )
                days_until_exhaustion = round(hours_until_exhaustion / 24.0, 1)
            else:
                hours_until_exhaustion = None
                days_until_exhaustion = None

    projected_cost = round((projected_pct / 100.0) * cap, 2)

    eff_billed = 0
    eff_est = 0
    if billed_tokens is not None or est_tokens is not None:
        try:
            b_f = float(billed_tokens or 0)
            eff_billed = 0 if math.isnan(b_f) or math.isinf(b_f) or b_f <= 0 else max(0, int(b_f))
        except (ValueError, TypeError, OverflowError):
            eff_billed = 0
        try:
            e_f = float(est_tokens or 0)
            eff_est = 0 if math.isnan(e_f) or math.isinf(e_f) or e_f <= 0 else max(0, int(e_f))
        except (ValueError, TypeError, OverflowError):
            eff_est = 0
    elif conn is not None or db_path is not None:
        def _query_tokens(db_conn: sqlite3.Connection) -> tuple[int, int]:
            if reset_dt is not None:
                start_win = max(
                    reset_dt - timedelta(hours=eff_window),
                    now_dt - timedelta(hours=eff_window),
                )
            else:
                start_win = now_dt - timedelta(hours=elapsed_hours if elapsed_hours > 0 else eff_window)
            start_iso = start_win.strftime("%Y-%m-%dT%H:%M:%S")
            end_iso = now_dt.strftime("%Y-%m-%dT%H:%M:%S")
            idx_start = start_iso[:10]
            idx_end = end_iso + "z"
            b_tok = 0
            e_tok = 0
            bid_lower = (bucket_id or "").lower()
            is_3p_bucket = bucket_id is not None and any(
                k in bid_lower for k in ("3p", "claude", "gpt")
            )
            try:
                cur = db_conn.execute(
                    f"""
                    SELECT model_name,
                           COALESCE(est_tokens, 0),
                           COALESCE(billed_input_tokens, 0) + COALESCE(billed_output_tokens, 0)
                    FROM steps
                    WHERE created_at IS NOT NULL AND created_at != ''
                      AND created_at >= ?
                      AND created_at <= ?
                      AND substr(replace(created_at, ' ', 'T'), 1, 19) >= ?
                      AND substr(replace(created_at, ' ', 'T'), 1, 19) <= ?
                      {non_inherited_sql(db_conn, "steps")}
                    """,
                    (idx_start, idx_end, start_iso, end_iso),
                )
                for row in cur.fetchall():
                    m = row[0] or ""
                    pkey = get_pricing_key(m)
                    s_is_3p = is_3p_pricing_key(pkey)
                    if bucket_id is not None:
                        if is_3p_bucket and not s_is_3p:
                            continue
                        if not is_3p_bucket and s_is_3p:
                            continue
                    e_tok += int(row[1] or 0)
                    b_tok += int(row[2] or 0)
            except Exception:
                pass
            if b_tok == 0 and e_tok == 0:
                try:
                    if db_conn.execute(
                        "SELECT 1 FROM steps WHERE created_at IS NOT NULL AND created_at != '' LIMIT 1"
                    ).fetchone():
                        from context_monitor.db import ensure_rollups_synced

                        ensure_rollups_synced(db_conn)
                    start_h = start_win.strftime("%Y-%m-%dT%H")
                    end_h = now_dt.strftime("%Y-%m-%dT%H")
                    if bucket_id is not None:
                        join_sql = """
                            SELECT SUM(h.est_tokens), SUM(h.billed_tokens)
                            FROM hourly_step_rollups h
                            JOIN conversations c ON h.conversation_id = c.id
                            WHERE h.hour_key >= ? AND h.hour_key <= ?
                        """
                        params = [start_h, end_h]
                        three_p_cond = (
                            "(LOWER(c.model_name) LIKE '%claude%'"
                            " OR LOWER(c.model_name) LIKE '%sonnet%'"
                            " OR LOWER(c.model_name) LIKE '%opus%'"
                            " OR LOWER(c.model_name) LIKE '%haiku%'"
                            " OR LOWER(c.model_name) LIKE '%gpt%'"
                            " OR LOWER(c.model_name) LIKE '%o1%'"
                            " OR LOWER(c.model_name) LIKE '%o3%')"
                        )
                        if is_3p_bucket:
                            join_sql += f" AND {three_p_cond}"
                        else:
                            join_sql += f" AND (c.model_name IS NULL OR NOT {three_p_cond})"
                        cur = db_conn.execute(join_sql, params)
                    else:
                        cur = db_conn.execute(
                            """
                            SELECT SUM(est_tokens), SUM(billed_tokens)
                            FROM hourly_step_rollups
                            WHERE hour_key >= ? AND hour_key <= ?
                            """,
                            (start_h, end_h),
                        )
                    r = cur.fetchone()
                    if r and r[1] is not None:
                        e_tok = int(r[0] or 0)
                        b_tok = int(r[1] or 0)
                except Exception:
                    pass
            return b_tok, e_tok

        if conn is not None:
            eff_billed, eff_est = _query_tokens(conn)
        elif db_path is not None:
            try:
                with get_db_connection(db_path) as local_conn:
                    eff_billed, eff_est = _query_tokens(local_conn)
            except Exception:
                pass

    if elapsed_hours > 0 and (eff_billed > 0 or eff_est > 0):
        # Denominator clamped to minimum 60s (1 min = 1/60 hr) to guard against sub-minute rate spikes
        eff_hours = max(elapsed_hours, 1.0 / 60.0)
        billed_tph = round(eff_billed / eff_hours, 2)
        est_tph = round(eff_est / eff_hours, 2)
        billed_tpm = round(billed_tph / 60.0, 2)
    else:
        billed_tph = 0.0
        est_tph = 0.0
        billed_tpm = 0.0

    return {
        "used_pct": used_pct,
        "projected_pct": projected_pct,
        "projected_cost": projected_cost,
        "burn_rate_pct_per_hour": burn_rate_pct_per_hour,
        "elapsed_hours": round(elapsed_hours, 2),
        "remaining_hours": round(remaining_hours, 2),
        "status": status,
        "hours_until_exhaustion": hours_until_exhaustion,
        "days_until_exhaustion": days_until_exhaustion,
        "is_calibrating": is_calibrating,
        "elapsed_activity_pct": elapsed_activity_pct,
        "linear_projected_pct": linear_projected_pct,
        "weighting_mode": weighting_mode,
        "billed_tph": billed_tph,
        "est_tph": est_tph,
        "billed_tpm": billed_tpm,
    }


def calculate_quota_metrics(
    turn_cost: float = 0.0,
    thread_cost: float = 0.0,
    quota_state: list[dict] | dict[str, dict] | None = None,
    model_name: str | None = None,
    *,
    billed_cost: float | None = None,
    session_cost: float | None = None,
    now: datetime | None = None,
    activity_profile: dict[str, Any] | list[list[float]] | None = None,
    **kwargs,
) -> dict[str, Any]:
    """
    Calculates percentage of weekly and 5-hour quota consumed by a turn and thread.

    Supports multiple calling conventions:
    1. calculate_quota_metrics(turn_cost: float, thread_cost: float, quota_state: list[dict])
    2. calculate_quota_metrics(billed_cost: float, model_name: str, quota_state: dict[str, dict])
    3. Keyword arguments: billed_cost=..., model_name=..., quota_state=...

    Returns:
        dict containing per-bucket metrics ('gemini-weekly', 'gemini-5h', '3p-weekly', '3p-5h')
        as well as top-level convenience keys ('weekly_pct', 'five_hour_pct', 'weekly_remaining_pct', etc.)
    """
    eff_now = now if now is not None else kwargs.get("now")
    eff_activity_profile = (
        activity_profile
        if activity_profile is not None
        else kwargs.get("activity_profile")
    )

    if "thread_cost_or_model" in kwargs:
        tcom = kwargs["thread_cost_or_model"]
        if isinstance(tcom, str):
            model_name = tcom
        else:
            thread_cost = float(tcom)

    if billed_cost is not None:
        turn_cost = billed_cost

    eff_model = model_name or "Gemini 3.8 Flash (High)"
    if isinstance(thread_cost, str):
        eff_model = thread_cost
        billed_val = float(turn_cost)
        eff_thread_cost = session_cost if session_cost is not None else billed_val
    else:
        billed_val = float(turn_cost)
        if session_cost is not None:
            eff_thread_cost = float(session_cost)
        elif thread_cost != 0.0:
            eff_thread_cost = float(thread_cost)
        elif billed_cost is not None:
            eff_thread_cost = billed_val
        else:
            eff_thread_cost = float(thread_cost)

    if isinstance(quota_state, str):
        eff_model = quota_state
        quota_state = None

    if "model_name" in kwargs and kwargs["model_name"]:
        eff_model = kwargs["model_name"]

    state_by_bucket: dict[str, dict] = {}
    if quota_state is not None:
        if isinstance(quota_state, dict):
            state_by_bucket = quota_state
        elif isinstance(quota_state, list):
            for item in quota_state:
                if isinstance(item, dict):
                    bid = item.get("bucket_id") or item.get("bucketId")
                    if bid:
                        state_by_bucket[bid] = item

    standard_buckets = ["gemini-weekly", "gemini-5h", "3p-weekly", "3p-5h"]
    bucket_metrics = {}

    for bid in standard_buckets:
        b = state_by_bucket.get(bid, {})
        cap_val = (
            b.get("calibrated_capacity")
            if b.get("calibrated_capacity") is not None
            else b.get("calibratedCapacity")
        )
        cap = float(cap_val or _get_default_capacity(bid))
        rem_frac_val = (
            b.get("remaining_fraction")
            if b.get("remaining_fraction") is not None
            else b.get("remainingFraction", 1.0)
        )
        rem_frac = float(rem_frac_val if rem_frac_val is not None else 1.0)
        rem_pct = round(rem_frac * 100.0, 2)
        r_time = str(b.get("reset_time") or b.get("resetTime") or "")

        t_pct = round((billed_val / cap) * 100.0, 4) if cap > 0 else 0.0
        th_pct = round((eff_thread_cost / cap) * 100.0, 4) if cap > 0 else 0.0

        is_5h = "5h" in bid
        w_hours = 5.0 if is_5h else 168.0
        is_expired = is_reset_expired(r_time, now=eff_now)
        est_rem_pct: float | None = None
        if is_expired and kwargs.get("conn") is not None and cap > 0:
            eff_now_dt = _to_utc_datetime(eff_now, default_now=True) or datetime.now(
                timezone.utc
            )
            est_cost = _sum_window_billed_cost(
                kwargs["conn"],
                eff_now_dt - timedelta(hours=w_hours),
                eff_now_dt,
                is_3p=("3p" in bid),
            )
            if est_cost is not None:
                est_rem_pct = round(max(0.0, 100.0 - (est_cost / cap) * 100.0), 1)
        pacing = calculate_quota_pacing(
            remaining_fraction=rem_frac,
            reset_time_iso=r_time,
            window_hours=w_hours,
            calibrated_capacity=cap,
            now=eff_now,
            activity_profile=eff_activity_profile,
            conn=kwargs.get("conn"),
            db_path=kwargs.get("db_path"),
            billed_tokens=kwargs.get("billed_tokens"),
            est_tokens=kwargs.get("est_tokens"),
            bucket_id=bid,
        )

        bucket_metrics[bid] = {
            "turn_pct": t_pct,
            "thread_pct": th_pct,
            "quota_remaining_pct": rem_pct,
            "reset_time": r_time,
            "calibrated_capacity": cap,
            "reset_countdown": format_reset_countdown(r_time, now=eff_now),
            "is_expired": is_expired,
            "estimated_remaining_pct": est_rem_pct,
            "pacing": pacing,
            "billed_tph": pacing.get("billed_tph", 0.0),
            "est_tph": pacing.get("est_tph", 0.0),
            "billed_tpm": pacing.get("billed_tpm", 0.0),
        }

    pkey = get_pricing_key(eff_model)
    is_3p = is_3p_pricing_key(pkey)
    prefix = "3p" if is_3p else "gemini"

    weekly_key = f"{prefix}-weekly"
    five_h_key = f"{prefix}-5h"

    weekly_m = bucket_metrics[weekly_key]
    five_h_m = bucket_metrics[five_h_key]
    weekly_pacing = weekly_m["pacing"]
    five_h_pacing = five_h_m["pacing"]

    result: dict[str, Any] = {
        # Bucket-keyed dictionaries (gemini-weekly, gemini-5h, 3p-weekly, 3p-5h)
        "gemini-weekly": bucket_metrics["gemini-weekly"],
        "gemini-5h": bucket_metrics["gemini-5h"],
        "3p-weekly": bucket_metrics["3p-weekly"],
        "3p-5h": bucket_metrics["3p-5h"],
        # Model-routed top-level convenience metrics
        "model_name": eff_model,
        "pricing_key": pkey,
        "bucket_prefix": prefix,
        "turn_pct": weekly_m["turn_pct"],
        "thread_pct": weekly_m["thread_pct"],
        "weekly_pct": weekly_m["turn_pct"],
        "five_hour_pct": five_h_m["turn_pct"],
        "thread_weekly_pct": weekly_m["thread_pct"],
        "thread_5h_pct": five_h_m["thread_pct"],
        "session_weekly_pct": weekly_m["thread_pct"],
        "session_5h_pct": five_h_m["thread_pct"],
        "weekly_remaining_pct": weekly_m["quota_remaining_pct"],
        "five_hour_remaining_pct": five_h_m["quota_remaining_pct"],
        "weekly_reset_time": weekly_m["reset_time"],
        "five_hour_reset_time": five_h_m["reset_time"],
        "weekly_reset_countdown": weekly_m["reset_countdown"],
        "five_hour_reset_countdown": five_h_m["reset_countdown"],
        "weekly_is_expired": weekly_m["is_expired"],
        "five_hour_is_expired": five_h_m["is_expired"],
        "weekly_estimated_remaining_pct": weekly_m["estimated_remaining_pct"],
        "five_hour_estimated_remaining_pct": five_h_m["estimated_remaining_pct"],
        "calibrated_weekly_capacity": weekly_m["calibrated_capacity"],
        "calibrated_5h_capacity": five_h_m["calibrated_capacity"],
        # Pacing and projection metrics
        "weekly_pacing": weekly_pacing,
        "five_hour_pacing": five_h_pacing,
        "projected_weekly_pct": weekly_pacing["projected_pct"],
        "projected_weekly_cost": weekly_pacing["projected_cost"],
        "pacing_status": weekly_pacing["status"],
        "projected_5h_pct": five_h_pacing["projected_pct"],
        "weekly_billed_tph": weekly_pacing.get("billed_tph", 0.0),
        "weekly_billed_tpm": weekly_pacing.get("billed_tpm", 0.0),
        "weekly_est_tph": weekly_pacing.get("est_tph", 0.0),
        "five_hour_billed_tph": five_h_pacing.get("billed_tph", 0.0),
        "five_hour_billed_tpm": five_h_pacing.get("billed_tpm", 0.0),
        "five_hour_est_tph": five_h_pacing.get("est_tph", 0.0),
    }
    return result


def format_reset_countdown(
    reset_time_iso: str | datetime | None, now: datetime | str | None = None
) -> str:
    """
    Formats ISO-8601 UTC reset timestamp into human-readable countdown:
    e.g., '6d 8h', '4h 19m', '45m', or '0m'.
    """
    reset_dt = _to_utc_datetime(reset_time_iso)
    if reset_dt is None:
        return ""
    try:
        now_dt = _to_utc_datetime(now, default_now=True)

        diff_seconds = int((reset_dt - now_dt).total_seconds())
        if diff_seconds <= 0:
            return "0m"

        days = diff_seconds // 86400
        hours = (diff_seconds % 86400) // 3600
        minutes = (diff_seconds % 3600) // 60

        if days > 0:
            return f"{days}d {hours}h"
        if hours > 0:
            return f"{hours}h {minutes}m"
        return f"{max(1, minutes)}m"
    except Exception:
        return ""


def format_quota_pct(pct: float | None, precision: int = 2) -> str:
    """Formats percentage float as string: e.g. 0.31 -> '0.31%'."""
    try:
        val = float(pct if pct is not None else 0.0)
    except (ValueError, TypeError):
        val = 0.0
    return f"{val:.{precision}f}%"


class _ProfileCacheEntry:
    __slots__ = (
        "timestamp",
        "profile",
        "st_ino",
        "st_mtime_ns",
        "st_size",
        "wal_mtime_ns",
        "wal_size",
        "data_version",
        "total_changes",
    )

    def __init__(
        self,
        timestamp: float,
        profile: dict[str, Any],
        st_ino: int | None = None,
        st_mtime_ns: int | None = None,
        st_size: int | None = None,
        wal_mtime_ns: int | None = None,
        wal_size: int | None = None,
        data_version: int | None = None,
        total_changes: int = 0,
    ) -> None:
        self.timestamp = timestamp
        self.profile = profile
        self.st_ino = st_ino
        self.st_mtime_ns = st_mtime_ns
        self.st_size = st_size
        self.wal_mtime_ns = wal_mtime_ns
        self.wal_size = wal_size
        self.data_version = data_version
        self.total_changes = total_changes


_PROFILE_CACHE_LOCK = threading.Lock()
_PROFILE_CACHE: dict[str, _ProfileCacheEntry] = {}
PROFILE_CACHE_TTL: float = 300.0
_PROFILE_CACHE_MAX_ENTRIES: int = 256


def _extract_db_path(conn: sqlite3.Connection) -> str | None:
    try:
        rows = conn.execute("PRAGMA database_list;").fetchall()
        for row in rows:
            name = (
                row["name"] if hasattr(row, "keys") and "name" in row.keys() else row[1]
            )
            if name == "main":
                f = (
                    row["file"]
                    if hasattr(row, "keys") and "file" in row.keys()
                    else row[2]
                )
                if f and str(f).strip():
                    return str(Path(f).resolve())
    except Exception:
        pass
    return None


def _get_conn_db_fingerprint(
    conn: sqlite3.Connection, db_path: str | None
) -> tuple[int | None, int | None, int | None, int | None, int | None, int | None, int]:
    """Returns file/WAL stat, SQLite data_version, and connection total_changes fingerprint."""
    c_ino = c_mtime_ns = c_size = c_wal_mtime_ns = c_wal_size = None
    if db_path:
        try:
            st = Path(db_path).stat()
            c_ino = st.st_ino
            c_mtime_ns = st.st_mtime_ns
            c_size = st.st_size
        except OSError:
            pass

        try:
            st_wal = Path(str(db_path) + "-wal").stat()
            c_wal_mtime_ns = st_wal.st_mtime_ns
            c_wal_size = st_wal.st_size
        except OSError:
            pass

    try:
        c_dv = conn.execute("PRAGMA data_version;").fetchone()[0]
    except Exception:
        c_dv = None

    try:
        c_tc = getattr(conn, "total_changes", 0)
    except Exception:
        c_tc = 0

    return c_ino, c_mtime_ns, c_size, c_wal_mtime_ns, c_wal_size, c_dv, c_tc


def _copy_profile(profile: dict[str, Any]) -> dict[str, Any]:
    return {
        "matrix": [row[:] for row in profile["matrix"]],
        "total_steps": int(profile["total_steps"]),
        "timezone": str(profile.get("timezone", "UTC")),
    }


def invalidate_activity_profile_cache(
    db_path: str | Path | sqlite3.Connection | None = None,
) -> None:
    """
    Invalidates the in-memory hourly activity profile cache.
    If db_path is provided (a database path or connection), invalidates entries
    for that specific database. Otherwise, invalidates the entire cache.
    """
    with _PROFILE_CACHE_LOCK:
        if db_path is not None:
            if isinstance(db_path, sqlite3.Connection):
                extracted = _extract_db_path(db_path)
                cache_key = extracted if extracted else f"conn_{id(db_path)}"
                _PROFILE_CACHE.pop(cache_key, None)
            else:
                resolved = str(Path(db_path).resolve())
                _PROFILE_CACHE.pop(resolved, None)
        else:
            _PROFILE_CACHE.clear()


def get_hourly_activity_profile(
    conn: sqlite3.Connection | None,
    force_refresh: bool = False,
) -> dict[str, Any]:
    """
    Extracts empirical 7x24 (168-hour) UTC activity profile from steps table.
    Rows 0..6 correspond to Mon..Sun; columns 0..23 correspond to UTC hours.

    Caches results in memory for up to 300 seconds per database, automatically
    invalidating when SQLite data_version changes, connection total_changes changes,
    file mtime/size/inode changes, force_refresh=True is passed, or
    invalidate_activity_profile_cache() is invoked.

    Returns:
        {"matrix": list[list[int]], "total_steps": int, "timezone": "UTC"}
    """
    empty_profile: dict[str, Any] = {
        "matrix": [[0] * 24 for _ in range(7)],
        "total_steps": 0,
        "timezone": "UTC",
    }
    if conn is None:
        return empty_profile

    # If connection is in an active uncommitted transaction, do not use or pollute
    # the shared committed cache: query conn directly and return.
    in_tx = getattr(conn, "in_transaction", False)

    db_path = _extract_db_path(conn)
    cache_key = db_path if db_path else f"conn_{id(conn)}"

    now = time.monotonic()

    (
        cur_ino,
        cur_mtime_ns,
        cur_size,
        cur_wal_mtime_ns,
        cur_wal_size,
        cur_dv,
        cur_tc,
    ) = _get_conn_db_fingerprint(conn, db_path)

    if not force_refresh and not in_tx:
        with _PROFILE_CACHE_LOCK:
            entry = _PROFILE_CACHE.get(cache_key)
            if entry is not None and (now - entry.timestamp) < PROFILE_CACHE_TTL:
                is_valid = False
                if db_path is not None:
                    file_unchanged = (
                        cur_ino == entry.st_ino
                        and cur_mtime_ns == entry.st_mtime_ns
                        and cur_size == entry.st_size
                        and cur_wal_mtime_ns == entry.wal_mtime_ns
                        and cur_wal_size == entry.wal_size
                    )
                    dv_unchanged = (
                        cur_dv is not None
                        and entry.data_version is not None
                        and cur_dv == entry.data_version
                    ) or (cur_dv is None and entry.data_version is None)
                    tc_unchanged = cur_tc == entry.total_changes
                    if file_unchanged and dv_unchanged and tc_unchanged:
                        is_valid = True
                else:
                    if cur_tc == entry.total_changes:
                        is_valid = True

                if is_valid:
                    return _copy_profile(entry.profile)

    matrix: list[list[int]] = [[0] * 24 for _ in range(7)]
    total_steps = 0
    query_success = False

    try:
        from context_monitor.db import ensure_rollups_synced

        ensure_rollups_synced(conn)
    except Exception:
        pass

    try:
        cursor = conn.execute(
            "SELECT hour_key, SUM(step_count) AS step_count "
            "FROM hourly_step_rollups "
            "WHERE hour_key IS NOT NULL AND hour_key != '' "
            "GROUP BY hour_key"
        )
        for row in cursor.fetchall():
            hour_key = row[0]
            step_count = int(row[1] or 0)
            if not hour_key or step_count <= 0:
                continue

            clean_key = str(hour_key).strip().replace(" ", "T").replace("t", "T")
            if len(clean_key) == 13:
                dt_str = clean_key + ":00:00Z"
            elif len(clean_key) == 10:
                dt_str = clean_key + "T00:00:00Z"
            else:
                dt_str = clean_key

            dt = _to_utc_datetime(dt_str)
            if dt is not None:
                d = dt.weekday()
                h = dt.hour
                if 0 <= d < 7 and 0 <= h < 24:
                    matrix[d][h] += step_count
                    total_steps += step_count
        query_success = True
    except sqlite3.OperationalError:
        # Fallback to steps table if hourly_step_rollups is unavailable
        try:
            cursor = conn.execute(
                "SELECT substr(created_at, 1, 13) AS hour_key, COUNT(*) AS step_count "
                f"FROM steps WHERE created_at IS NOT NULL AND created_at != ''{non_inherited_sql(conn, 'steps')} "
                "GROUP BY hour_key"
            )
            for row in cursor.fetchall():
                hour_key = row[0]
                step_count = int(row[1] or 0)
                if not hour_key or step_count <= 0:
                    continue

                clean_key = str(hour_key).strip().replace(" ", "T").replace("t", "T")
                if len(clean_key) == 13:
                    dt_str = clean_key + ":00:00Z"
                elif len(clean_key) == 10:
                    dt_str = clean_key + "T00:00:00Z"
                else:
                    dt_str = clean_key

                dt = _to_utc_datetime(dt_str)
                if dt is not None:
                    d = dt.weekday()
                    h = dt.hour
                    if 0 <= d < 7 and 0 <= h < 24:
                        matrix[d][h] += step_count
                        total_steps += step_count
            query_success = True
        except Exception:
            pass
    except Exception:
        pass

    fresh_profile = {
        "matrix": matrix,
        "total_steps": total_steps,
        "timezone": "UTC",
    }

    if query_success and not in_tx:
        (
            cur_ino,
            cur_mtime_ns,
            cur_size,
            cur_wal_mtime_ns,
            cur_wal_size,
            cur_dv,
            cur_tc,
        ) = _get_conn_db_fingerprint(conn, db_path)

        new_entry = _ProfileCacheEntry(
            timestamp=time.monotonic(),
            profile=fresh_profile,
            st_ino=cur_ino,
            st_mtime_ns=cur_mtime_ns,
            st_size=cur_size,
            wal_mtime_ns=cur_wal_mtime_ns,
            wal_size=cur_wal_size,
            data_version=cur_dv,
            total_changes=cur_tc,
        )

        with _PROFILE_CACHE_LOCK:
            if len(_PROFILE_CACHE) >= _PROFILE_CACHE_MAX_ENTRIES:
                oldest_key = min(
                    _PROFILE_CACHE, key=lambda k: _PROFILE_CACHE[k].timestamp
                )
                _PROFILE_CACHE.pop(oldest_key, None)
            _PROFILE_CACHE[cache_key] = new_entry

    return _copy_profile(fresh_profile)


def normalize_activity_profile(
    activity_profile: dict[str, Any] | list[list[float]] | None,
) -> tuple[list[list[float]] | None, int]:
    """
    Validates and normalizes a 7x24 activity profile with Laplace uniform-prior smoothing
    and cold-start confidence scaling.

    Args:
        activity_profile: Dict with 'matrix' (7x24) and optional 'total_steps',
                         or raw 7x24 list of lists, or None.

    Returns:
        (weights_7x24, total_steps) where weights sum to 1.0, or (None, total_steps)
        if total_steps < MIN_PROFILE_STEPS, or (None, 0) if invalid.
    """
    if activity_profile is None:
        return None, 0

    raw_matrix: Any = None
    total_steps_val: Any = None

    if isinstance(activity_profile, dict):
        raw_matrix = activity_profile.get("matrix")
        total_steps_val = activity_profile.get("total_steps")
    elif isinstance(activity_profile, list):
        raw_matrix = activity_profile
    else:
        return None, 0

    if not isinstance(raw_matrix, (list, tuple)) or len(raw_matrix) != 7:
        return None, 0

    for row in raw_matrix:
        if not isinstance(row, (list, tuple)) or len(row) != 24:
            return None, 0
        for cell in row:
            if (
                isinstance(cell, bool)
                or not isinstance(cell, (int, float))
                or math.isnan(cell)
                or math.isinf(cell)
                or cell < 0
            ):
                return None, 0

    matrix_sum = sum(sum(float(cell) for cell in row) for row in raw_matrix)

    if total_steps_val is not None:
        if isinstance(total_steps_val, bool):
            return None, 0
        try:
            t_val = float(total_steps_val)
            if math.isnan(t_val) or math.isinf(t_val) or t_val < 0:
                return None, 0
            total_steps = int(round(t_val))
        except (ValueError, TypeError):
            return None, 0
    else:
        total_steps = int(round(matrix_sum))

    if matrix_sum <= 0:
        return None, 0

    # If the input is already a normalized 7x24 weight matrix (sum approx 1.0 and all cells >= 0)
    # Exclude single-point matrices (e.g. 1.0 in a single cell and 0 elsewhere) which represent a 1-step raw count
    is_single_point_matrix = any(
        float(cell) >= 0.99 for row in raw_matrix for cell in row
    )
    if (
        abs(matrix_sum - 1.0) < 1e-4
        and all(float(cell) >= 0 for row in raw_matrix for cell in row)
        and not is_single_point_matrix
    ):
        if total_steps_val is not None and total_steps < MIN_PROFILE_STEPS:
            return None, total_steps
        norm_weights = [[float(cell) for cell in row] for row in raw_matrix]
        effective_t = (
            total_steps if total_steps >= MIN_PROFILE_STEPS else MIN_PROFILE_STEPS
        )
        return norm_weights, effective_t

    # Effective step count reflects empirical evidence in the matrix
    effective_steps = min(total_steps, int(round(matrix_sum)))
    if effective_steps < MIN_PROFILE_STEPS:
        return None, effective_steps

    # Confidence ramp: confidence_scale = min(1.0, effective_steps / 200.0)
    confidence_scale = min(1.0, effective_steps / 200.0)
    # Effective empirical weight: empirical_weight = confidence_scale * (1.0 - LAPLACE_ALPHA)
    empirical_weight = confidence_scale * (1.0 - LAPLACE_ALPHA)

    uniform_hour_weight = 1.0 / 168.0
    weights: list[list[float]] = []
    for d in range(7):
        row_weights: list[float] = []
        for h in range(24):
            empirical_share = float(raw_matrix[d][h]) / matrix_sum
            w = (
                empirical_weight * empirical_share
                + (1.0 - empirical_weight) * uniform_hour_weight
            )
            row_weights.append(w)
        weights.append(row_weights)

    return weights, effective_steps
