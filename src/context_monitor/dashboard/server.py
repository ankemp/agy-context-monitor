#!/usr/bin/env -S uv run --no-project
# /// script
# requires-python = ">=3.11"
# dependencies = ["jinja2"]
# ///
import gzip
import os
import sys
import json
import time
import sqlite3
import argparse
import webbrowser
import threading
from pathlib import Path
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs, unquote
from datetime import datetime
from jinja2 import Environment, FileSystemLoader

_src = Path(__file__).resolve().parent.parent.parent
if str(_src) not in sys.path:
    sys.path.insert(0, str(_src))

from context_monitor.db import get_db_connection, init_db  # noqa: E402
from context_monitor.dashboard import api_routes, sse_stream  # noqa: E402
from context_monitor.project import load_project_registry, resolve_project_name  # noqa: E402
from context_monitor.quota import get_cached_quota_state  # noqa: E402

DASHBOARD_DIR = Path(__file__).resolve().parent
env = Environment(loader=FileSystemLoader(DASHBOARD_DIR / "templates"))

# In-memory API response cache invalidated automatically via SQLite PRAGMA data_version
_API_CACHE_LOCK = threading.Lock()
_API_CACHE = {}
_CACHE_GENERATION: int = 0
_MONITOR_CONNS = {}
_MONITOR_INOS = {}
_LAST_DATA_VERSIONS = {}
_ACTIVE_DB = None

_INFLIGHT_LOCK = threading.Lock()
_INFLIGHT_KEYS = {}

_BG_QUOTA_LOCK = threading.Lock()
_BG_QUOTA_INFLIGHT = False
_BG_QUOTA_LAST_ATTEMPT: dict[str, float] = {}
_BG_QUOTA_COOLDOWN_SECONDS: float = 15.0


def _snapshot_quota_rows(rows: list[dict]) -> tuple:
    return tuple(
        sorted(
            (
                str(r.get("bucket_id") or ""),
                r.get("remaining_fraction"),
                r.get("reset_time"),
                r.get("calibrated_capacity"),
            )
            for r in rows
        )
    )


def trigger_background_quota_refresh(
    db_path: Path | str | None = None, *, force: bool = False
) -> bool:
    """Runs a single-flight background live quota sync and broadcasts SSE on change."""
    global _BG_QUOTA_INFLIGHT
    if db_path is None:
        return False
    resolved_key = str(Path(db_path).resolve())
    now = time.monotonic()
    with _BG_QUOTA_LOCK:
        if _BG_QUOTA_INFLIGHT:
            return False
        last = _BG_QUOTA_LAST_ATTEMPT.get(resolved_key)
        if (
            not force
            and last is not None
            and (now - last) < _BG_QUOTA_COOLDOWN_SECONDS
        ):
            return False
        _BG_QUOTA_INFLIGHT = True
        _BG_QUOTA_LAST_ATTEMPT[resolved_key] = now

    def _worker():
        global _BG_QUOTA_INFLIGHT
        try:
            conn = get_db_connection(db_path)
            try:
                from context_monitor.quota import sync_and_get_quota_state

                before_snap = _snapshot_quota_rows(get_cached_quota_state(conn))
                sync_and_get_quota_state(conn)
                after_snap = _snapshot_quota_rows(get_cached_quota_state(conn))
                changed = before_snap != after_snap
                if changed:
                    clear_api_cache()
                fresh_quota = api_routes.query_quota_data(conn, allow_live_sync=False)
            finally:
                conn.close()

            with sse_stream.SSE_LOCK:
                has_clients = bool(sse_stream.SSE_CLIENTS)
            if has_clients and (changed or force):
                sse_stream.broadcast_sse("quota_update", {"quota": fresh_quota})
        except Exception as exc:
            sys.stderr.write(f"[quota-refresh] Background sync failed: {exc}\n")
        finally:
            with _BG_QUOTA_LOCK:
                _BG_QUOTA_INFLIGHT = False

    thread = threading.Thread(target=_worker, name="bg-quota-refresh", daemon=True)
    try:
        thread.start()
    except Exception:
        with _BG_QUOTA_LOCK:
            _BG_QUOTA_INFLIGHT = False
        raise
    return True


def clear_api_cache():
    """Explicitly clears the in-memory API cache and resets tracked data versions."""
    global _ACTIVE_DB, _CACHE_GENERATION
    with _API_CACHE_LOCK:
        _API_CACHE.clear()
        _LAST_DATA_VERSIONS.clear()
        _ACTIVE_DB = None
        _CACHE_GENERATION += 1
    with _BG_QUOTA_LOCK:
        _BG_QUOTA_LAST_ATTEMPT.clear()
    with _INFLIGHT_LOCK:
        for key in list(_INFLIGHT_KEYS):
            if not _INFLIGHT_KEYS[key].locked():
                del _INFLIGHT_KEYS[key]
    try:
        from context_monitor.quota import (
            invalidate_activity_profile_cache,
            invalidate_weekly_cycle_cache,
        )

        invalidate_activity_profile_cache()
        invalidate_weekly_cycle_cache()
    except Exception:
        pass
    try:
        from context_monitor.db import invalidate_rollups_sync_cache

        invalidate_rollups_sync_cache()
    except Exception:
        pass


# Hook clear_api_cache into SSE change notification stream
sse_stream.register_change_callback(clear_api_cache)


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


def get_cached_api_response(conn, cache_key: str, compute_fn):
    global _ACTIVE_DB, _CACHE_GENERATION
    db_path = _extract_db_path(conn)

    def _resolve_target_and_check():
        global _ACTIVE_DB, _CACHE_GENERATION
        mon_conn = None
        if db_path:
            cur_ino = None
            try:
                cur_ino = Path(db_path).stat().st_ino
            except OSError:
                pass

            mon_conn = _MONITOR_CONNS.get(db_path)
            last_ino = _MONITOR_INOS.get(db_path)

            if mon_conn is not None and (cur_ino is None or cur_ino != last_ino):
                try:
                    mon_conn.close()
                except Exception:
                    pass
                mon_conn = None
                _MONITOR_CONNS.pop(db_path, None)
                _MONITOR_INOS.pop(db_path, None)
                _LAST_DATA_VERSIONS.pop(db_path, None)

            if mon_conn is None and cur_ino is not None:
                try:
                    mon_conn = sqlite3.connect(
                        db_path, timeout=30.0, check_same_thread=False
                    )
                    mon_conn.execute("PRAGMA busy_timeout = 5000;")
                    _MONITOR_CONNS[db_path] = mon_conn
                    _MONITOR_INOS[db_path] = cur_ino
                except Exception:
                    mon_conn = None

            if mon_conn is not None:
                try:
                    dv = mon_conn.execute("PRAGMA data_version;").fetchone()[0]
                except Exception:
                    try:
                        mon_conn.close()
                    except Exception:
                        pass
                    try:
                        mon_conn = sqlite3.connect(
                            db_path, timeout=30.0, check_same_thread=False
                        )
                        mon_conn.execute("PRAGMA busy_timeout = 5000;")
                        _MONITOR_CONNS[db_path] = mon_conn
                        dv = mon_conn.execute("PRAGMA data_version;").fetchone()[0]
                    except Exception:
                        dv = conn.execute("PRAGMA data_version;").fetchone()[0]
            else:
                dv = conn.execute("PRAGMA data_version;").fetchone()[0]
            target_key = db_path
        else:
            try:
                base_dv = conn.execute("PRAGMA data_version;").fetchone()[0]
                schema_v = conn.execute("PRAGMA schema_version;").fetchone()[0]
                changes = getattr(conn, "total_changes", 0)
                dv = (base_dv, schema_v, changes)
            except Exception:
                dv = id(conn)
            target_key = f"in_memory_{id(conn)}"

        last_dv = _LAST_DATA_VERSIONS.get(target_key)
        if target_key != _ACTIVE_DB or last_dv is None or dv != last_dv:
            _API_CACHE.clear()
            _CACHE_GENERATION += 1
            _ACTIVE_DB = target_key
            _LAST_DATA_VERSIONS[target_key] = dv

        gen = _CACHE_GENERATION
        if cache_key in _API_CACHE:
            return _API_CACHE[cache_key], target_key, dv, gen, mon_conn
        return None, target_key, dv, gen, mon_conn

    # 1. Fast cache hit check
    with _API_CACHE_LOCK:
        cached, target_key, dv, gen, mon_conn = _resolve_target_and_check()
        if cached is not None:
            return cached

    # 2. Cache miss -> acquire per-key single-flight lock
    flight_tag = f"{target_key}:{cache_key}"
    with _INFLIGHT_LOCK:
        flight_lock = _INFLIGHT_KEYS.setdefault(flight_tag, threading.Lock())

    with flight_lock:
        with _API_CACHE_LOCK:
            cached, target_key, dv, gen, mon_conn = _resolve_target_and_check()
            if cached is not None:
                return cached

        data = compute_fn()
        if isinstance(data, tuple) and data[0] == "error":
            return data

        serialized = json.dumps(data).encode("utf-8")
        with _API_CACHE_LOCK:
            if (
                _ACTIVE_DB == target_key
                and gen == _CACHE_GENERATION
                and _LAST_DATA_VERSIONS.get(target_key) == dv
            ):
                if db_path and mon_conn is not None:
                    try:
                        current_dv = mon_conn.execute(
                            "PRAGMA data_version;"
                        ).fetchone()[0]
                    except Exception:
                        current_dv = None
                    if current_dv == dv:
                        _API_CACHE[cache_key] = serialized
                else:
                    _API_CACHE[cache_key] = serialized
        return serialized


class DashboardHTTPHandler(BaseHTTPRequestHandler):
    def _send_bytes(
        self,
        data: bytes,
        content_type: str,
        status_code: int = 200,
        extra_headers: dict | None = None,
    ):
        accept_enc = (
            self.headers.get("Accept-Encoding", "")
            if hasattr(self, "headers") and self.headers
            else ""
        )
        use_gzip = "gzip" in accept_enc and len(data) >= 1024
        payload = gzip.compress(data) if use_gzip else data

        self.send_response(status_code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        if use_gzip:
            self.send_header("Content-Encoding", "gzip")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)
        client_tz = qs.get("tz", [None])[0]
        project_param = qs.get("project", [None])[0]
        if project_param == "all" or not project_param:
            project_param = None
        elif project_param != "(unassigned)":
            canonical = resolve_project_name(project_param)
            if canonical is not None:
                project_param = canonical

        if path == "/" or path == "/index.html":
            template = env.get_template("index.html")
            html = template.render(IS_STATIC_EXPORT=False)
            self._send_bytes(html.encode("utf-8"), "text/html; charset=utf-8")
            return

        if path == "/static/style.css":
            with open(DASHBOARD_DIR / "static" / "style.css", "rb") as f:
                self._send_bytes(f.read(), "text/css")
            return

        if path == "/static/script.js":
            with open(DASHBOARD_DIR / "static" / "script.js", "rb") as f:
                self._send_bytes(f.read(), "application/javascript")
            return

        if path in ("/api/events", "/events", "/api/stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()

            client_q = sse_stream.queue.Queue(maxsize=50)
            with sse_stream.SSE_LOCK:
                sse_stream.SSE_CLIENTS.add(client_q)

            try:
                conn_quota = get_db_connection()
                active_db_path = None
                try:
                    active_db_path = _extract_db_path(conn_quota)
                    quota_initial = api_routes.query_quota_data(
                        conn_quota, allow_live_sync=False
                    )
                except Exception:
                    quota_initial = None
                finally:
                    conn_quota.close()

                init_data = {"status": "ok"}
                if quota_initial is not None:
                    init_data["quota"] = quota_initial
                init_msg = f"event: connected\ndata: {json.dumps(init_data)}\n\n"
                self.wfile.write(init_msg.encode("utf-8"))
                self.wfile.flush()

                if active_db_path:
                    trigger_background_quota_refresh(db_path=active_db_path)

                while True:
                    try:
                        msg = client_q.get(timeout=15)
                        sse_msg = f"event: {msg['event']}\ndata: {json.dumps(msg['data'])}\n\n"
                        self.wfile.write(sse_msg.encode("utf-8"))
                        self.wfile.flush()
                    except sse_stream.queue.Empty:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
            except Exception:
                pass
            finally:
                with sse_stream.SSE_LOCK:
                    sse_stream.SSE_CLIENTS.discard(client_q)
            return

        if path == "/api/quota":
            model_param = qs.get("model", [None])[0]
            cost_param = qs.get("cost", qs.get("billed_cost", [0.0]))[0]
            allow_live_sync = qs.get("cached", ["0"])[0].lower() not in (
                "1",
                "true",
                "yes",
            )
            try:
                cost_val = float(cost_param) if cost_param is not None else 0.0
            except (ValueError, TypeError):
                cost_val = 0.0
            conn = get_db_connection()
            try:
                data = api_routes.query_quota_data(
                    conn,
                    model_name=model_param,
                    billed_cost=cost_val,
                    allow_live_sync=allow_live_sync,
                )
                serialized = json.dumps(data).encode("utf-8")
                self._send_bytes(
                    serialized,
                    "application/json",
                    extra_headers={"Cache-Control": "no-cache"},
                )
            finally:
                conn.close()
            return

        # API Routes
        conn = get_db_connection()
        target_tz = api_routes.get_target_tz(client_tz)
        try:
            cache_key = self.path

            def compute():
                if path == "/api/projects":
                    cur = conn.cursor()
                    rows = cur.execute(
                        "SELECT DISTINCT project FROM conversations WHERE project IS NOT NULL AND project != '' ORDER BY project ASC"
                    ).fetchall()
                    registry = load_project_registry()
                    if registry.active:
                        canonical_projects = set()
                        for r in rows:
                            resolved = resolve_project_name(
                                r["project"], registry=registry
                            )
                            if resolved is not None:
                                canonical_projects.add(resolved)
                        return sorted(
                            canonical_projects, key=lambda s: (s.lower(), s)
                        )
                    return [r["project"] for r in rows]
                elif path == "/api/quota-resets":
                    scope = qs.get("scope", ["all"])[0]
                    bucket_id = qs.get("bucket_id", [None])[0]
                    limit_param = qs.get("limit", [None])[0]
                    if limit_param is not None:
                        try:
                            limit_val = int(limit_param)
                            if limit_val < 0:
                                return (
                                    "error",
                                    400,
                                    "Invalid limit parameter: must be non-negative",
                                )
                        except ValueError:
                            return (
                                "error",
                                400,
                                "Invalid limit parameter: must be an integer",
                            )
                        return api_routes.query_quota_resets(
                            conn,
                            tz=target_tz,
                            scope=scope,
                            bucket_id=bucket_id,
                            limit=limit_val,
                        )
                    return api_routes.query_quota_resets(
                        conn,
                        tz=target_tz,
                        scope=scope,
                        bucket_id=bucket_id,
                    )
                elif path == "/api/summary":
                    return api_routes.query_summary_data(conn, target_tz, project_param)
                elif path == "/api/timeline":
                    days = qs.get("days", [None])[0]
                    return api_routes.query_timeline_data(
                        conn, days, target_tz, project_param
                    )
                elif path == "/api/cost-by-project":
                    return api_routes.query_cost_by_project(
                        conn, target_tz, project_param
                    )
                elif path == "/api/tools":
                    return api_routes.query_tools_data(conn, project_param)
                elif path == "/api/mcp":
                    return api_routes.query_mcp_data(conn, project_param)
                elif path == "/api/hot-files":
                    return api_routes.query_hot_files_data(conn, project_param)
                elif path == "/api/activity-matrix":
                    return api_routes.query_activity_matrix(
                        conn, target_tz, project_param
                    )
                elif path == "/api/workflow-roi":
                    days_param = qs.get("days", ["30"])[0]
                    bucket_param = qs.get("bucket", ["medium"])[0]
                    if str(days_param).strip().lower() == "all":
                        days_val = None
                    else:
                        try:
                            days_val = int(days_param)
                        except (ValueError, TypeError):
                            days_val = 30
                    return api_routes.query_workflow_roi_data(
                        conn,
                        tz=target_tz,
                        project=project_param,
                        days=days_val,
                        bucket=bucket_param,
                    )
                elif path == "/api/conversations":
                    limit = int(qs.get("limit", [200])[0])
                    view_mode = qs.get("view", qs.get("mode", ["hierarchy"]))[0]
                    include_subagents = qs.get("include_subagents", ["true"])[
                        0
                    ].lower() not in ("false", "0", "no")
                    return api_routes.query_conversations_list(
                        conn,
                        limit,
                        target_tz,
                        project_param,
                        view_mode,
                        include_subagents=include_subagents,
                    )
                elif path.startswith("/api/conversations/") and path.rstrip(
                    "/"
                ).endswith("/subagents"):
                    parts = path.rstrip("/").split("/")
                    if len(parts) == 4:
                        return ("error", 400, "Missing conversation root_id")
                    if len(parts) != 5:
                        return ("error", 404, "Not found")
                    root_id = unquote(parts[3]).strip()
                    if not root_id:
                        return ("error", 400, "Missing conversation root_id")
                    subagents = api_routes.query_conversation_subagents(
                        conn, root_id, target_tz
                    )
                    if subagents is None:
                        return ("error", 404, "Conversation not found")
                    return subagents
                elif path.startswith("/api/session/") or (
                    path.startswith("/api/conversations/")
                    and path.rstrip("/") != "/api/conversations"
                ):
                    parts = path.rstrip("/").split("/")
                    if len(parts) != 4:
                        return ("error", 404, "Not found")
                    session_id = unquote(parts[3]).strip()
                    session_data = api_routes.query_session_details(
                        conn, session_id, target_tz
                    )
                    if session_data is None:
                        return ("error", 404, "Session not found")
                    return session_data
                elif path == "/api/turn-diff":
                    conv_id = qs.get("conv_id", qs.get("cid", [None]))[0]
                    step_a_param = qs.get("a", qs.get("step_a", [None]))[0]
                    step_b_param = qs.get("b", qs.get("step_b", [None]))[0]
                    cumulative_param = qs.get("cumulative", ["true"])[0].lower()
                    cumulative = cumulative_param in ("true", "1", "yes")

                    if not conv_id or step_a_param is None or step_b_param is None:
                        return ("error", 400, "Missing required params: conv_id, a, b")
                    try:
                        step_a = int(step_a_param)
                        step_b = int(step_b_param)
                    except ValueError:
                        return (
                            "error",
                            400,
                            "Invalid step parameters: a and b must be integers",
                        )

                    data = api_routes.query_turn_diff(
                        conn, conv_id, step_a, step_b, cumulative, target_tz
                    )
                    if data is None:
                        return ("error", 404, "Conversation not found")
                    return data
                else:
                    return ("error", 404, "Not found")

            if path == "/api/summary":
                active_db_path = _extract_db_path(conn)
                if active_db_path:
                    trigger_background_quota_refresh(db_path=active_db_path)

            res = get_cached_api_response(conn, cache_key, compute)
            if isinstance(res, tuple) and res[0] == "error":
                self.send_error(res[1], res[2])
                return

            self._send_bytes(res, "application/json")
        except Exception as e:
            self.send_error(500, str(e))
        finally:
            conn.close()

    def log_message(self, format, *args):
        # Suppress logging
        pass


class DashboardServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        cls, err, tb = sys.exc_info()
        if cls is BrokenPipeError or cls is ConnectionResetError:
            pass
        else:
            super().handle_error(request, client_address)


def _json_for_script_tag(obj) -> str:
    return (
        json.dumps(obj)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def build_static_bundle(
    conn, target_tz=None, project=None, include_conversations: bool = False
) -> dict:
    """Builds the comprehensive offline static data dictionary for standalone HTML exports."""
    target_tz = api_routes.get_target_tz(target_tz)
    quota = api_routes.query_quota_data(conn)
    summary = api_routes.query_summary_data(conn, target_tz, project)
    timeline = api_routes.query_timeline_data(conn, None, target_tz, project)
    timeline_cycle = api_routes.query_timeline_data(
        conn, days="cycle", tz=target_tz, project=project
    )
    cost_by_project = api_routes.query_cost_by_project(conn, target_tz, project)
    tools = api_routes.query_tools_data(conn, project)
    mcp = api_routes.query_mcp_data(conn, project)
    hot_files = api_routes.query_hot_files_data(conn, project)
    activity_matrix = api_routes.query_activity_matrix(conn, target_tz, project)
    conversations = (
        api_routes.query_conversations_list(conn, 200, target_tz, project)
        if include_conversations
        else []
    )
    quota_resets = api_routes.query_quota_resets(conn, target_tz)
    workflow_roi = api_routes.query_workflow_roi_matrix(
        conn, tz=target_tz, project=project
    )
    return {
        "summary": summary,
        "timeline": timeline,
        "timeline_cycle": timeline_cycle,
        "cost_by_project": cost_by_project,
        "tools": tools,
        "mcp": mcp,
        "hot_files": hot_files,
        "activity_matrix": activity_matrix,
        "conversations": conversations,
        "quota": quota,
        "quota_resets": quota_resets,
        "workflow_roi": workflow_roi,
    }


def export_standalone_html(
    output_path: Path,
    include_conversations: bool = False,
    tz: str = None,
    project: str = None,
):
    init_db()
    conn = get_db_connection()
    target_tz = api_routes.get_target_tz(tz)
    try:
        static_data = build_static_bundle(
            conn,
            target_tz=target_tz,
            project=project,
            include_conversations=include_conversations,
        )
    finally:
        conn.close()

    embedded_js = f"""
    <script>
      const IS_STATIC_EXPORT = true;
      const STATIC_DATA = {_json_for_script_tag(static_data)};
      
      window.fetch = async function(url) {{
        const okJson = (v) => ({{ ok: true, status: 200, json: async () => v }});
        const errJson = (status, msg) => ({{ ok: false, status, json: async () => ({{ error: msg }}) }});
        const urlStr = (url && url.url) ? url.url : (url && url.href ? url.href : String(url));
        const noHash = urlStr.split('#')[0];
        const cleanUrl = noHash.split('?')[0];
        let trimmedUrl = cleanUrl;
        while (trimmedUrl.endsWith('/')) trimmedUrl = trimmedUrl.slice(0, -1);
        const apiIdx = trimmedUrl.indexOf('/api/');
        const pathOnly = apiIdx !== -1 ? trimmedUrl.slice(apiIdx) : trimmedUrl;
        const parts = pathOnly.split('/');
        if (noHash.includes('/api/summary')) return okJson(STATIC_DATA.summary);
        if (noHash.includes('/api/quota-resets')) {{
          const resets = STATIC_DATA.quota_resets || [];
          const qIdx = noHash.indexOf('?');
          if (qIdx !== -1 && typeof URLSearchParams !== 'undefined') {{
            const params = new URLSearchParams(noHash.slice(qIdx + 1));
            const scope = (params.get('scope') || 'all').toLowerCase();
            const bucketId = params.get('bucket_id');
            let filtered = resets;
            if (scope === 'weekly') filtered = filtered.filter(e => Boolean(e && (e.is_weekly || String(e.window || '').toLowerCase() === 'weekly')));
            else if (scope === '5h') filtered = filtered.filter(e => Boolean(e && (String(e.window || '').toLowerCase() === '5h' || (!e.is_weekly && String(e.bucket_id || '').toLowerCase().includes('5h')))));
            if (bucketId && bucketId.toLowerCase() !== 'all') filtered = filtered.filter(e => e && e.bucket_id === bucketId);
            return okJson(filtered);
          }}
          return okJson(resets);
        }}
        if (noHash.includes('/api/quota')) return okJson(STATIC_DATA.quota);
        if (noHash.includes('/api/timeline')) {{
          if (noHash.toLowerCase().includes('days=cycle') && STATIC_DATA.timeline_cycle) {{
            return okJson(STATIC_DATA.timeline_cycle);
          }}
          return okJson(STATIC_DATA.timeline);
        }}
        if (noHash.includes('/api/cost-by-project')) return okJson(STATIC_DATA.cost_by_project);
        if (noHash.includes('/api/tools')) return okJson(STATIC_DATA.tools);
        if (noHash.includes('/api/mcp')) return okJson(STATIC_DATA.mcp);
        if (noHash.includes('/api/hot-files')) return okJson(STATIC_DATA.hot_files);
        if (noHash.includes('/api/activity-matrix')) return okJson(STATIC_DATA.activity_matrix);
        if (noHash.includes('/api/workflow-roi')) {{
          const wfMap = STATIC_DATA.workflow_roi || {{}};
          let days = '30';
          let bucket = 'medium';
          const qIdx = noHash.indexOf('?');
          if (qIdx !== -1 && typeof URLSearchParams !== 'undefined') {{
            const params = new URLSearchParams(noHash.slice(qIdx + 1));
            const rawDays = params.get('days');
            if (rawDays !== null) {{
              const trimmedDays = rawDays.trim().toLowerCase();
              days = trimmedDays === '' ? 'all' : trimmedDays;
            }}
            const rawBucket = params.get('bucket');
            if (rawBucket !== null) {{
              const trimmedBucket = rawBucket.trim().toLowerCase();
              if (trimmedBucket !== '') bucket = trimmedBucket;
            }}
          }}
          const key = days + ':' + bucket;
          return okJson(wfMap[key] || wfMap['30:medium'] || {{}});
        }}
        if (pathOnly === '/api/conversations') return okJson(STATIC_DATA.conversations);
        if (pathOnly.startsWith('/api/conversations/')) {{
          if (parts.length === 4 && parts[3] === 'subagents') {{
            return errJson(400, 'Missing conversation root_id');
          }}
          if (parts.length === 5 && parts[4] === 'subagents') {{
            let rootId = '';
            try {{
              rootId = decodeURIComponent(parts[3]).trim();
            }} catch (e) {{
              return errJson(400, 'Invalid conversation root_id');
            }}
            if (!rootId) {{
              return errJson(400, 'Missing conversation root_id');
            }}
            const c = (STATIC_DATA.conversations || []).find(item => item && item.id === rootId);
            return okJson(c ? (c.subagents || []) : []);
          }}
          return errJson(404, 'Not found');
        }}
        if (noHash.includes('/api/projects')) return okJson([]);
        return okJson({{}});
      }};
    </script>
    """

    with open(DASHBOARD_DIR / "static" / "style.css", "r") as f:
        inline_css = f"<style>{f.read()}</style>"

    with open(DASHBOARD_DIR / "static" / "script.js", "r") as f:
        inline_js = f"<script>{f.read()}</script>"

    template = env.get_template("index.html")
    gen_time_str = datetime.now(target_tz).strftime("%b %d, %Y %H:%M %Z")

    html_content = template.render(
        IS_STATIC_EXPORT=True,
        EMBEDDED_JS=embedded_js,
        INLINE_CSS=inline_css,
        INLINE_JS=inline_js,
        GEN_TIME_STR=gen_time_str,
        INCLUDE_CONVERSATIONS=include_conversations,
    )

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with open(output_path, "w", encoding="utf-8") as f:
        f.write(html_content)
    print(f"Exported static dashboard to {output_path.absolute()}")


def main():
    parser = argparse.ArgumentParser(description="Antigravity Analytics Dashboard")
    parser.add_argument(
        "--port", type=int, default=8765, help="Port to run the dashboard server on"
    )
    parser.add_argument(
        "--host", type=str, default="localhost", help="Host to bind the server to"
    )
    parser.add_argument(
        "--export-html",
        type=str,
        help="Export a standalone offline HTML report to this path",
    )
    parser.add_argument(
        "--include-conversations",
        action="store_true",
        help="Include full conversation explorer in exported HTML",
    )
    parser.add_argument(
        "--tz",
        type=str,
        help="Target timezone (e.g. 'America/New_York') for exported report. Defaults to system local.",
    )
    parser.add_argument(
        "--open",
        action="store_true",
        help="Automatically open the dashboard in the default web browser",
    )
    args = parser.parse_args()

    if args.export_html:
        export_standalone_html(
            Path(args.export_html), args.include_conversations, args.tz
        )
        sys.exit(0)

    try:
        from context_monitor.db import DEFAULT_DB_PATH, init_db

        db_path = DEFAULT_DB_PATH
        init_db(db_path)
    except ImportError:
        try:
            from db import DEFAULT_DB_PATH, init_db

            db_path = DEFAULT_DB_PATH
            init_db(db_path)
        except ImportError:
            db_path = Path(os.path.expanduser("~/.gemini/antigravity/analytics.db"))

    watcher = sse_stream.DbChangeWatcher(db_path)
    watcher.start()

    server_address = (args.host, args.port)
    try:
        httpd = DashboardServer(server_address, DashboardHTTPHandler)
        url = f"http://{args.host}:{args.port}"
        print(f"Antigravity Analytics Live Dashboard: {url}")
        if args.open:
            threading.Timer(0.5, lambda: webbrowser.open(url)).start()
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down dashboard server...")
    except OSError as e:
        if e.errno == 98 or e.errno == 48:
            print(f"Error: Port {args.port} is already in use.")
        else:
            raise


if __name__ == "__main__":
    main()
