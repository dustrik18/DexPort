"""
activity_service.py - Structured Activity Events, Session Grouping & 24h Pulse Aggregation

Stage 11.3D.3 Batch A: Backend foundation for the Studio Activity Timeline,
Operations Inspector drawer, and 24-hour Activity Pulse.
- Additive SQLite persistence (activity_sessions, activity_events)
- Centralized secret & PII redaction before persistence and API delivery
- Idempotent session grouping & completion deduplication
- Non-blocking async dispatch option for GUI/main-thread callers
- Bounded retention pruning (30 days / 20,000 events)
"""

from __future__ import annotations

import json
import queue
import re
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import database
from logger import IST, logger, redact_sensitive_info

_EXTRA_SECRET_PATTERNS = [
    re.compile(r"(?i)(Authorization\s*:\s*Bearer\s+)[^\s\"']+"),
    re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9\-._~+/]{12,}=*"),
    re.compile(r'(?i)("(?:access_token|refresh_token|client_secret|client_id|api_key|gemini_api_key|secret|password|token|authorization|cookie)"\s*:\s*)"[^"]*"'),
    re.compile(r"(?i)(X-Goog-Api-Key\s*[:=]\s*)[^\s\"']+"),
    re.compile(r"(?i)((?:GEMINI_API_KEY|YOUTUBE_API_KEY|OAUTH_TOKEN|ACCESS_TOKEN|REFRESH_TOKEN)\s*[=:]\s*)[^\s\"']+"),
]
_USER_PATH_PATTERN = re.compile(r"(?i)([A-Z]:[\\/]Users[\\/])[^\\/\"':\r\n]+")

_SENSITIVE_KEYS = {
    "token",
    "access_token",
    "refresh_token",
    "id_token",
    "client_secret",
    "client_id",
    "api_key",
    "gemini_api_key",
    "authorization",
    "auth_header",
    "password",
    "secret",
    "cookie",
    "credentials",
}

_WRITE_LOCK = threading.Lock()


def sanitize_text(value: Any, max_len: int = 2000) -> str:
    """Scrubs API keys, OAuth tokens, headers, secrets, and user profile paths from text."""
    if value is None:
        return ""
    text = str(value)
    text = redact_sensitive_info(text)
    for pat in _EXTRA_SECRET_PATTERNS:
        if pat.groups >= 1:
            text = pat.sub(r"\1[REDACTED]", text)
        else:
            text = pat.sub("[REDACTED]", text)
    text = _USER_PATH_PATTERN.sub(r"\1[USER]", text)
    if max_len > 0 and len(text) > max_len:
        text = text[: max_len - 3] + "..."
    return text


def sanitize_details(obj: Any, _depth: int = 0) -> Any:
    """Recursively redacts sensitive keys and values inside structured diagnostic dicts/lists."""
    if _depth > 6:
        return "[TRUNCATED]"
    if obj is None or isinstance(obj, (bool, int, float)):
        return obj
    if isinstance(obj, str):
        return sanitize_text(obj, max_len=1500)
    if isinstance(obj, dict):
        cleaned: Dict[str, Any] = {}
        for k, v in list(obj.items())[:50]:
            k_str = str(k)
            if k_str.lower() in _SENSITIVE_KEYS or any(s in k_str.lower() for s in ("token", "secret", "password", "api_key")):
                cleaned[k_str] = "[REDACTED]"
            else:
                cleaned[k_str] = sanitize_details(v, _depth + 1)
        return cleaned
    if isinstance(obj, (list, tuple)):
        return [sanitize_details(item, _depth + 1) for item in list(obj)[:50]]
    return sanitize_text(str(obj), max_len=500)


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _fmt_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_utc(raw: Optional[str]) -> Optional[datetime]:
    if not raw:
        return None
    try:
        return datetime.fromisoformat(str(raw).replace("Z", "+00:00")).astimezone(timezone.utc)
    except Exception:
        return None


def _to_ist_display(raw_utc: Optional[str]) -> str:
    dt = _parse_utc(raw_utc)
    if not dt:
        return str(raw_utc or "")
    return dt.astimezone(IST).strftime("%Y-%m-%d %H:%M:%S IST")


def _serialize_details(details: Optional[Dict[str, Any]]) -> Optional[str]:
    if not details:
        return None
    try:
        return json.dumps(sanitize_details(details), ensure_ascii=False)
    except Exception:
        return None


def _deserialize_details(raw: Optional[str]) -> Optional[Dict[str, Any]]:
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {"value": parsed}
    except Exception:
        return None


def start_session(
    session_type: str,
    title: str,
    total_items: int = 0,
    metadata: Optional[Dict[str, Any]] = None,
    session_id: Optional[str] = None,
    db_path: Optional[Path] = None,
) -> str:
    """Starts a tracked operation session and emits its initial 'started' event."""
    stype = (session_type or "system").strip().lower()
    sid = session_id or f"{stype[:6]}_{uuid.uuid4().hex[:12]}"
    now_iso = _fmt_utc(_now_utc())
    clean_title = sanitize_text(title, max_len=200)
    meta_json = _serialize_details(metadata)

    with _WRITE_LOCK:
        conn = database.get_connection(db_path)
        try:
            with conn:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO activity_sessions (
                        session_id, session_type, title, status, started_at,
                        total_items, metadata_json
                    ) VALUES (?, ?, ?, 'running', ?, ?, ?)
                    """,
                    (sid, stype, clean_title, now_iso, max(0, int(total_items or 0)), meta_json),
                )
        finally:
            conn.close()

    cat_map = {
        "preparation": "preparation",
        "upload": "upload",
        "regeneration": "regeneration",
        "sync": "sync",
        "planner": "planner",
        "app": "startup",
        "folder_monitor": "folder_monitor",
    }
    record_event(
        category=cat_map.get(stype, stype),
        severity="info",
        title=f"{clean_title} started",
        description=f"Session started ({max(0, int(total_items or 0))} item(s))." if total_items else "Session started.",
        session_id=sid,
        outcome="started",
        details=metadata,
        db_path=db_path,
    )
    return sid


def complete_session(
    session_id: str,
    status: Optional[str] = None,
    succeeded_items: int = 0,
    failed_items: int = 0,
    cancelled_items: int = 0,
    uncertain_items: int = 0,
    summary: Optional[str] = None,
    metadata: Optional[Dict[str, Any]] = None,
    db_path: Optional[Path] = None,
) -> bool:
    """
    Completes an active session idempotently (prevents duplicate completion events).
    Returns True if completed by this call, False if already completed or missing.
    """
    if not session_id:
        return False

    now_dt = _now_utc()
    now_iso = _fmt_utc(now_dt)
    succ = max(0, int(succeeded_items or 0))
    fail = max(0, int(failed_items or 0))
    canc = max(0, int(cancelled_items or 0))
    unc = max(0, int(uncertain_items or 0))

    resolved_status = status
    if not resolved_status:
        if canc > 0 and succ == 0 and fail == 0:
            resolved_status = "cancelled"
        elif canc > 0:
            resolved_status = "cancelled"
        elif unc > 0:
            resolved_status = "uncertain"
        elif fail > 0 and succ > 0:
            resolved_status = "partial_success"
        elif fail > 0:
            resolved_status = "failed"
        else:
            resolved_status = "completed"

    sess_row: Optional[Dict[str, Any]] = None
    duration_ms: Optional[int] = None

    with _WRITE_LOCK:
        conn = database.get_connection(db_path)
        try:
            row = conn.execute(
                "SELECT session_id, session_type, title, status, started_at, ended_at, metadata_json FROM activity_sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if not row or row["ended_at"] is not None:
                return False
            sess_row = dict(row)
            st_dt = _parse_utc(sess_row.get("started_at"))
            if st_dt:
                duration_ms = max(0, int((now_dt - st_dt).total_seconds() * 1000))

            merged_meta = _deserialize_details(sess_row.get("metadata_json")) or {}
            if metadata:
                merged_meta.update(sanitize_details(metadata))
            clean_summary = sanitize_text(summary, max_len=400) if summary else (
                f"{resolved_status.replace('_', ' ').title()}: {succ} succeeded, {fail} failed"
                + (f", {unc} uncertain" if unc else "")
                + (f", {canc} cancelled" if canc else "")
            )

            with conn:
                conn.execute(
                    """
                    UPDATE activity_sessions
                    SET status = ?, ended_at = ?, duration_ms = ?,
                        succeeded_items = ?, failed_items = ?, cancelled_items = ?, uncertain_items = ?,
                        summary = ?, metadata_json = ?
                    WHERE session_id = ? AND ended_at IS NULL
                    """,
                    (
                        resolved_status,
                        now_iso,
                        duration_ms,
                        succ,
                        fail,
                        canc,
                        unc,
                        clean_summary,
                        _serialize_details(merged_meta),
                        session_id,
                    ),
                )
        finally:
            conn.close()

    sev_map = {
        "completed": "success",
        "partial_success": "warning",
        "uncertain": "warning",
        "cancelled": "warning",
        "failed": "error",
    }
    stype = (sess_row.get("session_type") or "system").lower()
    cat_map = {
        "preparation": "preparation",
        "upload": "upload",
        "regeneration": "regeneration",
        "sync": "sync",
        "planner": "planner",
        "app": "shutdown",
        "folder_monitor": "folder_monitor",
    }
    record_event(
        category=cat_map.get(stype, stype),
        severity=sev_map.get(resolved_status, "info"),
        title=f"{sess_row.get('title', 'Session')} {resolved_status.replace('_', ' ')}",
        description=clean_summary,
        session_id=session_id,
        outcome=resolved_status,
        duration_ms=duration_ms,
        details={"succeeded": succ, "failed": fail, "cancelled": canc, "uncertain": unc, **(metadata or {})},
        db_path=db_path,
    )
    return True


def record_event(
    category: str,
    severity: str,
    title: str,
    description: str = "",
    session_id: Optional[str] = None,
    clip_sha256: Optional[str] = None,
    clip_name: Optional[str] = None,
    video_id: Optional[str] = None,
    outcome: Optional[str] = None,
    duration_ms: Optional[int] = None,
    details: Optional[Dict[str, Any]] = None,
    created_at: Optional[str] = None,
    db_path: Optional[Path] = None,
) -> Optional[str]:
    """Persists a sanitized structured activity event into SQLite."""
    eid = f"evt_{uuid.uuid4().hex[:16]}"
    ts = created_at or _fmt_utc(_now_utc())
    cat = (category or "system").strip().lower()
    sev = (severity or "info").strip().lower()
    if sev not in ("info", "success", "warning", "error", "critical"):
        sev = "info"
    clean_title = sanitize_text(title, max_len=240)
    clean_desc = sanitize_text(description, max_len=1200)
    clean_clip = sanitize_text(clip_name, max_len=260) if clip_name else None
    clean_details = _serialize_details(details)

    try:
        with _WRITE_LOCK:
            conn = database.get_connection(db_path)
            try:
                with conn:
                    conn.execute(
                        """
                        INSERT INTO activity_events (
                            event_id, created_at, category, severity, title, description,
                            session_id, clip_sha256, clip_name, video_id, outcome, duration_ms, details_json
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            eid,
                            ts,
                            cat,
                            sev,
                            clean_title,
                            clean_desc,
                            session_id,
                            clip_sha256,
                            clean_clip,
                            video_id,
                            outcome,
                            int(duration_ms) if duration_ms is not None else None,
                            clean_details,
                        ),
                    )
            finally:
                conn.close()
        return eid
    except Exception as exc:
        logger.debug("Activity event write skipped: %s", exc)
        return None


_STOP_SENTINEL = object()


class ActivityAsyncWriter:
    """Bounded single-worker asynchronous writer for activity events with graceful shutdown drain."""

    def __init__(self, maxsize: int = 256):
        self._queue: "queue.Queue[Any]" = queue.Queue(maxsize=maxsize)
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._shutting_down = False
        self.dropped_count = 0
        self.error_count = 0

    def _ensure_worker_locked(self) -> None:
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(
                target=self._worker_loop,
                name="ActivityAsyncWriter",
                daemon=True,
            )
            self._thread.start()

    def _worker_loop(self) -> None:
        while True:
            item = self._queue.get()
            try:
                if item is _STOP_SENTINEL:
                    break
                try:
                    record_event(**item)
                except Exception as exc:
                    self.error_count += 1
                    logger.warning("ActivityAsyncWriter failed to persist event: %s", exc)
            finally:
                self._queue.task_done()

    def enqueue(self, **kwargs: Any) -> Optional[str]:
        import os as _os
        if _os.environ.get("SHORTSUPLOADER_ISOLATED_TEST") == "1" and not kwargs.pop("_force_async", False):
            return record_event(**kwargs)
        kwargs.pop("_force_async", None)
        sev = str(kwargs.get("severity") or "info").strip().lower()
        with self._lock:
            if self._shutting_down:
                if sev in ("error", "critical"):
                    return record_event(**kwargs)
                return None
            self._ensure_worker_locked()
            try:
                self._queue.put_nowait(dict(kwargs))
                return "queued"
            except queue.Full:
                if sev in ("error", "critical"):
                    return record_event(**kwargs)
                self.dropped_count += 1
                logger.warning("ActivityAsyncWriter queue full; dropped non-critical event.")
                return None

    def flush(self, timeout: float = 2.0) -> bool:
        """Waits up to `timeout` seconds for queued async activity writes to finish."""
        deadline = time.monotonic() + max(0.0, float(timeout))
        while self._queue.unfinished_tasks > 0 and time.monotonic() < deadline:
            with self._lock:
                t = self._thread
            if t is not None and not t.is_alive() and self._queue.unfinished_tasks > 0:
                break
            time.sleep(0.01)
        return self._queue.unfinished_tasks == 0

    def shutdown(self, timeout: float = 3.0) -> bool:
        """Drains pending events and stops the worker thread cleanly within `timeout` seconds."""
        deadline = time.monotonic() + max(0.0, float(timeout))
        with self._lock:
            self._shutting_down = True
            t = self._thread
            if t is None or not t.is_alive():
                self._shutting_down = False
                return self._queue.unfinished_tasks == 0
            try:
                self._queue.put(_STOP_SENTINEL, timeout=max(0.05, min(0.5, timeout)))
            except queue.Full:
                pass
        remaining = max(0.0, deadline - time.monotonic())
        t.join(timeout=remaining)
        drained = self._queue.unfinished_tasks == 0 and not t.is_alive()
        with self._lock:
            if not t.is_alive():
                self._thread = None
                self._shutting_down = False
        return drained


_ASYNC_WRITER = ActivityAsyncWriter(maxsize=256)


def record_event_async(**kwargs: Any) -> None:
    """Non-blocking bounded-queue wrapper for GUI/main-thread callers so UI frames never stall."""
    _ASYNC_WRITER.enqueue(**kwargs)


def flush_async_events(timeout: float = 2.0) -> bool:
    """Waits up to `timeout` seconds for queued async activity writes to finish."""
    return _ASYNC_WRITER.flush(timeout=timeout)


def shutdown_async_writer(timeout: float = 3.0) -> bool:
    """Drains queued async activity events and stops the worker thread cleanly."""
    return _ASYNC_WRITER.shutdown(timeout=timeout)


def _format_event_row(row: sqlite3.Row) -> Dict[str, Any]:
    d = dict(row)
    d["created_at_ist"] = _to_ist_display(d.get("created_at"))
    d["details"] = _deserialize_details(d.pop("details_json", None))
    return d


def query_activity_events(
    limit: int = 50,
    offset: int = 0,
    category: Optional[str] = None,
    severity: Optional[str] = None,
    session_id: Optional[str] = None,
    outcome: Optional[str] = None,
    clip_sha256: Optional[str] = None,
    search: Optional[str] = None,
    hours: Optional[int] = None,
    db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Queries structured activity events with indexed filters and bounded pagination."""
    lim = max(1, min(200, int(limit or 50)))
    off = max(0, int(offset or 0))
    where: List[str] = []
    params: List[Any] = []

    if category and category != "all":
        where.append("category = ?")
        params.append(category.strip().lower())
    if severity and severity != "all":
        where.append("severity = ?")
        params.append(severity.strip().lower())
    if session_id:
        where.append("session_id = ?")
        params.append(session_id)
    if outcome and outcome != "all":
        where.append("outcome = ?")
        params.append(outcome.strip().lower())
    if clip_sha256:
        where.append("clip_sha256 = ?")
        params.append(clip_sha256)
    if hours and int(hours) > 0:
        cutoff = _fmt_utc(_now_utc() - timedelta(hours=int(hours)))
        where.append("created_at >= ?")
        params.append(cutoff)
    if search and search.strip():
        q = f"%{search.strip().lower()}%"
        where.append("(LOWER(title) LIKE ? OR LOWER(COALESCE(description,'')) LIKE ? OR LOWER(COALESCE(clip_name,'')) LIKE ?)")
        params.extend([q, q, q])

    where_sql = f"WHERE {' AND '.join(where)}" if where else ""
    conn = database.get_connection(db_path)
    try:
        total = int(conn.execute(f"SELECT COUNT(*) FROM activity_events {where_sql}", params).fetchone()[0])
        rows = conn.execute(
            f"""
            SELECT id, event_id, created_at, category, severity, title, description,
                   session_id, clip_sha256, clip_name, video_id, outcome, duration_ms, details_json
            FROM activity_events
            {where_sql}
            ORDER BY created_at DESC, id DESC
            LIMIT ? OFFSET ?
            """,
            params + [lim, off],
        ).fetchall()
        events = [_format_event_row(r) for r in rows]
        return {
            "events": events,
            "total": total,
            "limit": lim,
            "offset": off,
            "has_more": (off + len(events)) < total,
        }
    finally:
        conn.close()


def query_activity_sessions(
    limit: int = 30,
    offset: int = 0,
    session_type: Optional[str] = None,
    status: Optional[str] = None,
    hours: Optional[int] = None,
    db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Queries tracked operation sessions with bounded pagination."""
    lim = max(1, min(100, int(limit or 30)))
    off = max(0, int(offset or 0))
    where: List[str] = []
    params: List[Any] = []

    if session_type and session_type != "all":
        where.append("session_type = ?")
        params.append(session_type.strip().lower())
    if status and status != "all":
        where.append("status = ?")
        params.append(status.strip().lower())
    if hours and int(hours) > 0:
        cutoff = _fmt_utc(_now_utc() - timedelta(hours=int(hours)))
        where.append("started_at >= ?")
        params.append(cutoff)

    where_sql = f"WHERE {' AND '.join(where)}" if where else ""
    conn = database.get_connection(db_path)
    try:
        total = int(conn.execute(f"SELECT COUNT(*) FROM activity_sessions {where_sql}", params).fetchone()[0])
        rows = conn.execute(
            f"""
            SELECT session_id, session_type, title, status, started_at, ended_at, duration_ms,
                   total_items, succeeded_items, failed_items, cancelled_items, uncertain_items,
                   summary, metadata_json
            FROM activity_sessions
            {where_sql}
            ORDER BY started_at DESC
            LIMIT ? OFFSET ?
            """,
            params + [lim, off],
        ).fetchall()
        sessions = []
        for r in rows:
            s = dict(r)
            s["started_at_ist"] = _to_ist_display(s.get("started_at"))
            s["ended_at_ist"] = _to_ist_display(s.get("ended_at")) if s.get("ended_at") else None
            s["metadata"] = _deserialize_details(s.pop("metadata_json", None))
            sessions.append(s)
        return {
            "sessions": sessions,
            "total": total,
            "limit": lim,
            "offset": off,
            "has_more": (off + len(sessions)) < total,
        }
    finally:
        conn.close()


def get_session_detail(session_id: str, db_path: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    """Returns a session header along with its chronologically ordered child events."""
    conn = database.get_connection(db_path)
    try:
        row = conn.execute(
            """
            SELECT session_id, session_type, title, status, started_at, ended_at, duration_ms,
                   total_items, succeeded_items, failed_items, cancelled_items, uncertain_items,
                   summary, metadata_json
            FROM activity_sessions WHERE session_id = ?
            """,
            (session_id,),
        ).fetchone()
        if not row:
            return None
        sess = dict(row)
        sess["started_at_ist"] = _to_ist_display(sess.get("started_at"))
        sess["ended_at_ist"] = _to_ist_display(sess.get("ended_at")) if sess.get("ended_at") else None
        sess["metadata"] = _deserialize_details(sess.pop("metadata_json", None))

        child_rows = conn.execute(
            """
            SELECT id, event_id, created_at, category, severity, title, description,
                   session_id, clip_sha256, clip_name, video_id, outcome, duration_ms, details_json
            FROM activity_events
            WHERE session_id = ?
            ORDER BY created_at ASC, id ASC
            LIMIT 500
            """,
            (session_id,),
        ).fetchall()
        sess["events"] = [_format_event_row(r) for r in child_rows]
        return sess
    finally:
        conn.close()


def get_activity_pulse(hours: int = 24, db_path: Optional[Path] = None) -> Dict[str, Any]:
    """
    Aggregates real activity counts over the previous N hours (default 24h)
    into hourly buckets without fabricating data.
    """
    hrs = max(1, min(72, int(hours or 24)))
    now_dt = _now_utc().replace(minute=0, second=0, microsecond=0)
    start_dt = now_dt - timedelta(hours=hrs - 1)
    start_iso = _fmt_utc(start_dt)

    bucket_map: Dict[str, Dict[str, Any]] = {}
    ordered_keys: List[str] = []
    for i in range(hrs):
        b_dt = start_dt + timedelta(hours=i)
        b_key = b_dt.strftime("%Y-%m-%dT%H")
        ordered_keys.append(b_key)
        bucket_map[b_key] = {
            "bucket_utc": b_dt.strftime("%Y-%m-%dT%H:00:00Z"),
            "label_ist": b_dt.astimezone(IST).strftime("%H:%M"),
            "total": 0,
            "completed": 0,
            "warnings": 0,
            "issues": 0,
        }

    conn = database.get_connection(db_path)
    try:
        rows = conn.execute(
            """
            SELECT substr(created_at, 1, 13) AS hr_bucket,
                   COUNT(*) AS total,
                   SUM(CASE WHEN severity = 'success' THEN 1 ELSE 0 END) AS completed,
                   SUM(CASE WHEN severity = 'warning' THEN 1 ELSE 0 END) AS warnings,
                   SUM(CASE WHEN severity IN ('error', 'critical') THEN 1 ELSE 0 END) AS issues
            FROM activity_events
            WHERE created_at >= ?
            GROUP BY hr_bucket
            """,
            (start_iso,),
        ).fetchall()

        active_sessions = int(
            conn.execute("SELECT COUNT(*) FROM activity_sessions WHERE status = 'running'").fetchone()[0]
        )
        sess_rows = conn.execute(
            """
            SELECT LOWER(COALESCE(status, 'completed')) AS st, COUNT(*) AS cnt
            FROM activity_sessions
            WHERE started_at >= ?
            GROUP BY st
            """,
            (start_iso,),
        ).fetchall()
        sess_counts = {r["st"]: int(r["cnt"] or 0) for r in sess_rows}
    finally:
        conn.close()

    total_events = 0
    completed_ops = 0
    warnings_cnt = 0
    issues_cnt = 0

    for r in rows:
        k = r["hr_bucket"]
        t = int(r["total"] or 0)
        c = int(r["completed"] or 0)
        w = int(r["warnings"] or 0)
        iss = int(r["issues"] or 0)
        total_events += t
        completed_ops += c
        warnings_cnt += w
        issues_cnt += iss
        if k in bucket_map:
            bucket_map[k]["total"] = t
            bucket_map[k]["completed"] = c
            bucket_map[k]["warnings"] = w
            bucket_map[k]["issues"] = iss

    return {
        "hours": hrs,
        "has_data": total_events > 0,
        "totals": {
            "total_events": total_events,
            "completed_operations": completed_ops,
            "warnings": warnings_cnt,
            "issues": issues_cnt,
            "active_sessions": active_sessions,
            "session_completed": sess_counts.get("completed", 0) + sess_counts.get("partial_success", 0),
            "session_failed": sess_counts.get("failed", 0) + sess_counts.get("uncertain", 0),
            "session_cancelled": sess_counts.get("cancelled", 0),
            "session_in_progress": active_sessions,
        },
        "buckets": [bucket_map[k] for k in ordered_keys],
    }


def get_activity_timeline(
    limit: int = 40,
    offset: int = 0,
    view: str = "all",
    category: Optional[str] = None,
    severity: Optional[str] = None,
    outcome: Optional[str] = None,
    search: Optional[str] = None,
    hours: Optional[int] = None,
    db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Returns a unified, chronologically ordered timeline of grouped sessions and
    standalone events (preventing duplicate parent/child rows in the primary feed).
    """
    lim = max(1, min(100, int(limit or 40)))
    off = max(0, int(offset or 0))
    v = (view or "all").strip().lower()
    cat = (category or "all").strip().lower()
    sev = (severity or "all").strip().lower()
    out_f = (outcome or "all").strip().lower()
    q_txt = (search or "").strip().lower()
    cutoff = _fmt_utc(_now_utc() - timedelta(hours=int(hours))) if (hours and int(hours) > 0) else None

    s_where: List[str] = ["1=1"]
    s_params: List[Any] = []
    e_where: List[str] = ["session_id IS NULL"]
    e_params: List[Any] = []

    if v == "issues":
        s_where.append("status IN ('failed', 'partial_success', 'uncertain', 'cancelled')")
        e_where.append("severity IN ('warning', 'error', 'critical')")
    elif v == "operations":
        e_where.append("category IN ('folder_monitor', 'planner', 'sync', 'recovery')")

    if out_f and out_f != "all":
        if out_f in ("completed", "success"):
            s_where.append("status = 'completed'")
            e_where.append("outcome = 'success'")
        elif out_f == "partial_success":
            s_where.append("status = 'partial_success'")
            e_where.append("1=0")
        elif out_f in ("failed", "error"):
            s_where.append("status = 'failed'")
            e_where.append("(outcome = 'failed' OR severity IN ('error', 'critical'))")
        elif out_f in ("uncertain", "cancelled", "warning"):
            s_where.append("status = ?")
            s_params.append(out_f)
            e_where.append("(outcome = ? OR severity = ?)")
            e_params.extend([out_f, out_f])

    if cat and cat != "all":
        sess_cat_map = {
            "preparation": "preparation",
            "upload": "upload",
            "regeneration": "regeneration",
            "sync": "sync",
            "planner": "planner",
            "folder_monitor": "folder_monitor",
            "startup": "app",
            "shutdown": "app",
        }
        if cat in sess_cat_map:
            s_where.append("session_type = ?")
            s_params.append(sess_cat_map[cat])
        else:
            s_where.append("1=0")
        e_where.append("category = ?")
        e_params.append(cat)

    if sev and sev != "all":
        sev_status_map = {
            "success": "('completed')",
            "warning": "('partial_success', 'uncertain', 'cancelled')",
            "error": "('failed')",
            "critical": "('failed')",
            "info": "('running')",
        }
        s_where.append(f"status IN {sev_status_map.get(sev, '(NULL)')}")
        e_where.append("severity = ?")
        e_params.append(sev)

    if cutoff:
        s_where.append("started_at >= ?")
        s_params.append(cutoff)
        e_where.append("created_at >= ?")
        e_params.append(cutoff)

    if q_txt:
        like_q = f"%{q_txt}%"
        s_where.append("(LOWER(title) LIKE ? OR LOWER(COALESCE(summary,'')) LIKE ? OR LOWER(session_id) LIKE ?)")
        s_params.extend([like_q, like_q, like_q])
        e_where.append("(LOWER(title) LIKE ? OR LOWER(COALESCE(description,'')) LIKE ? OR LOWER(COALESCE(clip_name,'')) LIKE ?)")
        e_params.extend([like_q, like_q, like_q])

    s_sql = " AND ".join(s_where)
    e_sql = " AND ".join(e_where)

    union_sql = f"""
        SELECT 'session' AS entry_type, session_id AS item_id, started_at AS ts,
               rowid AS sort_id, session_type AS kind, status AS state,
               title AS title, COALESCE(summary, '') AS body,
               duration_ms AS duration_ms, total_items AS total_items,
               succeeded_items AS succeeded_items, failed_items AS failed_items,
               cancelled_items AS cancelled_items, uncertain_items AS uncertain_items,
               NULL AS clip_name, NULL AS clip_sha256, NULL AS video_id,
               metadata_json AS extra_json
        FROM activity_sessions
        WHERE {s_sql}
        UNION ALL
        SELECT 'event' AS entry_type, event_id AS item_id, created_at AS ts,
               id AS sort_id, category AS kind, severity AS state,
               title AS title, COALESCE(description, '') AS body,
               duration_ms AS duration_ms, 1 AS total_items,
               CASE WHEN outcome = 'success' THEN 1 ELSE 0 END AS succeeded_items,
               CASE WHEN outcome = 'failed' THEN 1 ELSE 0 END AS failed_items,
               CASE WHEN outcome = 'cancelled' THEN 1 ELSE 0 END AS cancelled_items,
               CASE WHEN outcome = 'uncertain' THEN 1 ELSE 0 END AS uncertain_items,
               clip_name AS clip_name, clip_sha256 AS clip_sha256, video_id AS video_id,
               details_json AS extra_json
        FROM activity_events
        WHERE {e_sql}
    """
    all_params = s_params + e_params
    conn = database.get_connection(db_path)
    try:
        total = int(conn.execute(f"SELECT COUNT(*) FROM ({union_sql})", all_params).fetchone()[0])
        rows = conn.execute(
            f"SELECT * FROM ({union_sql}) ORDER BY ts DESC, sort_id DESC LIMIT ? OFFSET ?",
            all_params + [lim, off],
        ).fetchall()
        items = []
        for r in rows:
            d = dict(r)
            d["ts_ist"] = _to_ist_display(d.get("ts"))
            d["details"] = _deserialize_details(d.pop("extra_json", None))
            items.append(d)
        return {
            "items": items,
            "total": total,
            "limit": lim,
            "offset": off,
            "has_more": (off + len(items)) < total,
        }
    finally:
        conn.close()


def prune_old_activity(max_days: int = 30, max_rows: int = 20000, db_path: Optional[Path] = None) -> Dict[str, int]:
    """
    Enforces bounded retention on activity_events and activity_sessions without
    orphaning sessions or deleting events belonging to active ('running') sessions.
    """
    cutoff = _fmt_utc(_now_utc() - timedelta(days=max(1, int(max_days))))
    deleted_events = 0
    deleted_sessions = 0
    with _WRITE_LOCK:
        conn = database.get_connection(db_path)
        try:
            with conn:
                old_sess_rows = conn.execute(
                    "SELECT session_id FROM activity_sessions WHERE ended_at IS NOT NULL AND ended_at < ?",
                    (cutoff,),
                ).fetchall()
                old_sids = [r["session_id"] for r in old_sess_rows]
                if old_sids:
                    ph = ",".join("?" for _ in old_sids)
                    cur_se = conn.execute(f"DELETE FROM activity_events WHERE session_id IN ({ph})", old_sids)
                    deleted_events += cur_se.rowcount or 0
                    cur_s = conn.execute(f"DELETE FROM activity_sessions WHERE session_id IN ({ph})", old_sids)
                    deleted_sessions += cur_s.rowcount or 0

                cur1 = conn.execute(
                    "DELETE FROM activity_events WHERE session_id IS NULL AND created_at < ?",
                    (cutoff,),
                )
                deleted_events += cur1.rowcount or 0

                cnt = int(conn.execute("SELECT COUNT(*) FROM activity_events").fetchone()[0])
                if cnt > max_rows:
                    excess = cnt - max_rows
                    # Prune oldest completed sessions cleanly first so parent sessions are never orphaned
                    completed_sids = conn.execute(
                        "SELECT session_id FROM activity_sessions WHERE status != 'running' ORDER BY started_at ASC"
                    ).fetchall()
                    for srow in completed_sids:
                        if excess <= 0:
                            break
                        sid_del = srow["session_id"]
                        cur_se = conn.execute("DELETE FROM activity_events WHERE session_id = ?", (sid_del,))
                        removed = cur_se.rowcount or 0
                        conn.execute("DELETE FROM activity_sessions WHERE session_id = ?", (sid_del,))
                        deleted_events += removed
                        deleted_sessions += 1
                        excess -= removed
                    if excess > 0:
                        cur3 = conn.execute(
                            """
                            DELETE FROM activity_events
                            WHERE id IN (
                                SELECT id FROM activity_events
                                WHERE session_id IS NULL
                                ORDER BY created_at ASC, id ASC
                                LIMIT ?
                            )
                            """,
                            (excess,),
                        )
                        deleted_events += cur3.rowcount or 0
        finally:
            conn.close()
    return {"deleted_events": deleted_events, "deleted_sessions": deleted_sessions}
