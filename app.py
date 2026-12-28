"""
app.py - ShortsUploader Interactive Management Web Application

Flask backend powering the interactive uploader dashboard:
- Exclusively bound to localhost (127.0.0.1:5000).
- CSRF protection and origin validation on all state-changing endpoints.
- Asynchronous task worker for non-blocking Gemini analysis and uploads.
- HTTP 206 Partial Content video streaming for local MP4 previews.
- Native YouTube server-side scheduled publishing (status.publishAt).
- Never prints, logs, or exposes API keys or OAuth tokens.
"""

import atexit
import inspect
import json
import math
import os
import secrets
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone

import activity_service
import settings_service
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from dotenv import load_dotenv
from flask import (
    Flask,
    Response,
    abort,
    jsonify,
    make_response,
    render_template,
    request,
    send_file,
)
from googleapiclient.errors import HttpError

from analytics_service import get_publishing_analytics
from folder_monitor import FolderMonitoringService, SCAN_LOCK
from media_metadata import format_duration, get_video_duration_info
from thumbnail_service import get_thumbnail_for_video

from creators import (
    list_creators_from_db,
    parse_creator_from_filename,
    register_or_update_creator,
)
import database
from database import (
    add_known_game,
    approve_all_queue_items,
    approve_queue_item,
    assign_clip_context,
    batch_assign_context_to_queue,
    batch_assign_creator_to_queue,
    cache_metadata,
    check_duplicate,
    compute_sha256,
    count_uploads_for_day,
    delete_queue_item,
    enqueue_clip,
    get_cached_metadata,
    get_connection,
    get_queue_item,
    get_setting,
    list_known_games,
    list_queue,
    list_queue_paginated,
    list_rejected_clips,
    list_uploads,
    list_uploads_paginated,
    record_upload,
    recover_stuck_uploading_records,
    reject_queue_item,
    reschedule_queue_item,
    set_setting,
    store_cached_metadata,
    sync_published_state,
    update_queue_metadata,
    update_queue_schedule,
    update_queue_status,
    validate_context_entry_name,
)
from logger import IST, LOG_FILE, logger
from scheduler import (
    MAX_UPLOADS_PER_DAY,
    allocate_batch_slots,
    find_next_available_slot,
    get_now_ist,
    ist_to_utc_iso,
    parse_datetime_local_input,
    parse_ist_time,
    utc_to_ist_str,
    validate_future_timestamp,
)
from gemini_models import DEFAULT_FALLBACK_MODELS, DEFAULT_PRIMARY_MODEL
from test_gemini import (
    GeminiTimeoutException,
    PROMPT_VERSION,
    TaskCancelledException,
    analyze_video_with_fallbacks,
    clean_title,
)
from youtube_auth import (
    check_remote_schedule_capability,
    fetch_and_cache_channel_avatar,
    find_dotenv_file,
    get_authorized_channel,
    get_cached_channel_info,
    get_channel_avatar_file,
    get_credentials_dir,
    get_nonblocking_channel_status,
    get_oauth_status,
    get_youtube_client,
    import_client_secret,
    invalidate_channel_cache,
    request_channel_shutdown,
)
from youtube_upload import (
    ReconciliationResult,
    UploadCancelledError,
    build_shorts_metadata,
    check_channel_recent_video_by_title,
    check_channel_upload_reconciliation,
    perform_resumable_upload,
    reconcile_videos_with_youtube,
    reschedule_uploaded_video,
    unschedule_uploaded_video,
)
import planner_service

PROJECT_DIR = Path(__file__).resolve().parent
_PRODUCTION_MEDIA_DIRS = (
    Path(r"D:\YouTube\Pending"),
    Path(r"D:\YouTube\Uploaded"),
    Path(r"D:\YouTube\Failed"),
    Path(r"D:\YouTube\Rejected"),
)


import test_isolation


def _is_isolated_mode() -> bool:
    return test_isolation.is_test_context_active()


def _is_forced_dry_run() -> bool:
    return _is_isolated_mode() and os.environ.get("SHORTSUPLOADER_DRY_RUN") == "1"


def _assert_staging_isolation_safe() -> None:
    """Fail closed if strict isolated staging is missing required DB/media isolation."""
    if os.environ.get("SHORTSUPLOADER_STRICT_ISOLATION") != "1":
        return
    if not _is_isolated_mode():
        raise RuntimeError("SHORTSUPLOADER_STRICT_ISOLATION=1 requires SHORTSUPLOADER_ISOLATED_TEST=1.")
    db_env = os.environ.get("SHORTSUPLOADER_DB_PATH", "").strip()
    if not db_env:
        raise RuntimeError("SHORTSUPLOADER_STRICT_ISOLATION=1 requires explicit SHORTSUPLOADER_DB_PATH.")
    prod_db = os.path.normcase(os.path.abspath(str(PROJECT_DIR / "uploads.db")))
    if os.path.normcase(os.path.abspath(db_env)) == prod_db:
        raise RuntimeError("Isolated staging refused to target production uploads.db.")
    for cand in (DEFAULT_PENDING_DIR, DEFAULT_UPLOADED_DIR, DEFAULT_FAILED_DIR, DEFAULT_REJECTED_DIR):
        if _is_production_media_path(cand):
            raise RuntimeError(f"Isolated staging refused to target production media directory: {cand}")


def _is_production_media_path(candidate: Path) -> bool:
    return test_isolation.is_production_media_path(candidate)


def _resolve_media_dir(env_var: str, prod_default: str, leaf_name: str) -> Path:
    raw = os.environ.get(env_var, "").strip()
    if raw:
        cand = Path(raw)
        if not (_is_isolated_mode() and _is_production_media_path(cand)):
            return cand
    if _is_isolated_mode():
        db_env = os.environ.get("SHORTSUPLOADER_DB_PATH", "").strip()
        iso_root = (
            Path(db_env).resolve().parent
            if db_env
            else (Path(tempfile.gettempdir()) / "ShortsUploader_Isolated")
        )
        target = iso_root / leaf_name
        target.mkdir(parents=True, exist_ok=True)
        return target
    return Path(prod_default)


DEFAULT_PENDING_DIR = _resolve_media_dir("SHORTSUPLOADER_PENDING_DIR", r"D:\YouTube\Pending", "Pending")
DEFAULT_UPLOADED_DIR = _resolve_media_dir("SHORTSUPLOADER_UPLOADED_DIR", r"D:\YouTube\Uploaded", "Uploaded")
DEFAULT_FAILED_DIR = _resolve_media_dir("SHORTSUPLOADER_FAILED_DIR", r"D:\YouTube\Failed", "Failed")
DEFAULT_REJECTED_DIR = _resolve_media_dir("SHORTSUPLOADER_REJECTED_DIR", r"D:\YouTube\Rejected", "Rejected")


def _resolve_configured_media_dir(setting_key: str, default_path: Path, env_name: str, sub_name: str) -> Path:
    try:
        pref = get_setting(setting_key)
        if pref and str(pref).strip():
            cand = Path(str(pref).strip())
            if not (_is_isolated_mode() and _is_production_media_path(cand)):
                return cand
    except Exception:
        pass
    if _is_isolated_mode() and _is_production_media_path(default_path):
        return _resolve_media_dir(env_name, str(default_path), sub_name)
    return default_path


def get_pending_dir() -> Path:
    """Returns the configured Pending directory from settings or defaults to D:\\YouTube\\Pending."""
    return _resolve_configured_media_dir("pending_folder", DEFAULT_PENDING_DIR, "SHORTSUPLOADER_PENDING_DIR", "Pending")


def get_uploaded_dir() -> Path:
    """Returns the configured Uploaded directory from settings or defaults to D:\\YouTube\\Uploaded."""
    return _resolve_configured_media_dir("uploaded_folder", DEFAULT_UPLOADED_DIR, "SHORTSUPLOADER_UPLOADED_DIR", "Uploaded")


def get_failed_dir() -> Path:
    """Returns the configured Failed directory from settings or defaults to D:\\YouTube\\Failed."""
    return _resolve_configured_media_dir("failed_folder", DEFAULT_FAILED_DIR, "SHORTSUPLOADER_FAILED_DIR", "Failed")


def get_rejected_dir() -> Path:
    """Returns the configured Rejected directory from settings or defaults to D:\\YouTube\\Rejected."""
    return _resolve_configured_media_dir("rejected_folder", DEFAULT_REJECTED_DIR, "SHORTSUPLOADER_REJECTED_DIR", "Rejected")

ENV_FILE = find_dotenv_file()
if ENV_FILE:
    load_dotenv(dotenv_path=ENV_FILE)
elif not _is_isolated_mode():
    load_dotenv()

_assert_staging_isolation_safe()

def get_pid_file() -> Path:
    """Returns persistent PID file path outside PyInstaller bundle."""
    if _is_isolated_mode():
        data_override = os.environ.get("SHORTSUPLOADER_DATA_DIR", "").strip()
        if data_override:
            pid_dir = Path(data_override)
        else:
            pid_dir = Path(database.get_default_db_path()).parent if hasattr(database, "get_default_db_path") else Path(tempfile.gettempdir()) / "DexPort_Isolated"
    elif getattr(sys, "frozen", False):
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            pid_dir = Path(local_app_data) / "DexPort"
        else:
            pid_dir = Path.home() / ".dexport"
    else:
        pid_dir = PROJECT_DIR
    try:
        pid_dir.mkdir(parents=True, exist_ok=True)
    except Exception:
        import tempfile
        pid_dir = Path(tempfile.gettempdir())
    return pid_dir / "dashboard.pid"


PID_FILE = get_pid_file()


def write_pid_file() -> None:
    """Records the running server process ID for safe lifecycle tracking."""
    try:
        PID_FILE.write_text(str(os.getpid()), encoding="utf-8")
    except Exception as e:
        logger.warning(f"Could not record dashboard.pid: {e}")


def remove_pid_file() -> None:
    """Removes dashboard.pid only if it belongs to this process."""
    try:
        if PID_FILE.is_file():
            content = PID_FILE.read_text(encoding="utf-8").strip()
            if content == str(os.getpid()):
                PID_FILE.unlink(missing_ok=True)
    except Exception:
        pass


atexit.register(remove_pid_file)

def get_resource_dir() -> Path:
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(sys._MEIPASS)
    return PROJECT_DIR

RESOURCE_DIR = get_resource_dir()
app = Flask(__name__, template_folder=str(RESOURCE_DIR / "templates"), static_folder=str(RESOURCE_DIR / "static"))
app.config["SECRET_KEY"] = secrets.token_hex(32)
CSRF_TOKEN = secrets.token_hex(32)
BUILD_VERSION = "1.0.2"
LAUNCH_SESSION_ID = secrets.token_hex(12)


def get_runtime_identity() -> Dict[str, Any]:
    """Return authoritative runtime identity metadata for backend/port collision checks."""
    active_db = os.environ.get("SHORTSUPLOADER_DB_PATH") or str(getattr(database, "DB_PATH", ""))
    return {
        "ok": True,
        "pid": os.getpid(),
        "launch_id": LAUNCH_SESSION_ID,
        "build_version": BUILD_VERSION,
        "exe_path": str(sys.executable),
        "template_dir": str(app.template_folder or ""),
        "db_path": str(active_db),
    }

@app.route("/icons/app_icon.png")
def serve_app_icon():
    """Serves the application logo PNG for dashboard sidebar and UI."""
    candidates = [
        RESOURCE_DIR / "static" / "branding" / "vector_compare" / "svg-icon-256.png",
        PROJECT_DIR / "static" / "branding" / "vector_compare" / "svg-icon-256.png",
        RESOURCE_DIR / "icons" / "app_icon.png",
        PROJECT_DIR / "icons" / "app_icon.png",
        PROJECT_DIR / "App_Icon.png",
    ]
    for c in candidates:
        if c.is_file():
            return send_file(str(c), mimetype="image/png")
    abort(404)


@app.route("/favicon.ico")
def serve_favicon():
    """Serves the application favicon."""
    candidates = [
        RESOURCE_DIR / "static" / "branding" / "vector_compare" / "DexPort_from_svg.ico",
        PROJECT_DIR / "static" / "branding" / "vector_compare" / "DexPort_from_svg.ico",
        RESOURCE_DIR / "icons" / "app_icon.ico",
        PROJECT_DIR / "icons" / "app_icon.ico",
    ]
    for c in candidates:
        if c.is_file():
            return send_file(str(c), mimetype="image/x-icon")
    abort(404)


_AVATAR_FETCH_ATTEMPTED = False

@app.route("/api/channel/avatar")
def get_channel_avatar():
    """Serves the cached channel profile avatar or generates a modern SVG initial avatar."""
    avatar_path = get_channel_avatar_file()
    if avatar_path.is_file() and avatar_path.stat().st_size > 0:
        return send_file(str(avatar_path), mimetype="image/png")

    global _AVATAR_FETCH_ATTEMPTED
    if not _AVATAR_FETCH_ATTEMPTED:
        _AVATAR_FETCH_ATTEMPTED = True
        try:
            cached = fetch_and_cache_channel_avatar()
            if cached and cached.is_file() and cached.stat().st_size > 0:
                return send_file(str(cached), mimetype="image/png")
        except Exception:
            pass

    # Generate modern fallback SVG with channel initial
    ch_info = get_cached_channel_info() or {}
    title = ch_info.get("channel_title") or "YouTube Channel"
    initial = (title.strip()[:1] or "Y").upper()

    svg = f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 128 128" width="128" height="128">
  <defs>
    <linearGradient id="avatarGrad" x1="0%" y1="0%" x2="100%" y2="100%">
      <stop offset="0%" stop-color="#7f1d1d"/>
      <stop offset="100%" stop-color="#18181b"/>
    </linearGradient>
  </defs>
  <circle cx="64" cy="64" r="64" fill="url(#avatarGrad)"/>
  <circle cx="64" cy="64" r="61" fill="none" stroke="#e50914" stroke-opacity="0.45" stroke-width="3"/>
  <text x="50%" y="54%" font-family="Inter, -apple-system, BlinkMacSystemFont, Segoe UI, Roboto, sans-serif" font-size="56" font-weight="700" fill="#ffffff" text-anchor="middle" dominant-baseline="middle">{initial}</text>
</svg>"""
    response = Response(svg, mimetype="image/svg+xml")
    response.headers["Cache-Control"] = "no-cache"
    return response

# Startup: Recover any records stuck in 'uploading' state from a prior crash or restart
try:
    stuck_records = recover_stuck_uploading_records()
    if stuck_records:
        logger.warning(
            f"Startup crash recovery: Transitioned {len(stuck_records)} record(s) from 'uploading' to 'uncertain'."
        )
        activity_service.record_event(
            category="recovery",
            severity="warning",
            title=f"Recovered {len(stuck_records)} interrupted upload(s)",
            description="Records left in 'uploading' state on previous exit were moved to 'uncertain' for review.",
            outcome="warning",
            details={"recovered_count": len(stuck_records)},
        )
    try:
        _startup_cfg = settings_service.get_all_settings()
        _ret_days = int(_startup_cfg.get("activity_retention_days", 30))
        _diag_lvl = str(_startup_cfg.get("diagnostics_log_level", "INFO"))
        settings_service.apply_diagnostics_log_level(_diag_lvl)
    except Exception:
        _ret_days = 30
    activity_service.prune_old_activity(max_days=max(7, min(365, _ret_days)))
    # Automatic YouTube API 30-day refresh/delete & 7-day post-revocation enforcement (LC-05, LC-17)
    try:
        import privacy_service as _ps
        _rev_at_raw = database.get_setting("youtube_auth_revoked_at", default="")
        _rev_dt = _ps._parse_iso_utc(_rev_at_raw) if _rev_at_raw else None
        _ps.enforce_youtube_api_retention(
            revoked=bool(_rev_dt),
            revoked_at=_rev_dt,
            dry_run=False,
            confirm=True,
        )
        _ps.start_periodic_retention_thread(interval_seconds=21600)
    except Exception as _yt_ret_err:
        logger.debug(f"Startup YouTube API retention check skipped: {_yt_ret_err}")
except (sqlite3.OperationalError, Exception) as _rec_err:
    if not isinstance(_rec_err, sqlite3.OperationalError):
        logger.error(f"Error checking stuck uploading records on startup: {_rec_err}")



# =====================================================================
# Background Task Manager (Non-blocking worker)
# =====================================================================

class BackgroundTaskManager:
    """Thread-safe background task coordinator with generation tokens, progress reporting, and cooperative cancellation."""

    def __init__(self):
        self._lock = threading.RLock()
        self._cancel_requested = False
        self._cancel_event = threading.Event()
        self._done_event = threading.Event()
        self._done_event.set()
        self._generation_id = 0
        self._abort_hook: Optional[Callable[[], None]] = None
        self._active_thread: Optional[threading.Thread] = None
        self._started_mono: Optional[float] = None
        self._speed_samples: List[Tuple[float, int]] = []
        self._last_transfer_mono: Optional[float] = None
        self._regen_pending: List[Dict[str, Any]] = []
        self._regen_active_sha: Optional[str] = None
        self._session_id: Optional[str] = None
        self.state = {
            "operation_id": None,
            "generation_id": 0,
            "type": None,
            "stage": None,
            "stage_label": None,
            "status": "idle",  # idle, running, cancelling, completed, error, cancelled
            "progress": 0,     # 0 to 100
            "progress_mode": "clips",
            "indeterminate": False,
            "message": "Ready",
            "current_item": None,
            "current_sha256": None,
            "current_index": 0,
            "total_items": 0,
            "processed_items": 0,
            "succeeded_items": 0,
            "failed_items": 0,
            "skipped_items": 0,
            "cancelled_items": 0,
            "uncertain_items": 0,
            "remaining_items": 0,
            "bytes_sent": 0,
            "total_bytes": 0,
            "batch_bytes_sent": 0,
            "batch_total_bytes": 0,
            "file_progress": 0,
            "transfer_speed_bps": None,
            "eta_seconds": None,
            "cancel_requested": False,
            "completion_outcome": None,
            "failed_shas": [],
            "error": None,
            "started_at": None,
            "elapsed_ms": 0,
            "regen_queue": {"active_sha": None, "pending_shas": [], "positions": {}},
        }

    @property
    def cancel_event(self) -> threading.Event:
        return self._cancel_event

    def get_generation_id(self) -> int:
        with self._lock:
            return self._generation_id

    def is_running(self) -> bool:
        with self._lock:
            return self.state["status"] in ("running", "cancelling")

    def is_cancelling(self) -> bool:
        with self._lock:
            return self.state["status"] == "cancelling"

    def register_worker_thread(self, thread: Optional[threading.Thread], generation_id: Optional[int] = None) -> None:
        with self._lock:
            if generation_id is None or generation_id == self._generation_id:
                self._active_thread = thread

    def register_abort_hook(self, hook: Optional[Callable[[], None]], generation_id: Optional[int] = None) -> None:
        should_invoke = False
        with self._lock:
            if generation_id is not None and generation_id != self._generation_id:
                return
            self._abort_hook = hook
            if hook is not None and (self._cancel_requested or self._cancel_event.is_set()):
                should_invoke = True
        if should_invoke and hook is not None:
            try:
                hook()
            except Exception:
                pass

    def request_cancel(self):
        hook = None
        with self._lock:
            if self.state["status"] in ("running", "cancelling"):
                self._cancel_requested = True
                self._cancel_event.set()
                self.state["cancel_requested"] = True
                self.state["status"] = "cancelling"
                self.state["stage"] = "cancelling"
                self.state["stage_label"] = "Cancelling"
                self.state["indeterminate"] = True
                self.state["transfer_speed_bps"] = None
                self.state["eta_seconds"] = None
                self.state["message"] = "Cancelling task..."
                hook = self._abort_hook
        if hook is not None:
            try:
                hook()
            except Exception:
                pass

    def is_cancelled(self, generation_id: Optional[int] = None) -> bool:
        with self._lock:
            if generation_id is not None and generation_id != self._generation_id:
                return True
            return self._cancel_requested or self._cancel_event.is_set()

    def is_generation_active(self, generation_id: int) -> bool:
        with self._lock:
            return (
                generation_id == self._generation_id
                and self.state["status"] == "running"
                and not self._cancel_requested
                and not self._cancel_event.is_set()
            )

    def set_stage(self, stage: str, generation_id: Optional[int] = None):
        with self._lock:
            if generation_id is not None and generation_id != self._generation_id:
                return
            if self.state["status"] in ("cancelling", "cancelled"):
                return
            self.state["stage"] = stage

    def set_total_items(self, total: int, generation_id: Optional[int] = None):
        with self._lock:
            if generation_id is not None and generation_id != self._generation_id:
                return
            self.state["total_items"] = max(total, 1)

    def start_task(
        self,
        task_type: str,
        total_items: int = 1,
        message: str = "Starting...",
        stage: Optional[str] = None,
        session_title: Optional[str] = None,
        dry_run: Optional[bool] = None,
    ) -> bool:
        with self._lock:
            if self.state["status"] in ("running", "cancelling"):
                return False
            if self._active_thread is not None and self._active_thread.is_alive():
                return False
            self._generation_id += 1
            self._cancel_requested = False
            self._cancel_event.clear()
            self._done_event.clear()
            self._abort_hook = None
            self._active_thread = None
            self._started_mono = time.monotonic()
            self._speed_samples = []
            self._last_transfer_mono = None
            if task_type not in ("regenerate_queue", "regenerate_single"):
                self._regen_pending = []
                self._regen_active_sha = None
            tot = max(total_items, 1)
            stype_map = {
                "prepare_all": ("preparation", "Metadata Preparation Session"),
                "prepare_single": ("preparation", "Clip preparation"),
                "retry_failed": ("preparation", "Retry failed clips"),
                "upload_batch": ("upload", "Scheduled upload"),
                "upload_now": ("upload", "Immediate upload"),
                "regenerate_queue": ("regeneration", "Metadata regeneration"),
                "regenerate_single": ("regeneration", "Metadata regeneration"),
            }
            s_type, s_title = stype_map.get(task_type, ("system", f"Task: {task_type}"))
            if session_title:
                s_title = session_title
            try:
                self._session_id = activity_service.start_session(
                    session_type=s_type,
                    title=s_title,
                    total_items=tot,
                    metadata={"task_type": task_type, "generation_id": self._generation_id, **({"dry_run": bool(dry_run)} if dry_run is not None else {})},
                )
            except Exception:
                self._session_id = None
            self.state = {
                "operation_id": f"op_{self._generation_id}_{int(time.time())}",
                "session_id": self._session_id,
                "generation_id": self._generation_id,
                "type": task_type,
                "dry_run": bool(dry_run) if dry_run is not None else False,
                "stage": stage or task_type,
                "stage_label": "Starting",
                "status": "running",
                "progress": 0,
                "progress_mode": "clips",
                "indeterminate": False,
                "message": message,
                "current_item": None,
                "current_sha256": None,
                "current_index": 0,
                "total_items": tot,
                "processed_items": 0,
                "succeeded_items": 0,
                "failed_items": 0,
                "skipped_items": 0,
                "cancelled_items": 0,
                "uncertain_items": 0,
                "remaining_items": tot,
                "bytes_sent": 0,
                "total_bytes": 0,
                "batch_bytes_sent": 0,
                "batch_total_bytes": 0,
                "file_progress": 0,
                "transfer_speed_bps": None,
                "eta_seconds": None,
                "cancel_requested": False,
                "completion_outcome": None,
                "failed_shas": [],
                "error": None,
                "started_at": datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST"),
                "elapsed_ms": 0,
            }
            return True

    def set_item_stage(
        self,
        stage: str,
        stage_label: str,
        current_item: Optional[str] = None,
        current_sha256: Optional[str] = None,
        current_index: Optional[int] = None,
        indeterminate: bool = False,
        message: Optional[str] = None,
        generation_id: Optional[int] = None,
    ):
        with self._lock:
            if generation_id is not None and generation_id != self._generation_id:
                return
            if self.state["status"] in ("cancelling", "cancelled") or self._cancel_requested:
                return
            self.state["stage"] = stage
            self.state["stage_label"] = stage_label
            self.state["indeterminate"] = bool(indeterminate)
            if current_item is not None:
                self.state["current_item"] = current_item
            if current_sha256 is not None:
                self.state["current_sha256"] = current_sha256
            if current_index is not None:
                self.state["current_index"] = current_index
            if message is not None:
                self.state["message"] = message

    def reset_transfer_metrics(self, generation_id: Optional[int] = None) -> None:
        """Resets per-clip byte transfer and smoothing state between clips or retries."""
        with self._lock:
            if generation_id is not None and generation_id != self._generation_id:
                return
            self._speed_samples = []
            self._last_transfer_mono = None
            self.state["bytes_sent"] = 0
            self.state["total_bytes"] = 0
            self.state["file_progress"] = 0
            self.state["transfer_speed_bps"] = None
            self.state["eta_seconds"] = None

    def update_transfer_progress(
        self,
        bytes_confirmed: int,
        total_bytes: int,
        phase: str = "transferring",
        batch_bytes_prior: int = 0,
        batch_total_bytes: int = 0,
        generation_id: Optional[int] = None,
    ):
        with self._lock:
            if generation_id is not None and generation_id != self._generation_id:
                return
            if self.state["status"] in ("cancelling", "cancelled") or self._cancel_requested:
                return
            now = time.monotonic()
            tot = max(0, int(total_bytes))
            sent = max(0, int(bytes_confirmed))
            if tot > 0:
                sent = min(sent, tot)
            # Never regress confirmed offset within the same file
            if sent < self.state.get("bytes_sent", 0) and tot == self.state.get("total_bytes", 0):
                sent = self.state["bytes_sent"]
            self.state["bytes_sent"] = sent
            self.state["total_bytes"] = tot
            self.state["file_progress"] = int((sent / tot) * 100) if tot > 0 else 0

            if batch_total_bytes > 0:
                self.state["progress_mode"] = "bytes"
                self.state["batch_total_bytes"] = int(batch_total_bytes)
                self.state["batch_bytes_sent"] = min(int(batch_total_bytes), int(batch_bytes_prior) + sent)
                self.state["progress"] = int((self.state["batch_bytes_sent"] / batch_total_bytes) * 100)
            else:
                self.state["progress_mode"] = "clips"

            if phase == "confirming":
                self.state["stage"] = "awaiting_confirmation"
                self.state["stage_label"] = "Awaiting YouTube confirmation"
                self.state["indeterminate"] = True
                self.state["transfer_speed_bps"] = None
                self.state["eta_seconds"] = None
            else:
                self.state["stage"] = "transferring_video"
                self.state["stage_label"] = "Transferring video"
                self.state["indeterminate"] = False
                if not self._speed_samples or sent > self._speed_samples[-1][1]:
                    self._speed_samples.append((now, sent))
                    self._last_transfer_mono = now
                    if len(self._speed_samples) > 6:
                        self._speed_samples.pop(0)
                if len(self._speed_samples) >= 2:
                    dt = self._speed_samples[-1][0] - self._speed_samples[0][0]
                    db = self._speed_samples[-1][1] - self._speed_samples[0][1]
                    if dt >= 0.35 and db > 0:
                        spd = db / dt
                        self.state["transfer_speed_bps"] = round(spd, 1)
                        rem_bytes = max(0, tot - sent)
                        self.state["eta_seconds"] = int(rem_bytes / spd) if tot > 0 and spd > 0 else None
                    else:
                        self.state["transfer_speed_bps"] = None
                        self.state["eta_seconds"] = None
                else:
                    self.state["transfer_speed_bps"] = None
                    self.state["eta_seconds"] = None

    def update_progress(
        self,
        processed: int,
        message: str,
        current_item: Optional[str] = None,
        stage: Optional[str] = None,
        sub_progress: float = 0.0,
        generation_id: Optional[int] = None,
        succeeded: Optional[int] = None,
        failed: Optional[int] = None,
        skipped: Optional[int] = None,
        cancelled: Optional[int] = None,
        uncertain: Optional[int] = None,
        stage_label: Optional[str] = None,
        current_sha256: Optional[str] = None,
        current_index: Optional[int] = None,
        indeterminate: Optional[bool] = None,
    ):
        with self._lock:
            if generation_id is not None and generation_id != self._generation_id:
                return
            if self.state["status"] in ("cancelling", "cancelled") or self._cancel_requested:
                return
            # Stage 11.3C.3 Batch C: Coalesce redundant same-item progress updates within 150ms
            _now_ts = time.monotonic()
            _last_ts = getattr(self, "_last_progress_ts", 0.0)
            if (
                (_now_ts - _last_ts) < 0.15
                and processed == self.state.get("processed_items")
                and (stage is None or stage == self.state.get("stage"))
                and (current_item is None or current_item == self.state.get("current_item"))
                and (current_sha256 is None or current_sha256 == self.state.get("current_sha256"))
                and succeeded is None and failed is None and skipped is None and cancelled is None and uncertain is None
            ):
                return
            self._last_progress_ts = _now_ts
            self.state["processed_items"] = processed
            if succeeded is not None:
                self.state["succeeded_items"] = succeeded
            if failed is not None:
                self.state["failed_items"] = failed
            if skipped is not None:
                self.state["skipped_items"] = skipped
            if cancelled is not None:
                self.state["cancelled_items"] = cancelled
            if uncertain is not None:
                self.state["uncertain_items"] = uncertain
            total = max(self.state.get("total_items") or 1, 1)
            self.state["remaining_items"] = max(0, total - processed)
            # Calculate overall percentage safely and clamp strictly to [0, 100]
            if self.state.get("progress_mode") != "bytes":
                pct = int(((processed + max(0.0, min(1.0, sub_progress))) / total) * 100)
                self.state["progress"] = max(0, min(100, pct))
            self.state["message"] = message
            if stage:
                self.state["stage"] = stage
            if stage_label is not None:
                self.state["stage_label"] = stage_label
            if current_item:
                self.state["current_item"] = current_item
            if current_sha256 is not None:
                self.state["current_sha256"] = current_sha256
            if current_index is not None:
                self.state["current_index"] = current_index
            if indeterminate is not None:
                self.state["indeterminate"] = bool(indeterminate)

    def finish_task(
        self,
        success: bool = True,
        message: Optional[str] = None,
        error: Optional[str] = None,
        stage: Optional[str] = None,
        generation_id: Optional[int] = None,
        succeeded: Optional[int] = None,
        failed: Optional[int] = None,
        skipped: Optional[int] = None,
        cancelled: Optional[int] = None,
        uncertain: Optional[int] = None,
        completion_outcome: Optional[str] = None,
        failed_shas: Optional[List[str]] = None,
    ):
        with self._lock:
            if generation_id is not None and generation_id != self._generation_id:
                return
            import re
            cleaned_err = None
            if error:
                cleaned_err = re.sub(r'AIza[0-9A-Za-z-_]{35}', '[REDACTED_KEY]', str(error))
                cleaned_err = re.sub(r'key=[0-9A-Za-z-_]+', 'key=[REDACTED]', cleaned_err)
            cleaned_msg = None
            if message:
                cleaned_msg = re.sub(r'AIza[0-9A-Za-z-_]{35}', '[REDACTED_KEY]', str(message))
                cleaned_msg = re.sub(r'key=[0-9A-Za-z-_]+', 'key=[REDACTED]', cleaned_msg)

            if succeeded is not None:
                self.state["succeeded_items"] = succeeded
            if failed is not None:
                self.state["failed_items"] = failed
            if skipped is not None:
                self.state["skipped_items"] = skipped
            if cancelled is not None:
                self.state["cancelled_items"] = cancelled
            if uncertain is not None:
                self.state["uncertain_items"] = uncertain
            if failed_shas is not None:
                self.state["failed_shas"] = list(failed_shas)

            total = max(self.state.get("total_items") or 0, 0)
            proc = (
                int(self.state.get("succeeded_items", 0))
                + int(self.state.get("failed_items", 0))
                + int(self.state.get("skipped_items", 0))
                + int(self.state.get("uncertain_items", 0))
            )
            if proc > 0:
                self.state["processed_items"] = min(total, proc) if total > 0 else proc
            _cur_proc = int(self.state.get("processed_items", 0))
            _cur_canc = int(self.state.get("cancelled_items", 0))
            if (self._cancel_requested or self._cancel_event.is_set() or self.state["status"] == "cancelling") and _cur_canc == 0 and total > _cur_proc:
                _cur_canc = max(0, total - _cur_proc)
                self.state["cancelled_items"] = _cur_canc
            elif (not success) and not (self._cancel_requested or self._cancel_event.is_set() or self.state["status"] == "cancelling"):
                # Reconcile fatal/unhandled failure so terminal UI never shows 0/1 processed, 0 failed, 1 remaining.
                if total > (_cur_proc + _cur_canc):
                    _unaccounted = total - (_cur_proc + _cur_canc)
                    self.state["failed_items"] = int(self.state.get("failed_items", 0)) + _unaccounted
                    _cur_proc = min(total, _cur_proc + _unaccounted)
                    self.state["processed_items"] = _cur_proc
            self.state["remaining_items"] = max(0, total - _cur_proc - _cur_canc)
            self.state["indeterminate"] = False
            self.state["transfer_speed_bps"] = None
            self.state["eta_seconds"] = None
            if self._started_mono is not None:
                self.state["elapsed_ms"] = int((time.monotonic() - self._started_mono) * 1000)

            late_cancel_after_full_completion = (
                bool(success)
                and total > 0
                and int(self.state.get("processed_items", 0)) >= total
                and self.state["remaining_items"] == 0
                and int(self.state.get("uncertain_items", 0)) == 0
                and int(self.state.get("failed_items", 0)) == 0
            )
            if (self._cancel_requested or self._cancel_event.is_set() or self.state["status"] == "cancelling") and not late_cancel_after_full_completion:
                self.state["status"] = "cancelled"
                self.state["stage"] = "cancelled"
                self.state["stage_label"] = "Cancelled"
                self.state["completion_outcome"] = "cancelled"
                self.state["message"] = cleaned_msg or "Task cancelled by user."
                self.state["error"] = None
            else:
                has_uncertain = int(self.state.get("uncertain_items", 0)) > 0
                has_failed = int(self.state.get("failed_items", 0)) > 0
                self.state["status"] = "completed" if success else "error"
                self.state["stage"] = stage or ("completed" if success else "failed")
                if completion_outcome:
                    self.state["completion_outcome"] = completion_outcome
                elif not success:
                    self.state["completion_outcome"] = "failed"
                elif has_uncertain:
                    self.state["completion_outcome"] = "completed_uncertain"
                elif has_failed:
                    self.state["completion_outcome"] = "completed_with_failures"
                else:
                    self.state["completion_outcome"] = "completed_success"
                self.state["stage_label"] = {
                    "completed_success": "Completed successfully",
                    "completed_with_failures": "Completed with failures",
                    "completed_uncertain": "Completed with uncertain uploads",
                    "paused": "Paused",
                    "cancelled": "Cancelled",
                    "failed": "Failed to complete",
                }.get(self.state["completion_outcome"], "Completed")
                self.state["progress"] = 100 if (success and not has_failed and not has_uncertain) else min(100, max(0, self.state["progress"]))
                if cleaned_msg:
                    self.state["message"] = cleaned_msg
                if cleaned_err:
                    self.state["error"] = cleaned_err
            self._cancel_requested = False
            self._cancel_event.clear()
            self._abort_hook = None
            self._active_thread = None
            sid = self._session_id
            if sid:
                try:
                    _sess_status = (
                        "cancelled"
                        if self.state["status"] == "cancelled"
                        else ("failed" if self.state["status"] == "error" else None)
                    )
                    _sess_summary = (
                        (self.state.get("error") or self.state.get("message"))
                        if self.state["status"] == "error"
                        else (self.state.get("message") or self.state.get("error"))
                    )
                    activity_service.complete_session(
                        sid,
                        status=_sess_status,
                        succeeded_items=int(self.state.get("succeeded_items", 0)),
                        failed_items=int(self.state.get("failed_items", 0)),
                        cancelled_items=int(self.state.get("cancelled_items", 0)),
                        uncertain_items=int(self.state.get("uncertain_items", 0)),
                        summary=_sess_summary,
                    )
                except Exception:
                    pass
                self._session_id = None
            self._done_event.set()

    def get_session_id(self, generation_id: Optional[int] = None) -> Optional[str]:
        with self._lock:
            if generation_id is not None and generation_id != self._generation_id:
                return None
            return self._session_id

    def cancel_task(self, message: str = "Task cancelled by user.", generation_id: Optional[int] = None):
        with self._lock:
            if generation_id is not None and generation_id != self._generation_id:
                return
            total = max(int(self.state.get("total_items") or 0), 0)
            _c_proc = int(self.state.get("processed_items", 0))
            _c_canc = max(int(self.state.get("cancelled_items", 0)), max(0, total - _c_proc))
            self.state["cancelled_items"] = _c_canc
            self.state["remaining_items"] = max(0, total - _c_proc - _c_canc)
            self.state["indeterminate"] = False
            self.state["status"] = "cancelled"
            self.state["stage"] = "cancelled"
            self.state["completion_outcome"] = "cancelled"
            self.state["message"] = message
            self.state["error"] = None
            self._cancel_requested = False
            self._cancel_event.clear()
            self._abort_hook = None
            self._active_thread = None
            sid = self._session_id
            if sid:
                try:
                    activity_service.complete_session(
                        sid,
                        status="cancelled",
                        succeeded_items=int(self.state.get("succeeded_items", 0)),
                        failed_items=int(self.state.get("failed_items", 0)),
                        cancelled_items=_c_canc,
                        uncertain_items=int(self.state.get("uncertain_items", 0)),
                        summary=message,
                    )
                except Exception:
                    pass
                self._session_id = None
            self._done_event.set()

    def wait_for_completion(self, timeout: float = 2.0) -> bool:
        """Waits up to timeout seconds for the active worker to finish cleanly. Does NOT force-reset state."""
        return self._done_event.wait(timeout=timeout)

    def run_if_active(self, generation_id: int, fn: Callable[[], Any]) -> Tuple[bool, Any]:
        """
        Atomically verifies under task lock that generation_id is still active and
        uncancelled before executing fn (e.g. SQLite metadata commit).
        Returns (executed: bool, result: Any).
        """
        with self._lock:
            if not self.is_generation_active(generation_id):
                return False, None
            return True, fn()

    def add_total_items(self, delta: int, generation_id: Optional[int] = None) -> None:
        with self._lock:
            if generation_id is not None and generation_id != self._generation_id:
                return
            if delta == 0:
                return
            tot = max(0, int(self.state.get("total_items", 0)) + int(delta))
            proc = int(self.state.get("processed_items", 0))
            tot = max(tot, proc)
            self.state["total_items"] = tot
            self.state["remaining_items"] = max(0, tot - proc)
            if tot > 0 and self.state.get("progress_mode") == "clips":
                self.state["progress"] = min(100, int((proc / tot) * 100))

    def _sync_regen_queue_state(self) -> None:
        pending_shas = [it["sha256"] for it in self._regen_pending]
        positions = {sha: idx + 1 for idx, sha in enumerate(pending_shas)}
        self.state["regen_queue"] = {
            "active_sha": self._regen_active_sha,
            "pending_shas": pending_shas,
            "positions": positions,
        }

    def enqueue_regeneration(self, items: List[Dict[str, Any]], generation_id: Optional[int] = None) -> Dict[str, Any]:
        with self._lock:
            if generation_id is not None and generation_id != self._generation_id:
                return {"queued_shas": [], "skipped_duplicate_shas": []}
            if self.state["status"] in ("cancelling", "cancelled") or self._cancel_requested:
                return {"queued_shas": [], "skipped_duplicate_shas": [], "cancelling": True}
            existing = {it["sha256"] for it in self._regen_pending}
            if self._regen_active_sha:
                existing.add(self._regen_active_sha)
            queued_shas: List[str] = []
            skipped_dups: List[str] = []
            for it in items:
                sha = it["sha256"]
                if sha in existing:
                    skipped_dups.append(sha)
                    continue
                existing.add(sha)
                self._regen_pending.append(dict(it))
                queued_shas.append(sha)
            self._sync_regen_queue_state()
            return {"queued_shas": queued_shas, "skipped_duplicate_shas": skipped_dups}

    def pop_next_regeneration(self, generation_id: int) -> Optional[Dict[str, Any]]:
        with self._lock:
            if not self.is_generation_active(generation_id):
                self._regen_active_sha = None
                self._sync_regen_queue_state()
                return None
            if not self._regen_pending:
                self._regen_active_sha = None
                self._sync_regen_queue_state()
                return None
            nxt = self._regen_pending.pop(0)
            self._regen_active_sha = nxt["sha256"]
            self._sync_regen_queue_state()
            return nxt

    def clear_active_regeneration(self, generation_id: Optional[int] = None) -> None:
        with self._lock:
            if generation_id is not None and generation_id != self._generation_id:
                return
            self._regen_active_sha = None
            self._sync_regen_queue_state()

    def remove_pending_regeneration(self, sha256: str) -> bool:
        with self._lock:
            if self._regen_active_sha == sha256:
                return False
            before = len(self._regen_pending)
            self._regen_pending = [it for it in self._regen_pending if it["sha256"] != sha256]
            removed = len(self._regen_pending) < before
            if removed:
                self.add_total_items(-1, generation_id=self._generation_id)
                self._sync_regen_queue_state()
            return removed

    def drain_pending_regeneration(self) -> int:
        with self._lock:
            cnt = len(self._regen_pending)
            self._regen_pending = []
            self._regen_active_sha = None
            self._sync_regen_queue_state()
            return cnt

    def get_status(self) -> Dict[str, Any]:
        with self._lock:
            self._sync_regen_queue_state()
            snap = dict(self.state)
            snap["succeeded"] = int(snap.get("succeeded_items", 0) or 0)
            snap["failed"] = int(snap.get("failed_items", 0) or 0)
            snap["skipped"] = int(snap.get("skipped_items", 0) or 0)
            snap["cancelled"] = int(snap.get("cancelled_items", 0) or 0)
            snap["uncertain"] = int(snap.get("uncertain_items", 0) or 0)
            snap["remaining"] = int(snap.get("remaining_items", 0) or 0)
            snap["regen_queue"] = {
                "active_sha": self._regen_active_sha,
                "pending_shas": [it["sha256"] for it in self._regen_pending],
                "positions": {it["sha256"]: idx + 1 for idx, it in enumerate(self._regen_pending)},
            }
            if snap.get("status") in ("running", "cancelling") and self._started_mono is not None:
                snap["elapsed_ms"] = int((time.monotonic() - self._started_mono) * 1000)
                # Hide stale speed/ETA if transfer stalled > 5s
                if self._last_transfer_mono is not None and (time.monotonic() - self._last_transfer_mono) > 5.0:
                    snap["transfer_speed_bps"] = None
                    snap["eta_seconds"] = None
            return snap


task_manager = BackgroundTaskManager()


# =====================================================================
# Security Middleware (Host, Origin & Constant-Time CSRF Validation)
# =====================================================================

_ALLOWED_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


@app.before_request
def validate_security():
    """Validates loopback Host header, Origin/Referer, and CSRF tokens."""
    # 0. Loopback Host-header validation (DNS-rebinding protection)
    raw_host = (request.host or "").strip()
    if raw_host:
        host_only = raw_host.split(":", 1)[0].strip().lower()
        if raw_host.startswith("[") and "]" in raw_host:
            host_only = raw_host[1 : raw_host.index("]")].lower()
        if host_only not in _ALLOWED_LOOPBACK_HOSTS:
            logger.warning(f"Blocked request with untrusted Host header: {raw_host}")
            abort(403, description="Forbidden: Untrusted Host")

    if request.method in ("POST", "PUT", "DELETE", "PATCH"):
        # 1. Origin & Referer Validation
        origin = request.headers.get("Origin") or request.headers.get("Referer")
        if origin:
            from urllib.parse import urlparse
            parsed_origin = urlparse(origin)
            is_loopback = parsed_origin.hostname in _ALLOWED_LOOPBACK_HOSTS and parsed_origin.scheme == "http"
            if not is_loopback:
                logger.warning(f"Blocked request with untrusted origin: {origin}")
                abort(403, description="Forbidden: Untrusted Origin")

        # 2. Constant-time CSRF Token Validation
        client_token = request.headers.get("X-CSRF-Token") or ""
        if not (client_token and secrets.compare_digest(client_token, CSRF_TOKEN)):
            form_token = request.form.get("csrf_token") or ""
            if not (form_token and secrets.compare_digest(form_token, CSRF_TOKEN)):
                logger.warning("CSRF token missing or mismatch on mutating request")
                abort(403, description="Forbidden: Invalid or Missing CSRF Token")


# =====================================================================
# Helper Utilities
# =====================================================================

def safe_move_file(source: Path, destination_dir: Path) -> Path:
    """Moves a file safely to destination directory, resolving any name collisions."""
    destination_dir.mkdir(parents=True, exist_ok=True)
    target = destination_dir / source.name
    if target.exists():
        timestamp = datetime.now(IST).strftime("%Y%m%d_%H%M%S")
        target = destination_dir / f"{source.stem}_{timestamp}{source.suffix}"
    import shutil
    shutil.move(str(source), str(target))
    return target


def is_file_download_complete(file_path: Path, max_wait: float = 0.5) -> bool:
    """
    Verifies that a file is completely written, readable, and not locked.
    Uses non-blocking age check to avoid unnecessary delays on already-written files.
    Opens with read mode ('rb'), avoiding exclusive write locks that fail on Windows.
    """
    temp_extensions = {".crdownload", ".part", ".tmp", ".downloading"}
    if any(file_path.name.lower().endswith(ext) for ext in temp_extensions):
        return False
    if not file_path.is_file():
        return False

    try:
        st1 = file_path.stat()
        size1 = st1.st_size
        if size1 == 0:
            return False

        # If file was modified within the last 3 seconds, check size & mtime_ns stability
        age = time.time() - st1.st_mtime
        if age < 3.0:
            time.sleep(max_wait)
            if not file_path.is_file():
                return False
            st2 = file_path.stat()
            if st2.st_size != size1 or st2.st_mtime_ns != st1.st_mtime_ns:
                return False

        # Verify readability (read first 1KB) without exclusive write lock
        with open(file_path, "rb") as f:
            _ = f.read(1024)
        return True
    except (IOError, OSError, PermissionError):
        return False


def scan_pending_folder(
    pending_dir: Optional[Path] = None,
    db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Scans the Pending directory for video files and safely enqueues all unprocessed files.
    - Protected by shared SCAN_LOCK against concurrency.
    - Stable-file checks: avoids partially copied or locked files (run before acquiring SCAN_LOCK).
    - Content hash deduplication against uploads and active queue.
    - Preserves existing states (approved, scheduled, uncertain, failed, etc.).
    - Never moves, deletes, or uploads files during scanning.
    - Records detailed diagnostic messages in Activity Logs.
    """
    target_dir = pending_dir or get_pending_dir()
    target_dir.mkdir(parents=True, exist_ok=True)
    raw_candidates = sorted(
        (
            p for p in target_dir.iterdir()
            if p.is_file() and p.suffix.lower() in (".mp4", ".mov", ".mkv", ".webm")
        ),
        key=lambda p: p.name.lower(),
    )
    stable_candidates = []
    pre_skipped_unstable = 0
    for f in raw_candidates:
        if not is_file_download_complete(f):
            pre_skipped_unstable += 1
            logger.warning(f"[SCAN] File '{f.name}' is unstable or locked; skipping until stable.")
        else:
            stable_candidates.append(f)

    with SCAN_LOCK, database.scoped_db_connection(db_path=db_path):
        try:
            default_vis = str(get_setting("default_visibility", "private", db_path=db_path))
            default_cat = str(get_setting("default_category", "20", db_path=db_path))
        except Exception as db_err:
            logger.warning(f"[SCAN] Database not accessible during folder scan ({db_err}); aborting scan.")
            return {
                "scanned_total": 0,
                "imported_count": 0,
                "imported_items": [],
                "skipped_existing_queue": 0,
                "skipped_already_uploaded": 0,
                "skipped_unstable": 0,
                "errors": [f"Database inaccessible: {db_err}"],
            }

        scanned_total = len(raw_candidates)
        imported = []
        skipped_existing_queue = 0
        skipped_already_uploaded = 0
        skipped_unstable = pre_skipped_unstable
        errors = []

        for f in stable_candidates:
            # Verify file still exists after acquiring lock (no blocking sleep inside SCAN_LOCK)
            if not f.is_file():
                skipped_unstable += 1
                logger.warning(f"[SCAN] File '{f.name}' disappeared before enqueue; skipping.")
                continue

            try:
                file_hash = _get_cached_sha256(f)

                # 2. Check if already uploaded in uploads table
                dup = check_duplicate(f, db_path=db_path, file_hash=file_hash)
                if dup:
                    skipped_already_uploaded += 1
                    logger.info(f"[SCAN] File '{f.name}' (hash {file_hash[:12]}...) already in upload history; skipping.")
                    continue

                # 3. Check if already in active queue
                existing_queue = get_queue_item(file_hash, db_path=db_path)
                if existing_queue:
                    skipped_existing_queue += 1
                    continue

                # 4. Enqueue new pending clip
                queue_item = enqueue_clip(
                    file_path=f,
                    visibility=default_vis,
                    category_id=default_cat,
                    db_path=db_path,
                    file_hash=file_hash,
                )
                imported.append(queue_item)
                logger.info(f"[SCAN] Imported new pending clip: '{f.name}' (Creator: {queue_item.get('creator') or 'Unknown'})")

            except Exception as e:
                err_msg = f"Failed to scan/enqueue '{f.name}': {e}"
                logger.error(f"[SCAN] {err_msg}")
                errors.append(err_msg)

        result = {
            "scanned_total": scanned_total,
            "imported_count": len(imported),
            "imported_items": imported,
            "skipped_existing_queue": skipped_existing_queue,
            "skipped_already_uploaded": skipped_already_uploaded,
            "skipped_unstable": skipped_unstable,
            "errors": errors,
        }
        logger.info(
            f"[SCAN] Scan completed: {scanned_total} scanned, {len(imported)} new imported, "
            f"{skipped_existing_queue} already in queue, {skipped_already_uploaded} already uploaded."
        )
        _auto_prep_items = list(imported)
    if _auto_prep_items:
        _maybe_trigger_auto_prepare_on_scan(_auto_prep_items, db_path=db_path)
    return result


def _maybe_trigger_auto_prepare_on_scan(
    imported_items: List[Dict[str, Any]],
    *,
    db_path: Optional[Path] = None,
) -> int:
    """
    When ai_auto_generate_on_scan is explicitly enabled, queues newly completed,
    supported, non-manual, uncached pending clips for Gemini preparation without
    ever enabling auto-upload or duplicating in-flight workers.
    """
    try:
        raw_enabled = str(get_setting("ai_auto_generate_on_scan", "false", db_path=db_path)).strip().lower()
        if raw_enabled not in ("true", "1", "yes", "on"):
            return 0
    except Exception:
        return 0

    eligible: List[Dict[str, Any]] = []
    seen_shas = set()
    for item in imported_items or []:
        sha = str(item.get("sha256") or "").strip()
        if not sha or sha in seen_shas:
            continue
        seen_shas.add(sha)
        if item.get("status") != "pending":
            continue
        if item.get("metadata_manual"):
            continue
        title = str(item.get("title") or "").strip()
        if title and title != "(Pending Gemini Analysis)":
            continue
        fpath = Path(str(item.get("file_path") or ""))
        if not fpath.is_file() or fpath.suffix.lower() not in (".mp4", ".mov", ".mkv", ".webm"):
            continue
        if not is_file_download_complete(fpath):
            continue
        eligible.append(item)

    if not eligible:
        return 0

    if task_manager.is_running():
        logger.info(
            f"[AUTO-PREP] Deferred auto-generation for {len(eligible)} scanned clip(s): another background task is active."
        )
        return 0

    claimed = task_manager.start_task(
        "auto_prepare_scan",
        total_items=len(eligible),
        message=f"Auto-preparing {len(eligible)} newly scanned clip(s)...",
        stage="file_preparation",
    )
    if not claimed:
        return 0

    gen_id = task_manager.get_generation_id()

    def worker():
        run_preparation_pipeline(eligible, task_type="auto_prepare_scan", generation_id=gen_id)

    t = threading.Thread(target=worker, daemon=True, name="AutoPrepOnScan")
    task_manager.register_worker_thread(t, generation_id=gen_id)
    t.start()
    logger.info(f"[AUTO-PREP] Queued {len(eligible)} newly scanned clip(s) for Gemini preparation.")
    return len(eligible)


# Initialize Background Folder Monitoring Service (default 5s; overridden by monitor_interval_seconds)
folder_monitor = FolderMonitoringService(
    pending_dir=get_pending_dir,
    scan_interval=5.0,
    scan_func=scan_pending_folder,
)


def _sync_folder_monitor_interval(db_path: Optional[Path] = None) -> float:
    """Applies persisted monitor_interval_seconds (5..300) to the active folder_monitor."""
    try:
        raw = get_setting("monitor_interval_seconds", 5, db_path=db_path)
        sec = max(5.0, min(300.0, float(raw if raw is not None else 5)))
    except Exception:
        sec = 5.0
    return folder_monitor.set_scan_interval(sec)

_COALESCED_SCAN_LOCK = threading.Lock()
_COALESCED_SCAN_STATE = {"running": False, "pending": False}


def request_coalesced_scan(reason: str = "watcher"):
    """Dispatch a background scan with max 1 active worker and 1 coalesced pending re-scan."""
    with _COALESCED_SCAN_LOCK:
        if _COALESCED_SCAN_STATE["running"]:
            _COALESCED_SCAN_STATE["pending"] = True
            return
        _COALESCED_SCAN_STATE["running"] = True

    def _worker():
        try:
            while True:
                try:
                    scan_pending_folder()
                except Exception as exc:
                    logger.warning(f"[MONITOR] Coalesced scan ({reason}) error: {exc}")
                with _COALESCED_SCAN_LOCK:
                    if _COALESCED_SCAN_STATE["pending"]:
                        _COALESCED_SCAN_STATE["pending"] = False
                        continue
                    _COALESCED_SCAN_STATE["running"] = False
                    break
        except Exception:
            with _COALESCED_SCAN_LOCK:
                _COALESCED_SCAN_STATE["running"] = False
                _COALESCED_SCAN_STATE["pending"] = False

    threading.Thread(target=_worker, daemon=True, name="SuCoalescedScan").start()


def _run_startup_scan_and_monitoring():
    """Startup: Scan Pending directory for unimported files and restore folder monitoring."""
    _skip_startup_scan = (
        os.environ.get("SHORTS_UPLOADER_SKIP_STARTUP_SCAN") == "1"
        or os.environ.get("SHORTS_UPLOADER_ISOLATED") == "1"
        or os.environ.get("SHORTSUPLOADER_ISOLATED_TEST") == "1"
        or os.environ.get("PYTEST_CURRENT_TEST") is not None
        or os.environ.get("TESTING") == "1"
    )
    if _skip_startup_scan:
        return
    try:
        _init_scan = scan_pending_folder()
        if _init_scan.get("imported_count", 0) > 0:
            logger.info(f"Startup scan imported {_init_scan['imported_count']} pending clip(s).")
    except Exception as _scan_err:
        logger.warning(f"Startup folder scan notice: {_scan_err}")

    # Restore persistent folder monitoring preference if previously enabled
    try:
        _sync_folder_monitor_interval()
        _monitoring_pref = str(get_setting("folder_monitoring", "false")).lower() == "true"
        if _monitoring_pref:
            folder_monitor.start(immediate_scan=False)
            logger.info("[STARTUP] Folder monitoring restored: ACTIVE")
    except Exception as _mon_err:
        logger.warning(f"Startup folder monitoring notice: {_mon_err}")

def _shutdown_task_manager() -> None:
    """Cooperatively cancels non-upload tasks and waits briefly for worker cleanup on process exit."""
    try:
        st = task_manager.get_status()
        cur_status = st.get("status")
        cur_type = st.get("type") or ""
        if cur_status in ("running", "cancelling") and cur_type not in ("upload_batch", "upload_now"):
            task_manager.request_cancel()
            task_manager.wait_for_completion(timeout=2.0)
    except Exception:
        pass


atexit.register(request_channel_shutdown)
atexit.register(_shutdown_task_manager)
atexit.register(lambda: folder_monitor.stop(timeout=2.0))
atexit.register(lambda: activity_service.shutdown_async_writer(timeout=3.0))


# =====================================================================
# Routes & API Endpoints
# =====================================================================

@app.before_request
def _enforce_test_isolation_guard():
    """Fail-closed guard ensuring Flask test clients never access or migrate production paths."""
    if app.config.get("TESTING") or test_isolation.is_test_context_active():
        test_isolation.assert_not_production_db(database.DEFAULT_DB_PATH, context="Flask request")
        test_isolation.assert_not_production_media(DEFAULT_PENDING_DIR, context="Flask pending dir")


@app.route("/")
def index():
    """Serves the primary Single-Page Application dashboard."""
    dry_run = True if _is_forced_dry_run() else (str(get_setting("dry_run", "true")).lower() == "true")
    oauth_status = get_oauth_status()
    staging_toast_demo = bool(
        _is_isolated_mode() and os.environ.get("SHORTSUPLOADER_STAGING_TOAST_DEMO") == "1"
    )
    staging_dialog_review = bool(
        _is_isolated_mode() and os.environ.get("SHORTSUPLOADER_STAGING_DIALOG_REVIEW") == "1"
    )
    resp = make_response(
        render_template(
            "index.html",
            csrf_token=CSRF_TOKEN,
            dry_run=dry_run,
            oauth=oauth_status,
            staging_toast_demo=staging_toast_demo,
            staging_dialog_review=staging_dialog_review,
        )
    )
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    resp.headers["Pragma"] = "no-cache"
    resp.headers["Expires"] = "0"
    return resp


from collections import OrderedDict

_SHA256_CACHE: "OrderedDict[Tuple[str, int, int], str]" = OrderedDict()
_SHA256_CACHE_LOCK = threading.Lock()
_SHA256_CACHE_MAX = 512


def _get_cached_sha256(path: Path) -> str:
    """Thread-safe LRU SHA-256 cache keyed by normalized path, mtime_ns, and size."""
    st1 = path.stat()
    key = (os.path.normcase(os.path.abspath(str(path))), st1.st_mtime_ns, st1.st_size)
    with _SHA256_CACHE_LOCK:
        cached = _SHA256_CACHE.get(key)
        if cached is not None:
            _SHA256_CACHE.move_to_end(key)
            return cached
    digest = compute_sha256(path).lower()
    st2 = path.stat()
    if st2.st_mtime_ns != st1.st_mtime_ns or st2.st_size != st1.st_size:
        # File changed during hashing; return fresh digest without caching unstable state
        return compute_sha256(path).lower()
    with _SHA256_CACHE_LOCK:
        _SHA256_CACHE[key] = digest
        _SHA256_CACHE.move_to_end(key)
        while len(_SHA256_CACHE) > _SHA256_CACHE_MAX:
            _SHA256_CACHE.popitem(last=False)
    return digest


def _format_duration_seconds(dur_s: Optional[float]) -> str:
    """Formats a persisted duration in seconds into M:SS without touching the filesystem."""
    if dur_s is None:
        return ""
    try:
        val = float(dur_s)
    except (TypeError, ValueError):
        return ""
    if val <= 0 or not math.isfinite(val):
        return ""
    total_sec = int(round(val))
    mins, secs = divmod(total_sec, 60)
    return f"{mins}:{secs:02d}"


def _resolve_media_duration(
    record: Dict[str, Any],
    *,
    uploaded_dir: Optional[Path] = None,
    pending_dir: Optional[Path] = None,
) -> Tuple[Optional[float], str]:
    """Resolves local MP4 duration across recorded file_path, Uploaded, and Pending dirs with SHA-256 and isolation guards."""
    persisted = record.get("duration_seconds")
    persisted_fmt = _format_duration_seconds(persisted)
    if persisted_fmt:
        return float(persisted), persisted_fmt

    isolated = _is_isolated_mode()
    expected_sha = str(record.get("sha256") or "").strip().lower()
    candidates: List[Path] = []
    if record.get("file_path"):
        candidates.append(Path(record["file_path"]))
    fname = record.get("file_name")
    if fname and expected_sha:
        u_dir = uploaded_dir if uploaded_dir is not None else get_uploaded_dir()
        p_dir = pending_dir if pending_dir is not None else get_pending_dir()
        candidates.append(u_dir / fname)
        candidates.append(p_dir / fname)
        if not isolated:
            candidates.append(DEFAULT_UPLOADED_DIR / fname)

    seen = set()
    for cand in candidates:
        try:
            norm_key = os.path.normcase(os.path.abspath(str(cand)))
            if norm_key in seen:
                continue
            seen.add(norm_key)
            if isolated and _is_production_media_path(cand):
                continue
            if not cand.is_file():
                continue
            if expected_sha and _get_cached_sha256(cand) != expected_sha:
                continue
            dur_s, dur_fmt = get_video_duration_info(cand)
            if dur_fmt:
                return dur_s, dur_fmt
        except Exception:
            continue
    return None, ""


@app.before_request
def _su_enter_db_scope():
    ctx = database.scoped_db_connection()
    ctx.__enter__()
    from flask import g
    g._su_db_scope = ctx


@app.teardown_request
def _su_exit_db_scope(exc):
    from flask import g
    ctx = getattr(g, "_su_db_scope", None)
    if ctx is not None:
        g._su_db_scope = None
        ctx.__exit__(type(exc) if exc else None, exc, exc.__traceback__ if exc else None)


ALLOWED_DESKTOP_WINDOW_ACTIONS = frozenset({
    "minimize",
    "toggle_maximize",
    "close",
    "start_drag",
    "start_resize_n",
    "start_resize_s",
    "start_resize_e",
    "start_resize_w",
    "start_resize_ne",
    "start_resize_nw",
    "start_resize_se",
    "start_resize_sw",
    "system_menu",
})
_desktop_window_handler = None
_desktop_folder_picker = None


def register_desktop_window_handler(handler) -> None:
    """Registers the trusted desktop shell handler for frameless window actions."""
    global _desktop_window_handler
    _desktop_window_handler = handler


def register_desktop_folder_picker(picker) -> None:
    """Registers a thread-safe Qt main-thread folder picker callback (title, initial_dir) -> str."""
    global _desktop_folder_picker
    _desktop_folder_picker = picker


def pick_native_folder(title: str = "Select DexPort Media Workspace", initial_dir: str = "") -> Dict[str, Any]:
    """Opens the native Windows folder picker safely via the Qt main-thread bridge (or PowerShell fallback)."""
    if any(os.environ.get(k) == "1" for k in ("SHORTSUPLOADER_TEST_MODE", "SHORTSUPLOADER_ISOLATED_TEST", "SHORTSUPLOADER_STRICT_ISOLATION")):
        sim_path = str(initial_dir or "").strip()
        if not sim_path:
            pend = os.environ.get("SHORTSUPLOADER_PENDING_DIR") or ""
            sim_path = str(Path(pend).parent) if pend else str(Path(tempfile.gettempdir()) / "DexPort_Isolated_Media")
        return {"ok": True, "supported": True, "cancelled": False, "path": sim_path, "simulated": True}

    picker = _desktop_folder_picker
    if picker is not None:
        try:
            chosen = str(picker(title, str(initial_dir or "").strip()) or "").strip()
            if not chosen:
                return {"ok": True, "supported": True, "cancelled": True, "path": None}
            return {"ok": True, "supported": True, "cancelled": False, "path": str(Path(chosen))}
        except Exception as exc:
            logger.error(f"Desktop folder picker failed: {exc}")
            return {"ok": False, "supported": True, "cancelled": False, "path": None, "error": str(exc)}

    # Non-desktop / headless fallback (e.g. browser-only mode)
    if sys.platform != "win32":
        return {"ok": False, "supported": False, "cancelled": False, "path": None, "error": "Native folder picker is unavailable on this platform."}
    try:
        safe_title = title.replace("'", "''")
        safe_init = str(initial_dir or "").strip().replace("'", "''")
        ps = (
            "Add-Type -AssemblyName System.Windows.Forms;"
            "$f = New-Object System.Windows.Forms.Form;"
            "$f.TopMost = $true; $f.StartPosition = 'CenterScreen'; $f.ShowInTaskbar = $false;"
            "$f.Width = 0; $f.Height = 0; $f.Opacity = 0;"
            "$d = New-Object System.Windows.Forms.FolderBrowserDialog;"
            f"$d.Description = '{safe_title}';"
            "$d.ShowNewFolderButton = $true;"
            + (f"if (Test-Path -LiteralPath '{safe_init}') {{ $d.SelectedPath = '{safe_init}' }};" if safe_init else "")
            + "$f.Show(); $f.Activate(); $f.BringToFront();"
            "$res = $d.ShowDialog($f); $f.Close(); $f.Dispose();"
            "if ($res -eq [System.Windows.Forms.DialogResult]::OK) { Write-Output $d.SelectedPath }"
        )
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        res = subprocess.run(
            ["powershell", "-NoProfile", "-STA", "-Command", ps],
            capture_output=True,
            text=True,
            timeout=120,
            creationflags=creationflags,
        )
        chosen = (res.stdout or "").strip()
        if not chosen:
            return {"ok": True, "supported": True, "cancelled": True, "path": None}
        return {"ok": True, "supported": True, "cancelled": False, "path": str(Path(chosen))}
    except Exception as exc:
        logger.error(f"Fallback folder picker failed: {exc}")
        return {"ok": False, "supported": False, "cancelled": False, "path": None, "error": str(exc)}


def get_workspace_readiness(target: Optional[str] = None) -> Dict[str, Any]:
    """Checks whether the user's media workspace root and required subfolders exist on disk."""
    raw_root = str(get_setting("onboarding_media_root", "") or "").strip()
    configured_map = {
        "pending": str(get_setting("pending_folder", "") or "").strip(),
        "uploaded": str(get_setting("uploaded_folder", "") or "").strip(),
        "rejected": str(get_setting("rejected_folder", "") or "").strip(),
        "failed": str(get_setting("failed_folder", "") or "").strip(),
    }
    has_any_configured = bool(raw_root) or any(configured_map.values())
    if not has_any_configured:
        return {
            "ready": False,
            "configured": False,
            "media_root": "",
            "missing_reason": "not_configured",
            "missing_subfolders": ["pending", "uploaded", "rejected", "failed"],
            "folders": configured_map,
        }

    # Resolve root and subfolder paths strictly from configured settings (never hardcoded D:\YouTube\*)
    root_path: Optional[Path] = Path(raw_root) if raw_root else None
    if root_path is None:
        for val in configured_map.values():
            if val:
                root_path = Path(val).parent
                break

    sub_labels = {"pending": "Pending", "uploaded": "Uploaded", "rejected": "Rejected", "failed": "Failed"}
    resolved_folders: Dict[str, str] = {}
    missing_subfolders: List[str] = []

    root_exists = bool(root_path and root_path.is_dir())
    for key, leaf in sub_labels.items():
        explicit = configured_map[key]
        sub_path = Path(explicit) if explicit else (root_path / leaf if root_path else None)
        resolved_folders[key] = str(sub_path) if sub_path else ""
        if not (sub_path and sub_path.is_dir()):
            missing_subfolders.append(key)

    target_key = str(target or "").strip().lower()
    target_missing = bool(target_key in sub_labels and target_key in missing_subfolders)
    ready = root_exists and not missing_subfolders and not target_missing
    missing_reason = ""
    if not root_exists:
        missing_reason = "root_missing"
    elif missing_subfolders:
        missing_reason = "subfolders_missing"

    return {
        "ready": ready,
        "configured": True,
        "media_root": str(root_path) if root_path else "",
        "missing_reason": missing_reason,
        "missing_subfolders": missing_subfolders,
        "folders": resolved_folders,
    }


@app.route("/api/health", methods=["GET"])
def get_backend_health():
    """Lightweight loopback health and optional runtime identity endpoint (Stage 11.2B/11.3B)."""
    if request.args.get("detail") == "1":
        return jsonify(get_runtime_identity())
    return jsonify({"ok": True})


@app.route("/api/desktop/window-action", methods=["POST"])
def desktop_window_action():
    """Trusted, CSRF-protected loopback bridge for allowlisted frameless window controls."""
    if request.remote_addr not in ("127.0.0.1", "::1", None):
        return jsonify({"error": "Loopback access only"}), 403
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({"error": "Invalid payload"}), 400
    action = str(data.get("action") or "").strip()
    if action not in ALLOWED_DESKTOP_WINDOW_ACTIONS:
        return jsonify({"error": "Unsupported window action"}), 400
    handler = _desktop_window_handler
    if handler is None:
        return jsonify({"ok": False, "desktop": False})
    try:
        handler(action, data)
        return jsonify({"ok": True, "desktop": True})
    except Exception as exc:
        logger.debug(f"[DESKTOP_WINDOW] Action '{action}' error: {exc}")
        return jsonify({"ok": False, "error": "Window action failed"}), 500


@app.route("/api/status", methods=["GET"])
def get_system_status():
    """Returns aggregated system status, channel info, and metrics."""
    sync_published_state()

    oauth_status = get_oauth_status()

    # Non-blocking channel info (never performs synchronous OAuth/network calls on request thread)
    channel_info, yt_status_state = get_nonblocking_channel_status(oauth_status)

    if oauth_status.get("channel_title") and channel_info.get("channel_title") in ("Authenticated Channel", "Authorized"):
        channel_info["channel_title"] = oauth_status["channel_title"]
        if oauth_status.get("channel_id"):
            channel_info["channel_id"] = oauth_status["channel_id"]
        elif oauth_status.get("custom_url"):
            channel_info["channel_id"] = oauth_status["custom_url"]

    channel_info["avatar_url"] = "/api/channel/avatar"

    queued = list_queue()
    upload_counts, scheduled_uploads = database.get_uploads_status_snapshot()

    # Counts
    counts = {
        "pending": sum(1 for q in queued if q["status"] == "pending"),
        "metadata_ready": sum(1 for q in queued if q["status"] == "metadata_ready"),
        "approved": sum(1 for q in queued if q["status"] == "approved"),
        "uploading": sum(1 for q in queued if q["status"] == "uploading"),
        "scheduled": int(upload_counts.get("scheduled", 0)),
        "uploaded": int(upload_counts.get("uploaded", 0)),
        "published": int(upload_counts.get("published", 0)),
        "unverified": int(upload_counts.get("unverified", 0)),
        "failed": sum(1 for q in queued if q["status"] == "failed"),
        "uncertain": sum(1 for q in queued if q["status"] == "uncertain"),
    }

    _p_dir = get_pending_dir()
    _u_dir = get_uploaded_dir()
    _f_dir = get_failed_dir()
    _r_dir = get_rejected_dir()
    folder_stats = {
        "pending": len(list(_p_dir.glob("*.mp4"))) if _p_dir.exists() else 0,
        "uploaded": len(list(_u_dir.glob("*.mp4"))) if _u_dir.exists() else 0,
        "failed": len(list(_f_dir.glob("*.mp4"))) if _f_dir.exists() else 0,
        "rejected": len(list(_r_dir.glob("*.mp4"))) if _r_dir.exists() else 0,
    }

    now_ist = get_now_ist()
    today_str = now_ist.strftime("%Y-%m-%d")
    today_uploads_count = count_uploads_for_day(today_str)
    max_uploads_per_day = planner_service.get_max_uploads_per_day()
    dry_run = True if _is_forced_dry_run() else (str(get_setting("dry_run", "true")).lower() == "true")
    auto_upload = str(get_setting("auto_upload", "false")).lower() == "true"

    folder_monitoring_pref = str(get_setting("folder_monitoring", "false")).lower() == "true"

    settings_dict = {
        "max_uploads_per_day": max_uploads_per_day,
        "default_visibility": str(get_setting("default_visibility", "private")),
        "default_category": str(get_setting("default_category", "20")),
        "dry_run": dry_run,
        "forced_dry_run": _is_forced_dry_run(),
        "auto_upload": auto_upload,
        "performance_mode": str(get_setting("performance_mode", "balanced")),
        "folder_monitoring": folder_monitoring_pref,
    }

    # Enrich future scheduled items with local MP4 duration and sort chronologically (earliest publishAt first)
    # Exclude past-due unconfirmed scheduled rows from upcoming & confirmed future counts
    from database import parse_utc_iso

    now_utc_dt = datetime.now(timezone.utc)
    scheduled_items = []
    past_due_unconfirmed_sched = 0
    for u in scheduled_uploads:
        u_dict = dict(u)
        dt_pub = parse_utc_iso(u_dict.get("publish_at"))
        sync_st = str(u_dict.get("youtube_sync_state") or "unverified").lower()
        if dt_pub is None or dt_pub <= now_utc_dt:
            past_due_unconfirmed_sched += 1
            continue
        persisted_dur = u_dict.get("duration_seconds")
        persisted_fmt = _format_duration_seconds(persisted_dur)
        if persisted_fmt:
            u_dict["duration_seconds"] = float(persisted_dur)
            u_dict["duration_formatted"] = persisted_fmt
        else:
            dur_sec, fmt = _resolve_media_duration(u_dict, uploaded_dir=_u_dir, pending_dir=_p_dir)
            u_dict["duration_seconds"] = dur_sec
            u_dict["duration_formatted"] = fmt
        scheduled_items.append(u_dict)

    counts["scheduled"] = max(0, counts["scheduled"] - past_due_unconfirmed_sched)
    counts["pending_confirmation"] = counts.get("unverified", 0) + past_due_unconfirmed_sched

    def _sched_sort_key(rec: Dict[str, Any]) -> Tuple[int, float]:
        dt = parse_utc_iso(rec.get("publish_at"))
        if dt is not None:
            return (0, dt.timestamp())
        return (1, float("inf"))

    scheduled_items.sort(key=_sched_sort_key)

    gemini_configured = bool(settings_service.get_gemini_key_status().get("configured"))

    return jsonify({
        "now_ist": now_ist.strftime("%Y-%m-%d %H:%M:%S IST"),
        "channel": channel_info,
        "youtube_status_state": yt_status_state,
        "oauth": oauth_status,
        "gemini_configured": gemini_configured,
        "counts": counts,
        "folder_stats": folder_stats,
        "today_uploads": today_uploads_count,
        "max_uploads_per_day": max_uploads_per_day,
        "dry_run": dry_run,
        "forced_dry_run": _is_forced_dry_run(),
        "auto_upload": auto_upload,
        "folder_monitoring": folder_monitor.is_active(),
        "monitoring_status": folder_monitor.get_status(),
        "scheduled_releases": scheduled_items,
        "settings": settings_dict,
        "task_status": task_manager.get_status(),
        "csrf_token": CSRF_TOKEN,
    })


@app.route("/api/system/workspace-readiness", methods=["GET"])
def api_system_workspace_readiness():
    """Returns whether the user's workspace root and Pending/Uploaded/Rejected/Failed folders exist."""
    target = (request.args.get("target") or "").strip().lower() or None
    return jsonify(get_workspace_readiness(target=target))


@app.route("/api/system/open-external-url", methods=["POST"])
def api_system_open_external_url():
    """Safely opens an allowlisted Google URL in the user's primary browser."""
    data = request.get_json(silent=True) or {}
    url = str(data.get("url") or "").strip()
    if len(url) > 2200:
        return jsonify({"ok": False, "opened": False, "error": "URL exceeds safe length limit."}), 400
    from urllib.parse import parse_qs, unquote, urlparse
    parsed = urlparse(url)
    hostname = (parsed.hostname or "").lower()
    allowed_hosts = {
        "mail.google.com",
        "console.cloud.google.com",
        "aistudio.google.com",
    }
    if (
        parsed.scheme.lower() != "https"
        or hostname not in allowed_hosts
        or parsed.username is not None
        or parsed.password is not None
        or parsed.port not in (None, 443)
    ):
        return jsonify({"ok": False, "opened": False, "error": "URL is not allowlisted for external launch."}), 400
    qs = parse_qs(parsed.query, keep_blank_values=True)
    lower_qs_keys = {k.lower() for k in qs.keys()}
    decoded_url = unquote(unquote(url)).lower()
    if "authuser" in lower_qs_keys or "authuser=" in decoded_url:
        return jsonify({"ok": False, "opened": False, "error": "URL is not allowlisted for external launch."}), 400
    if hostname == "mail.google.com":
        if parsed.path != "/mail/" or qs.get("view") != ["cm"] or qs.get("fs") != ["1"]:
            return jsonify({"ok": False, "opened": False, "error": "URL is not allowlisted for external launch."}), 400
    if app.config.get("TESTING"):
        return jsonify({"ok": True, "opened": True, "simulated": True, "url": url}), 200
    try:
        import webbrowser
        opened = bool(webbrowser.open(url, new=2))
        if not opened and sys.platform == "win32":
            os.startfile(url)
            opened = True
        if opened:
            return jsonify({"ok": True, "opened": True}), 200
        return jsonify({"ok": False, "opened": False, "error": "Browser could not be opened."}), 500
    except Exception as exc:
        logger.warning(f"External browser launch failed: {exc}")
        return jsonify({"ok": False, "opened": False, "error": str(exc)}), 500


@app.route("/api/system/quick-action", methods=["POST"])
def api_system_quick_action():
    """Opens configured media folders in Windows Explorer or YouTube Studio in the default browser."""
    data = request.get_json(silent=True) or {}
    target = (data.get("target") or "").strip().lower()

    if target == "studio":
        url = "https://studio.youtube.com"
        if not app.config.get("TESTING"):
            import webbrowser
            webbrowser.open(url)
        return jsonify({"status": "ok", "target": "studio", "url": url})

    folder_keys = ("pending", "uploaded", "rejected", "failed")
    if target not in folder_keys:
        return jsonify({"error": f"Unknown quick action target: {target}"}), 400

    readiness = get_workspace_readiness(target=target)
    if not readiness.get("ready"):
        return jsonify({
            "error": "Select a workspace folder first so DexPort can create Pending, Uploaded, Rejected, and Failed folders.",
            "code": "WORKSPACE_NOT_CONFIGURED",
            "target": target,
            "readiness": readiness,
        }), 409

    folder_map = {
        "pending": Path(readiness["folders"]["pending"]),
        "uploaded": Path(readiness["folders"]["uploaded"]),
        "rejected": Path(readiness["folders"]["rejected"]),
        "failed": Path(readiness["folders"]["failed"]),
    }
    target_dir = folder_map[target]
    if not app.config.get("TESTING"):
        if sys.platform == "win32":
            os.startfile(str(target_dir))
        else:
            import webbrowser
            webbrowser.open(target_dir.as_uri())

    return jsonify({"status": "ok", "target": target, "path": str(target_dir)})


@app.route("/api/queue", methods=["GET"])
def get_queue_items():
    """Returns queued clips with parsed metadata and persisted duration (no per-row disk probing)."""
    limit_raw = request.args.get("limit")
    offset_raw = request.args.get("offset", "0")
    status_filter = request.args.get("status")
    search = request.args.get("search")

    if limit_raw is not None or status_filter or search:
        try:
            limit_val = min(1000, max(1, int(limit_raw))) if limit_raw is not None else None
        except ValueError:
            limit_val = None
        try:
            offset_val = max(0, int(offset_raw))
        except ValueError:
            offset_val = 0
        page = list_queue_paginated(
            limit=limit_val,
            offset=offset_val,
            status_filter=status_filter,
            search=search,
        )
        items = page["items"]
        total = page["total"]
        filtered_total = page["filtered_total"]
    else:
        items = list_queue()
        total = len(items)
        filtered_total = total

    parsed_items = []
    probe_count = 0
    for item in items:
        d = dict(item)
        d["hashtags_list"] = json.loads(d["hashtags"]) if d.get("hashtags") else []
        d["search_tags_list"] = json.loads(d["search_tags"]) if d.get("search_tags") else []
        dur_sec = d.get("duration_seconds")
        if dur_sec is not None:
            d["duration_seconds"] = dur_sec
            d["duration_formatted"] = format_duration(dur_sec)
        elif d.get("file_path") and probe_count < 10:
            probe_count += 1
            dur_sec, dur_fmt = get_video_duration_info(d["file_path"])
            d["duration_seconds"] = dur_sec
            d["duration_formatted"] = dur_fmt
        else:
            d["duration_seconds"] = None
            d["duration_formatted"] = ""
        parsed_items.append(d)
    return jsonify({
        "queue": parsed_items,
        "total": total,
        "filtered_total": filtered_total,
    })


def _finalize_temp_import_non_overwriting(tmp_part: Path, target_dir: Path, clean_name: str) -> Path:
    """
    Atomically promotes `tmp_part` into `target_dir` without ever overwriting an existing file.
    Uses NTFS hard-link (`os.link`), staging cross-volume copies to a hidden `.part` file first,
    with exclusive `O_CREAT | O_EXCL` fallback only when hard-links are unsupported.
    """
    stem = Path(clean_name).stem
    suffix = Path(clean_name).suffix
    timestamp = datetime.now(IST).strftime("%Y%m%d_%H%M%S")
    src_part = tmp_part
    cross_vol_stage: Optional[Path] = None

    try:
        if tmp_part.resolve().parent != target_dir.resolve():
            cross_vol_stage = target_dir / f".importing_stage_{secrets.token_hex(6)}.part"
            with open(tmp_part, "rb") as src_f, open(cross_vol_stage, "wb") as dst_f:
                shutil.copyfileobj(src_f, dst_f)
            src_part = cross_vol_stage

        for attempt in range(64):
            if attempt == 0:
                candidate = target_dir / clean_name
            elif attempt == 1:
                candidate = target_dir / f"{stem}_{timestamp}{suffix}"
            else:
                candidate = target_dir / f"{stem}_{timestamp}_{attempt - 1}{suffix}"

            try:
                os.link(str(src_part), str(candidate))
                try:
                    tmp_part.unlink()
                except OSError:
                    pass
                return candidate
            except FileExistsError:
                continue
            except OSError:
                # Filesystem without hard-link support: atomically promote completed .part file
                # without ever exposing an incomplete .mp4 or overwriting an existing file.
                if sys.platform == "win32":
                    import ctypes
                    _kernel32 = ctypes.windll.kernel32
                    # MoveFileExW with flags=0 atomically renames without replacing existing files.
                    if _kernel32.MoveFileExW(str(src_part), str(candidate), 0):
                        try:
                            if tmp_part.exists() and tmp_part != src_part:
                                tmp_part.unlink()
                        except OSError:
                            pass
                        return candidate
                    err_code = ctypes.get_last_error() or _kernel32.GetLastError()
                    if err_code in (80, 183):  # ERROR_FILE_EXISTS / ERROR_ALREADY_EXISTS
                        continue
                    raise OSError(err_code, f"MoveFileExW failed moving '{src_part}' to '{candidate}'")
                try:
                    fd = os.open(str(candidate), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                    os.close(fd)
                except FileExistsError:
                    continue
                try:
                    os.replace(str(src_part), str(candidate))
                    try:
                        if tmp_part.exists() and tmp_part != src_part:
                            tmp_part.unlink()
                    except OSError:
                        pass
                    return candidate
                except Exception:
                    try:
                        candidate.unlink()
                    except OSError:
                        pass
                    raise

        raise FileExistsError(f"Could not allocate unique destination for '{clean_name}' after 64 attempts.")
    finally:
        if cross_vol_stage is not None and cross_vol_stage.exists():
            try:
                cross_vol_stage.unlink()
            except OSError:
                pass


@app.route("/api/queue/import", methods=["POST"])
def import_clips():
    """Accepts uploaded MP4 files via drag-and-drop or file picker and enqueues them."""
    if "files" not in request.files:
        return jsonify({"error": "No files found in request"}), 400

    uploaded_files = request.files.getlist("files")
    if not uploaded_files or uploaded_files[0].filename == "":
        return jsonify({"error": "No files selected"}), 400

    imported = []
    target_dir = get_pending_dir()
    target_dir.mkdir(parents=True, exist_ok=True)

    default_vis = get_setting("default_visibility", "private")
    default_cat = get_setting("default_category", "20")

    with SCAN_LOCK, database.scoped_db_connection():
        for f in uploaded_files:
            raw_name = getattr(f, "filename", "") or ""
            clean_name = Path(raw_name).name
            if not clean_name:
                continue

            tmp_part = target_dir / f".importing_{secrets.token_hex(8)}.part"
            target_path = target_dir / clean_name
            created_target = False
            try:
                f.save(str(tmp_part))

                file_hash = compute_sha256(tmp_part)
                duplicate = check_duplicate(tmp_part, file_hash=file_hash)
                if duplicate:
                    _up_dir = get_uploaded_dir()
                    dup_dest = _up_dir / clean_name
                    if dup_dest.exists():
                        ts_dup = datetime.now(IST).strftime("%Y%m%d_%H%M%S")
                        dup_dest = _up_dir / f"{Path(clean_name).stem}_{ts_dup}_{secrets.token_hex(3)}{Path(clean_name).suffix}"
                    _up_dir.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(tmp_part), str(dup_dest))
                    continue

                target_path = _finalize_temp_import_non_overwriting(tmp_part, target_dir, clean_name)
                created_target = True

                queue_item = enqueue_clip(
                    file_path=target_path,
                    visibility=default_vis,
                    category_id=default_cat,
                    file_hash=file_hash,
                )
                imported.append(queue_item)
            except Exception as e:
                if tmp_part.exists():
                    try:
                        tmp_part.unlink()
                    except OSError:
                        pass
                if created_target and target_path.exists():
                    try:
                        target_path.unlink()
                    except OSError:
                        pass
                logger.error(f"Failed to import file '{clean_name}': {e}")

    logger.info(f"Imported {len(imported)} clip(s) into Pending directory.")
    return jsonify({
        "success": True,
        "imported_count": len(imported),
        "items": imported,
    })


@app.route("/api/queue/scan", methods=["POST"])
def scan_pending_endpoint():
    """Explicitly scans the configured Pending folder and imports unprocessed clips into the queue."""
    readiness = get_workspace_readiness(target="pending")
    if not readiness.get("ready"):
        return jsonify({
            "error": "Select a workspace folder first so DexPort can create Pending, Uploaded, Rejected, and Failed folders.",
            "code": "WORKSPACE_NOT_CONFIGURED",
            "target": "pending",
            "readiness": readiness,
        }), 409
    try:
        res = scan_pending_folder()
        return jsonify({
            "success": True,
            "message": f"Scan completed. Imported {res['imported_count']} new clip(s).",
            "imported": res["imported_count"],
            "scanned": res["scanned_total"],
            "result": res,
        })
    except Exception as e:
        logger.error(f"Error scanning pending directory: {e}")
        return jsonify({"error": str(e)}), 500


# =====================================================================
# Stage 10 Monitoring, Analytics, and Thumbnail Endpoints
# =====================================================================

@app.route("/api/monitoring/status", methods=["GET"])
def get_monitoring_status():
    """Returns the current status of the background folder monitoring service."""
    pref = str(get_setting("folder_monitoring", "false")).lower() == "true"
    status = folder_monitor.get_status()
    status["enabled"] = pref
    return jsonify(status)


@app.route("/api/monitoring/toggle", methods=["POST"])
def toggle_monitoring():
    """Toggles or sets the background folder monitoring state and persists preference."""
    data = request.get_json(silent=True) or {}
    current_pref = str(get_setting("folder_monitoring", "false")).lower() == "true"

    if "enabled" in data:
        target_state = bool(data["enabled"])
    else:
        target_state = not current_pref

    set_setting("folder_monitoring", str(target_state).lower())

    if target_state:
        _sync_folder_monitor_interval()
        success = folder_monitor.start(immediate_scan=True)
    else:
        success = folder_monitor.stop(timeout=3.0)

    status = folder_monitor.get_status()
    status["enabled"] = target_state
    status["success"] = success
    return jsonify(status)


@app.route("/api/analytics/publishing", methods=["GET"])
def get_publishing_analytics_endpoint():
    """
    Returns aggregated publishing activity counts by IST calendar day.
    Accepts ?days=7 (default) or ?days=30.
    """
    days_param = request.args.get("days", "7")
    try:
        days = int(days_param)
        if days < 1 or days > 90:
            return jsonify({"error": "Parameter 'days' must be between 1 and 90."}), 400
    except ValueError:
        return jsonify({"error": "Parameter 'days' must be an integer."}), 400

    try:
        data = get_publishing_analytics(days=days, db_path=database.DEFAULT_DB_PATH)
        return jsonify(data)
    except Exception as e:
        logger.error(f"Error generating publishing analytics: {e}")
        return jsonify({"error": str(e)}), 500


@app.route("/api/thumbnails/<video_id>", methods=["GET"])
def get_video_thumbnail_endpoint(video_id: str):
    """
    Retrieves and caches thumbnail for the given YouTube video ID.
    Validates ID format, checks local disk cache, queries remote or MP4, falls back to placeholder.
    """
    data, mimetype = get_thumbnail_for_video(video_id)
    response = make_response(data)
    response.headers["Content-Type"] = mimetype
    response.headers["Cache-Control"] = "public, max-age=86400"
    return response


@app.route("/api/queue/thumbnail/<sha256>", methods=["GET"])
def get_queue_thumbnail_endpoint(sha256: str):
    """
    Retrieves and caches a thumbnail frame for a queued local clip by SHA-256.
    Reuses existing IShellItemImageFactory extractor and disk cache; falls back to SVG placeholder.
    """
    import re as _re
    from thumbnail_service import (
        extract_and_cache_local_frame,
        get_cached_local_frame,
        get_placeholder_svg,
    )

    if not _re.fullmatch(r"[0-9a-fA-F]{16,64}", sha256 or ""):
        data = get_placeholder_svg("Clip")
        resp = make_response(data)
        resp.headers["Content-Type"] = "image/svg+xml"
        return resp

    cache_key = f"q_{sha256.lower()}"
    cached = get_cached_local_frame(cache_key)
    if cached:
        data, mime = cached
        resp = make_response(data)
        resp.headers["Content-Type"] = mime
        resp.headers["Cache-Control"] = "public, max-age=86400"
        return resp

    item = get_queue_item(sha256)
    if item:
        clip_path = Path(item.get("file_path") or "")
        if not clip_path.is_file() and item.get("file_name"):
            clip_path = get_pending_dir() / item["file_name"]
        if clip_path.is_file():
            jpeg = extract_and_cache_local_frame(cache_key, clip_path, width=320, height=180)
            if jpeg:
                resp = make_response(jpeg)
                resp.headers["Content-Type"] = "image/jpeg"
                resp.headers["Cache-Control"] = "public, max-age=86400"
                return resp

    data = get_placeholder_svg(item.get("file_name", "Clip") if item else "Clip")
    resp = make_response(data)
    resp.headers["Content-Type"] = "image/svg+xml"
    resp.headers["Cache-Control"] = "public, max-age=300"
    return resp


@app.route("/api/task/cancel", methods=["POST"])
def cancel_task_endpoint():
    """Cancels the currently running background task safely without state corruption."""
    status_snapshot = task_manager.get_status()
    cur_status = status_snapshot.get("status")
    if cur_status == "cancelling":
        return jsonify({
            "success": True,
            "status": "cancelling",
            "message": "Cancellation already in progress. Waiting for worker cleanup...",
        })
    if not task_manager.is_running():
        return jsonify({"message": "No task is currently running."})
    task_manager.request_cancel()
    logger.info(f"Cancellation requested for running task ({status_snapshot.get('type')}).")
    try:
        activity_service.record_event(
            category="system",
            severity="warning",
            title="Cancellation requested",
            description=f"User requested cancellation for running {status_snapshot.get('type') or 'background'} task.",
            session_id=status_snapshot.get("session_id"),
            outcome="cancelled",
        )
    except Exception:
        pass
    return jsonify({
        "success": True,
        "status": "cancelling",
        "message": "Cancellation requested. Stopping background worker safely...",
    })


def _sanitize_error_text(raw_err: Any) -> str:
    """Redacts API keys and tokens from error strings."""
    import re
    safe = re.sub(r'AIza[0-9A-Za-z-_]{35}', '[REDACTED_KEY]', str(raw_err))
    safe = re.sub(r'key=[0-9A-Za-z-_]+', 'key=[REDACTED]', safe)
    return safe


def _invoke_gemini_analysis(
    generation_id: int,
    **kwargs,
) -> Dict[str, Any]:
    """
    Calls analyze_video_with_fallbacks with cooperative cancellation and abort-hook
    parameters when supported by the target callable (preserving test mock compatibility).
    Supports SHORTSUPLOADER_TEST_GEMINI_MOCK solely for isolated staging executable tests.
    """
    _mock_allowed = (
        os.environ.get("SHORTSUPLOADER_ISOLATED_TEST") == "1"
        and os.environ.get("SHORTSUPLOADER_STRICT_ISOLATION") == "1"
    )
    mock_spec_raw = os.environ.get("SHORTSUPLOADER_TEST_GEMINI_MOCK", "").strip() if _mock_allowed else ""
    if mock_spec_raw:
        import test_gemini as _tg
        spec_data: Dict[str, Any] = {}
        try:
            mp = Path(mock_spec_raw)
            if mp.is_file():
                parsed = json.loads(mp.read_text(encoding="utf-8"))
                if isinstance(parsed, dict):
                    spec_data = parsed
        except Exception:
            spec_data = {}
        try:
            delay_sec = max(0.0, float(spec_data.get("delay_seconds", 4.0)))
        except (TypeError, ValueError):
            delay_sec = 4.0
        _tg._interruptible_sleep(
            delay_sec,
            cancel_checker=lambda: task_manager.is_cancelled(generation_id=generation_id),
            cancel_event=task_manager.cancel_event,
            context="Mock Gemini analysis",
        )
        raw_hashtags = spec_data.get("hashtags", ["#Shorts", "#StagingTest"])
        hashtags = list(raw_hashtags) if isinstance(raw_hashtags, (list, tuple)) else ["#Shorts", "#StagingTest"]
        raw_tags = spec_data.get("search_tags", ["staging", "test", "shorts"])
        search_tags = list(raw_tags) if isinstance(raw_tags, (list, tuple)) else ["staging", "test", "shorts"]
        return {
            "title": str(spec_data.get("title") or "Mocked Staging Short Title! #Shorts"),
            "description": str(spec_data.get("description") or "Mocked staging verification metadata. #Shorts"),
            "hashtags": hashtags,
            "search_tags": search_tags,
            "game": spec_data.get("game", "GTA V"),
            "creator_detected": spec_data.get("creator_detected", kwargs.get("creator") or "Kai Cenat"),
            "key_events": "Mocked delayed Gemini analysis completed.",
        }
    elif os.environ.get("SHORTSUPLOADER_STRICT_ISOLATION") == "1" and _is_forced_dry_run():
        raise RuntimeError("Live Gemini API calls are blocked in strict isolated dry-run staging.")

    def _on_rate_limit_wait(model_name: str, wait_sec: float, reason: str) -> None:
        if wait_sec <= 0:
            return
        secs = max(1, int(math.ceil(wait_sec)))
        is_user_cd = (reason == "user_cooldown")
        task_manager.set_item_stage(
            stage="rate_limit_wait",
            stage_label=f"Waiting for AI cooldown ({secs}s)" if is_user_cd else f"Waiting for API rate limit ({secs}s)",
            indeterminate=True,
            message=f"Waiting for {'AI cooldown' if is_user_cd else 'API rate limit'} ({secs}s) on {model_name}...",
            generation_id=generation_id,
        )

    usage_state = {"provider_calls": 0}

    def _on_usage_event(ev: Dict[str, Any]) -> None:
        usage_state["provider_calls"] += 1
        op_name = str(ev.get("operation") or "generate_content")
        if ev.get("is_fallback"):
            op_name = f"{op_name}_fallback"
        elif ev.get("is_retry"):
            op_name = f"{op_name}_retry"
        try:
            settings_service.record_api_usage(
                provider=str(ev.get("provider") or "gemini"),
                operation=op_name,
                model=ev.get("model"),
                observed_requests=1,
                estimated_units=0,
                status=str(ev.get("status") or "ok"),
                source_type="locally_observed",
            )
        except Exception:
            pass

    extra_kwargs = {
        "cancel_checker": lambda: task_manager.is_cancelled(generation_id=generation_id),
        "cancel_event": task_manager.cancel_event,
        "register_abort_hook": lambda hook: task_manager.register_abort_hook(hook, generation_id=generation_id),
        "on_rate_limit_wait": _on_rate_limit_wait,
        "usage_callback": _on_usage_event,
    }
    sig = None
    try:
        sig = inspect.signature(analyze_video_with_fallbacks)
    except (ValueError, TypeError):
        sig = None

    if sig is not None:
        accepts_var_kw = any(
            p.kind == inspect.Parameter.VAR_KEYWORD
            for p in sig.parameters.values()
        )
        call_kwargs = dict(kwargs)
        for k, v in extra_kwargs.items():
            if accepts_var_kw or k in sig.parameters:
                call_kwargs[k] = v
        for opt_k in ("language", "min_cooldown_sec"):
            if opt_k in call_kwargs and not (accepts_var_kw or opt_k in sig.parameters):
                call_kwargs.pop(opt_k, None)
    else:
        call_kwargs = dict(kwargs)

    res_analysis = analyze_video_with_fallbacks(**call_kwargs)
    try:
        models_arg = kwargs.get("models_to_try") or []
        used_model = str(models_arg[0]) if models_arg else DEFAULT_PRIMARY_MODEL
        settings_service.record_api_usage(
            provider="gemini",
            operation="analyze_video_logical",
            model=used_model,
            observed_requests=1,
            estimated_units=0,
            status="ok",
            source_type="locally_observed",
        )
        if usage_state["provider_calls"] == 0:
            settings_service.record_api_usage(
                provider="gemini",
                operation="generate_content",
                model=used_model,
                observed_requests=1,
                estimated_units=0,
                status="ok",
                source_type="locally_observed",
            )
    except Exception:
        pass
    return res_analysis


def validate_generated_metadata(meta: Any) -> Tuple[bool, str]:
    """Validate Gemini-generated or stored metadata before transitioning a clip to metadata_ready."""
    if not isinstance(meta, dict):
        return False, "Metadata must be a JSON object."
    title = meta.get("title")
    if not isinstance(title, str) or not title.strip():
        return False, "Generated title is empty or invalid."
    if len(title.strip()) > 100:
        return False, "Generated title exceeds 100 characters."
    desc = meta.get("description", "")
    if not isinstance(desc, str) or len(desc) > 5000:
        return False, "Generated description is invalid or exceeds 5000 characters."
    hashtags = meta.get("hashtags", [])
    if not isinstance(hashtags, list) or not all(isinstance(h, str) for h in hashtags):
        return False, "Generated hashtags must be a list of strings."
    tags = meta.get("tags", [])
    if not isinstance(tags, list) or not all(isinstance(t, str) for t in tags):
        return False, "Generated tags must be a list of strings."
    return True, ""


def _run_concurrent_prep_batch(
    clips_to_prepare: List[Dict[str, Any]],
    *,
    workers: int,
    api_key: str,
    gen_id: int,
    task_type: str = "prepare_all",
) -> None:
    """
    Bounded concurrent metadata preparation using `max_concurrent_prep` workers.
    Shares `ModelRateLimiter`, deduplicates clips, guards progress & systemic halts
    under `prep_lock`, and respects cooperative cancellation without duplicate requests.
    """
    import concurrent.futures
    total_clips = len(clips_to_prepare)
    prep_lock = threading.Lock()
    state = {
        "processed": 0,
        "succeeded": 0,
        "failed": 0,
        "skipped": 0,
        "failed_shas": [],
        "systemic_err": None,
        "cancelled": False,
    }

    def _cancelled() -> bool:
        return task_manager.is_cancelled(generation_id=gen_id)

    try:
        meta_prefs = settings_service.get_metadata_generation_preferences()
    except Exception:
        meta_prefs = {
            "primary_model": None,
            "fallback_models": [],
            "effective_models": None,
            "metadata_default_language": "en",
            "metadata_default_hashtags": "#Shorts #Gaming",
            "ai_cooldown_seconds": 2,
        }
    eff_models = meta_prefs.get("effective_models") or None
    eff_primary = meta_prefs.get("primary_model") or (eff_models[0] if eff_models else "gemini-3.5-flash-lite")
    eff_lang = str(meta_prefs.get("metadata_default_language") or "en").strip().lower()
    eff_prompt_ver = f"{PROMPT_VERSION}:lang={eff_lang}" if eff_lang != "en" else PROMPT_VERSION

    def _prepare_one(idx: int, item: Dict[str, Any]) -> None:
        with prep_lock:
            if _cancelled():
                state["cancelled"] = True
                return
            if state["systemic_err"] is not None:
                return

        video_path = Path(item.get("file_path", ""))
        if not video_path.is_file():
            video_path = get_pending_dir() / item["file_name"]
        clip_sha = item.get("sha256")
        if not video_path.is_file():
            with prep_lock:
                state["processed"] += 1
                state["failed"] += 1
                if clip_sha:
                    state["failed_shas"].append(clip_sha)
            return

        file_hash = _get_cached_sha256(video_path)
        if check_duplicate(video_path):
            with prep_lock:
                state["processed"] += 1
                state["skipped"] += 1
            return

        existing_item = get_queue_item(file_hash)
        if existing_item and existing_item.get("status") in ("approved", "uploading", "scheduled", "uploaded", "published"):
            with prep_lock:
                state["processed"] += 1
                state["succeeded"] += 1
            return
        if existing_item and existing_item.get("metadata_manual") and existing_item.get("title") and existing_item.get("title") != "(Pending Gemini Analysis)":
            with prep_lock:
                state["processed"] += 1
                state["succeeded"] += 1
            return

        ctx_fingerprint = (
            ((existing_item or item).get("creator") or None),
            ((existing_item or item).get("game") or None),
        )
        clip_creator = (existing_item or item).get("creator")
        clip_creator_source = (existing_item or item).get("creator_source")
        clip_game = (existing_item or item).get("game")
        if not clip_creator:
            clip_creator = detect_creator(video_path.name)
            clip_creator_source = "filename" if clip_creator else "unknown"

        cached_meta = get_cached_metadata(
            file_hash, creator=clip_creator, game=clip_game, prompt_version=eff_prompt_ver
        )
        meta = None
        if cached_meta:
            ok_c, _ = validate_generated_metadata(cached_meta)
            if ok_c:
                meta = cached_meta

        if meta is None:
            try:
                analysis = _invoke_gemini_analysis(
                    generation_id=gen_id,
                    video_path=video_path,
                    api_key=api_key,
                    models_to_try=eff_models,
                    max_retries_per_model=3,
                    creator=clip_creator,
                    creator_source=clip_creator_source,
                    game=clip_game,
                    language=eff_lang,
                    min_cooldown_sec=float(meta_prefs.get("ai_cooldown_seconds", 0) or 0),
                )
                if _cancelled():
                    with prep_lock:
                        state["cancelled"] = True
                    return
                meta = build_shorts_metadata(analysis, creator=clip_creator, game=clip_game)
                if not meta.get("hashtags") and meta_prefs.get("metadata_default_hashtags"):
                    meta["hashtags"] = [t for t in meta_prefs["metadata_default_hashtags"].split() if t]
                ok_meta, meta_err = validate_generated_metadata(meta)
                if not ok_meta:
                    raise ValueError(f"Metadata validation failed: {meta_err}")
                committed, _ = task_manager.run_if_active(
                    gen_id,
                    lambda: store_cached_metadata(
                        sha256=file_hash,
                        metadata=meta,
                        creator=clip_creator,
                        game=clip_game,
                        prompt_version=eff_prompt_ver,
                        model=eff_primary,
                    ),
                )
                if not committed:
                    with prep_lock:
                        state["cancelled"] = True
                    return
            except TaskCancelledException:
                with prep_lock:
                    state["cancelled"] = True
                return
            except Exception as exc:
                if _cancelled():
                    with prep_lock:
                        state["cancelled"] = True
                    return
                safe_err = _sanitize_error_text(exc)
                from test_gemini import classify_gemini_error
                _cat, is_sys, user_msg = classify_gemini_error(exc)
                task_manager.run_if_active(
                    gen_id,
                    lambda: update_queue_status(file_hash, status="failed", last_error=safe_err),
                )
                with prep_lock:
                    state["processed"] += 1
                    state["failed"] += 1
                    state["failed_shas"].append(file_hash)
                    if is_sys and state["systemic_err"] is None:
                        state["systemic_err"] = f"{user_msg} ({safe_err})"
                return

        def _commit():
            outcome = database.atomic_commit_prepared_metadata(
                sha256=file_hash,
                expected_creator=ctx_fingerprint[0],
                expected_game=ctx_fingerprint[1],
                title=meta["title"],
                description=meta.get("description", ""),
                hashtags=meta.get("hashtags", []),
                search_tags=meta.get("tags", []),
                creator=clip_creator,
                creator_source=clip_creator_source,
                game=clip_game,
                game_source=(existing_item or item).get("game_source"),
            )
            if outcome != "committed":
                logger.info(f"[PREP] Skipped commit for {file_hash[:8]}: {outcome}")
                return outcome
            if not item.get("scheduled_time"):
                planner_service.atomic_assign_tentative_slot_for_queue(file_hash)
            return "committed"

        committed, commit_outcome = task_manager.run_if_active(gen_id, _commit)
        if not committed:
            with prep_lock:
                state["cancelled"] = True
            return
        with prep_lock:
            state["processed"] += 1
            if commit_outcome == "committed":
                state["succeeded"] += 1
                msg = f"Clip {state['processed']} of {total_clips} ready for review: {video_path.name}"
                stg = "ready_for_review"
            else:
                state["skipped"] += 1
                msg = f"Clip {state['processed']} of {total_clips} preserved ({commit_outcome}): {video_path.name}"
                stg = "skipped"
            task_manager.update_progress(
                processed=state["processed"],
                sub_progress=0.0,
                message=msg,
                current_item=video_path.name,
                current_sha256=file_hash,
                current_index=state["processed"],
                stage=stg,
                stage_label="Ready for review",
                indeterminate=False,
                generation_id=gen_id,
                succeeded=state["succeeded"],
                failed=state["failed"],
                skipped=state["skipped"],
            )

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers, thread_name_prefix="PrepWorker") as pool:
        futures = [pool.submit(_prepare_one, idx, item) for idx, item in enumerate(clips_to_prepare)]
        for fut in concurrent.futures.as_completed(futures):
            try:
                fut.result()
            except Exception as exc:
                logger.warning(f"[PREPARE] Worker exception: {_sanitize_error_text(exc)}")

    if state["cancelled"] or _cancelled():
        task_manager.finish_task(
            success=False,
            message=f"Preparation cancelled by user ({state['succeeded']}/{total_clips} finished).",
            stage="cancelled",
            generation_id=gen_id,
            succeeded=state["succeeded"],
            failed=state["failed"],
            skipped=state["skipped"],
            cancelled=max(0, total_clips - state["processed"]),
            failed_shas=state["failed_shas"],
        )
    elif state["systemic_err"]:
        task_manager.finish_task(
            success=False,
            error=state["systemic_err"],
            stage="failed",
            generation_id=gen_id,
            succeeded=state["succeeded"],
            failed=state["failed"],
            skipped=state["skipped"],
            failed_shas=state["failed_shas"],
        )
    else:
        task_manager.finish_task(
            success=(state["failed"] == 0),
            message=f"Prepared {state['succeeded']} clip(s) ({state['failed']} failed, {state['skipped']} skipped).",
            stage="completed" if state["failed"] == 0 else "completed_with_errors",
            generation_id=gen_id,
            succeeded=state["succeeded"],
            failed=state["failed"],
            skipped=state["skipped"],
            failed_shas=state["failed_shas"],
        )


def run_preparation_pipeline(
    clips_to_prepare: List[Dict[str, Any]],
    task_type: str = "prepare_all",
    generation_id: Optional[int] = None,
):
    """
    Shared batch/single preparation worker:
    - Deduplicates clips by sha256 so no duplicate workers run for identical media.
    - Respects `max_concurrent_prep` (forced to 1 in `low_resource` mode).
    - Sets task total items and tracks generation token.
    - Accurately tracks per-stage progress (0% to 100%, never exceeds 100%).
    - Propagates cooperative cancellation and bounded timeouts into Gemini analysis.
    - Atomically guards database commits against cancellation races and late responses.
    - Preserves completed metadata and approved clips on partial failure or cancellation.
    - Sets clips strictly to 'metadata_ready', never automatically approving or uploading.
    """
    deduped_clips: List[Dict[str, Any]] = []
    _seen_prep_shas = set()
    for c in clips_to_prepare or []:
        c_sha = str(c.get("sha256") or "").strip()
        if c_sha and c_sha in _seen_prep_shas:
            continue
        if c_sha:
            _seen_prep_shas.add(c_sha)
        deduped_clips.append(c)
    clips_to_prepare = deduped_clips

    gen_id = generation_id if generation_id is not None else task_manager.get_generation_id()
    import privacy_service
    if privacy_service.is_consent_withdrawn():
        task_manager.finish_task(
            success=False,
            error="Privacy & AI processing consent has been withdrawn. Re-enable consent in Settings → Storage & Data → Privacy & Data before preparing clips.",
            stage="failed",
            generation_id=gen_id,
        )
        return
    total_clips = len(clips_to_prepare)
    task_manager.set_total_items(total_clips, generation_id=gen_id)

    def _cancelled() -> bool:
        return task_manager.is_cancelled(generation_id=gen_id)

    try:
        api_key = settings_service.resolve_gemini_api_key()
        if not api_key and os.environ.get("SHORTSUPLOADER_ISOLATED_TEST") == "1" and os.environ.get("SHORTSUPLOADER_STRICT_ISOLATION") == "1" and os.environ.get("SHORTSUPLOADER_TEST_GEMINI_MOCK", "").strip():
            api_key = "__ISOLATED_GEMINI_MOCK__"
        if not api_key:
            err_msg = "Gemini is not configured. Open Settings → Connections to add your API key."
            logger.error(f"[PREPARE] {err_msg}")
            task_manager.finish_task(success=False, error=err_msg, stage="failed", generation_id=gen_id)
            return

        try:
            _cfg_now = settings_service.get_all_settings()
            _perf_mode = str(_cfg_now.get("performance_mode") or "balanced").strip().lower()
            _prep_workers = max(1, min(4, int(_cfg_now.get("max_concurrent_prep", 1) or 1)))
            if _perf_mode == "low_resource":
                _prep_workers = 1
        except Exception:
            _prep_workers = 1

        if _prep_workers > 1 and total_clips > 1:
            _run_concurrent_prep_batch(
                clips_to_prepare,
                workers=_prep_workers,
                api_key=api_key,
                gen_id=gen_id,
                task_type=task_type,
            )
            return

        # Preparation assigns tentative slots atomically at commit time instead of stale pre-batch arrays.
        processed = 0
        success_count = 0
        fail_count = 0
        skipped_count = 0
        failed_shas: List[str] = []

        for idx, item in enumerate(clips_to_prepare):
            if _cancelled():
                logger.info(f"[PREPARE] Preparation cancelled by user ({success_count}/{total_clips} finished).")
                task_manager.finish_task(
                    success=False,
                    message=f"Preparation cancelled by user ({success_count}/{total_clips} finished).",
                    stage="cancelled",
                    generation_id=gen_id,
                    succeeded=success_count,
                    failed=fail_count,
                    skipped=skipped_count,
                    cancelled=max(0, total_clips - processed),
                    failed_shas=failed_shas,
                )
                return

            video_path = Path(item.get("file_path", ""))
            if not video_path.is_file():
                video_path = get_pending_dir() / item["file_name"]

            clip_sha = item.get("sha256")
            # Stage 1: Validating clip
            task_manager.update_progress(
                processed=processed,
                sub_progress=0.0,
                message=f"Clip {idx+1} of {total_clips} (Validating clip): {video_path.name}",
                current_item=video_path.name,
                current_sha256=clip_sha,
                current_index=idx + 1,
                stage="validating_clip",
                stage_label="Validating clip",
                indeterminate=False,
                succeeded=success_count,
                failed=fail_count,
                skipped=skipped_count,
                generation_id=gen_id,
            )

            if not video_path.is_file():
                if _cancelled():
                    task_manager.finish_task(
                        success=False,
                        message=f"Preparation cancelled by user ({success_count}/{total_clips} finished).",
                        stage="cancelled",
                        generation_id=gen_id,
                        succeeded=success_count,
                        failed=fail_count,
                        skipped=skipped_count,
                        cancelled=max(0, total_clips - processed),
                        failed_shas=failed_shas,
                    )
                    return
                err_msg = f"File not found on disk: {video_path.name}"
                logger.error(f"[PREPARE] {err_msg}")
                task_manager.run_if_active(
                    gen_id,
                    lambda: update_queue_status(item["sha256"], status="failed", last_error=err_msg),
                )
                processed += 1
                fail_count += 1
                if item.get("sha256"):
                    failed_shas.append(item["sha256"])
                task_manager.update_progress(
                    processed=processed,
                    sub_progress=0.0,
                    message=f"Clip {processed} of {total_clips} (Failed): {video_path.name}",
                    current_item=video_path.name,
                    stage="validating_clip",
                    stage_label="Validating clip",
                    succeeded=success_count,
                    failed=fail_count,
                    skipped=skipped_count,
                    generation_id=gen_id,
                )
                continue

            file_hash = item.get("sha256") or compute_sha256(video_path)

            # Safeguard: Never overwrite uploading, scheduled, uploaded, published, or approved clips with existing metadata
            fresh_pre = get_queue_item(file_hash)
            if fresh_pre:
                pre_status = fresh_pre.get("status")
                has_meta = bool(fresh_pre.get("title")) and fresh_pre.get("title") != "(Pending Gemini Analysis)"
                if pre_status in ("uploading", "scheduled", "uploaded", "published") or (pre_status == "approved" and has_meta):
                    logger.info(f"[PREPARE] Skipping '{video_path.name}': status '{pre_status}' is preserved.")
                    processed += 1
                    skipped_count += 1
                    task_manager.update_progress(
                        processed=processed,
                        sub_progress=0.0,
                        message=f"Skipped '{video_path.name}' ({pre_status}).",
                        current_item=video_path.name,
                        stage="validating_clip",
                        stage_label="Validating clip",
                        succeeded=success_count,
                        failed=fail_count,
                        skipped=skipped_count,
                        generation_id=gen_id,
                    )
                    continue

            if _cancelled():
                task_manager.finish_task(
                    success=False,
                    message=f"Preparation cancelled by user ({success_count}/{total_clips} finished).",
                    stage="cancelled",
                    generation_id=gen_id,
                    succeeded=success_count,
                    failed=fail_count,
                    skipped=skipped_count,
                    cancelled=max(0, total_clips - processed),
                    failed_shas=failed_shas,
                )
                return

            # Stage 2: Reading creator and game context
            t_stage_start = time.perf_counter()
            task_manager.set_item_stage(
                stage="reading_context",
                stage_label="Reading creator and game context",
                current_item=video_path.name,
                current_sha256=file_hash,
                current_index=idx + 1,
                indeterminate=False,
                message=f"Clip {idx+1} of {total_clips} (Reading context): {video_path.name}",
                generation_id=gen_id,
            )

            clip_creator = item.get("creator")
            clip_creator_source = item.get("creator_source")
            clip_game = item.get("game")
            clip_game_source = item.get("game_source")
            if not clip_creator:
                c, c_src = parse_creator_from_filename(video_path.name)
                if c:
                    clip_creator = c
                    clip_creator_source = clip_creator_source or c_src or "filename"

            meta = None
            has_existing_title = bool(item.get("title")) and item.get("title") != "(Pending Gemini Analysis)"
            t_cache_ms = 0.0
            t_gemini_ms = 0.0
            t_val_ms = 0.0
            t_db_ms = 0.0
            cache_hit = False

            if has_existing_title:
                task_manager.set_item_stage(
                    stage="validating_metadata",
                    stage_label="Validating generated metadata",
                    current_item=video_path.name,
                    current_sha256=file_hash,
                    current_index=idx + 1,
                    indeterminate=False,
                    message=f"Clip {idx+1} of {total_clips} (Validating existing metadata): {video_path.name}",
                    generation_id=gen_id,
                )
                # Preserve existing manually edited title, description, hashtags, tags and creator overrides
                try:
                    raw_h = item.get("hashtags", [])
                    parsed_h = json.loads(raw_h) if isinstance(raw_h, str) else (raw_h if raw_h is not None else [])
                    raw_t = item.get("search_tags", item.get("tags", []))
                    parsed_t = json.loads(raw_t) if isinstance(raw_t, str) else (raw_t if raw_t is not None else [])
                    existing_check = {
                        "title": item.get("title"),
                        "description": item.get("description") or "",
                        "hashtags": parsed_h,
                        "tags": parsed_t,
                    }
                    tv0 = time.perf_counter()
                    ok_existing, err_existing = validate_generated_metadata(existing_check)
                    t_val_ms = (time.perf_counter() - tv0) * 1000.0
                    if not ok_existing:
                        raise ValueError(f"Metadata validation failed: {err_existing}")
                except Exception as existing_err:
                    safe_err = _sanitize_error_text(existing_err)
                    logger.error(f"[PREPARE] Existing metadata validation failed for '{video_path.name}': {safe_err}")
                    task_manager.run_if_active(
                        gen_id,
                        lambda: update_queue_status(file_hash, status="failed", last_error=safe_err),
                    )
                    processed += 1
                    fail_count += 1
                    failed_shas.append(file_hash)
                    continue
            else:
                # Stage 3: Checking metadata cache
                task_manager.set_item_stage(
                    stage="checking_cache",
                    stage_label="Checking metadata cache",
                    current_item=video_path.name,
                    current_sha256=file_hash,
                    current_index=idx + 1,
                    indeterminate=False,
                    message=f"Clip {idx+1} of {total_clips} (Checking cache): {video_path.name}",
                    generation_id=gen_id,
                )
                tc0 = time.perf_counter()
                eff_primary, eff_models = settings_service.get_effective_gemini_models()
                meta_prefs = settings_service.get_effective_metadata_prefs()
                eff_lang = str(meta_prefs.get("metadata_default_language") or "en")
                eff_prompt_ver = PROMPT_VERSION if eff_lang == "en" else f"{PROMPT_VERSION}:lang={eff_lang}"
                cached_meta = get_cached_metadata(
                    sha256=file_hash,
                    creator=clip_creator,
                    game=clip_game,
                    prompt_version=eff_prompt_ver,
                    model=eff_primary,
                )
                t_cache_ms = (time.perf_counter() - tc0) * 1000.0
                if cached_meta is not None:
                    task_manager.set_item_stage(
                        stage="validating_metadata",
                        stage_label="Validating generated metadata",
                        current_item=video_path.name,
                        current_sha256=file_hash,
                        current_index=idx + 1,
                        indeterminate=False,
                        message=f"Clip {idx+1} of {total_clips} (Validating cached metadata): {video_path.name}",
                        generation_id=gen_id,
                    )
                    tv0 = time.perf_counter()
                    ok_cache, cache_err = validate_generated_metadata(cached_meta)
                    t_val_ms = (time.perf_counter() - tv0) * 1000.0
                    if ok_cache:
                        meta = cached_meta
                        cache_hit = True
                        logger.info(f"[PREPARE] Used cached metadata for '{video_path.name}'.")
                    else:
                        logger.warning(f"[PREPARE] Rejecting invalid cached metadata for '{video_path.name}': {cache_err}")
                        cached_meta = None

                if meta is None:
                    try:
                        if _cancelled():
                            raise TaskCancelledException("Preparation cancelled before Gemini request.")

                        # Stage 4 & 5: Preparing media for analysis -> Gemini analysis (indeterminate)
                        task_manager.set_item_stage(
                            stage="preparing_media",
                            stage_label="Preparing media for analysis",
                            current_item=video_path.name,
                            current_sha256=file_hash,
                            current_index=idx + 1,
                            indeterminate=True,
                            message=f"Clip {idx+1} of {total_clips} (Preparing media): {video_path.name}",
                            generation_id=gen_id,
                        )
                        task_manager.set_item_stage(
                            stage="gemini_analysis",
                            stage_label="Gemini analysis",
                            current_item=video_path.name,
                            current_sha256=file_hash,
                            current_index=idx + 1,
                            indeterminate=True,
                            message=f"Clip {idx+1} of {total_clips} (Gemini analysis): {video_path.name}",
                            generation_id=gen_id,
                        )
                        tg0 = time.perf_counter()
                        analysis = _invoke_gemini_analysis(
                            generation_id=gen_id,
                            video_path=video_path,
                            api_key=api_key,
                            models_to_try=eff_models,
                            max_retries_per_model=3,
                            creator=clip_creator,
                            creator_source=clip_creator_source,
                            game=clip_game,
                            language=eff_lang,
                            min_cooldown_sec=float(meta_prefs.get("ai_cooldown_seconds", 0) or 0),
                        )
                        t_gemini_ms = (time.perf_counter() - tg0) * 1000.0

                        if _cancelled():
                            raise TaskCancelledException("Discarding late Gemini response from cancelled operation.")

                        # Stage 6: Validating generated metadata
                        task_manager.set_item_stage(
                            stage="validating_metadata",
                            stage_label="Validating generated metadata",
                            current_item=video_path.name,
                            current_sha256=file_hash,
                            current_index=idx + 1,
                            indeterminate=False,
                            message=f"Clip {idx+1} of {total_clips} (Validating metadata): {video_path.name}",
                            generation_id=gen_id,
                        )
                        meta = build_shorts_metadata(analysis, creator=clip_creator, game=clip_game)
                        if not meta.get("hashtags") and meta_prefs.get("metadata_default_hashtags"):
                            meta["hashtags"] = [t for t in meta_prefs["metadata_default_hashtags"].split() if t]
                        tv0 = time.perf_counter()
                        ok_meta, meta_err = validate_generated_metadata(meta)
                        t_val_ms = (time.perf_counter() - tv0) * 1000.0
                        if not ok_meta:
                            raise ValueError(f"Metadata validation failed: {meta_err}")

                        # Atomically verify task generation is active before saving metadata cache
                        committed, _ = task_manager.run_if_active(
                            gen_id,
                            lambda: store_cached_metadata(
                                sha256=file_hash,
                                metadata=meta,
                                creator=clip_creator,
                                game=clip_game,
                                prompt_version=eff_prompt_ver,
                                model=eff_primary,
                            ),
                        )
                        if not committed:
                            raise TaskCancelledException("Discarding late Gemini response before metadata cache commit.")
                        try:
                            activity_service.record_event(
                                category="preparation",
                                severity="success",
                                title=f"Prepared metadata: {video_path.name}",
                                description="Generated and validated clip metadata.",
                                session_id=task_manager.get_session_id(gen_id),
                                clip_sha256=file_hash,
                                clip_name=video_path.name,
                                outcome="success",
                                duration_ms=int(t_gemini_ms) if "t_gemini_ms" in locals() else None,
                                details={"title": meta.get("title"), "game": clip_game, "creator": clip_creator},
                            )
                        except Exception:
                            pass

                    except TaskCancelledException as cancel_exc:
                        logger.info(f"[PREPARE] {cancel_exc} (clip '{video_path.name}' preserved for retry)")
                        fresh_cancel = get_queue_item(file_hash)
                        if (
                            fresh_cancel
                            and fresh_cancel.get("status") in ("pending", "failed")
                            and (not fresh_cancel.get("title") or fresh_cancel.get("title") == "(Pending Gemini Analysis)")
                        ):
                            update_queue_status(
                                file_hash,
                                status=fresh_cancel["status"],
                                last_error="Preparation cancelled by user.",
                            )
                        task_manager.finish_task(
                            success=False,
                            message=f"Preparation cancelled by user ({success_count}/{total_clips} clip(s) finished).",
                            stage="cancelled",
                            generation_id=gen_id,
                            succeeded=success_count,
                            failed=fail_count,
                            skipped=skipped_count,
                            cancelled=max(0, total_clips - processed),
                            failed_shas=failed_shas,
                        )
                        return

                    except (GeminiTimeoutException, TimeoutError) as timeout_err:
                        if _cancelled():
                            logger.info(f"[PREPARE] Cancellation intercepted timeout for '{video_path.name}'.")
                            task_manager.finish_task(
                                success=False,
                                message=f"Preparation cancelled by user ({success_count}/{total_clips} clip(s) finished).",
                                stage="cancelled",
                                generation_id=gen_id,
                                succeeded=success_count,
                                failed=fail_count,
                                skipped=skipped_count,
                                cancelled=max(0, total_clips - processed),
                                failed_shas=failed_shas,
                            )
                            return
                        safe_err = _sanitize_error_text(timeout_err)
                        clear_msg = f"Gemini request timed out: {safe_err}"
                        logger.error(f"[PREPARE] {clear_msg} ('{video_path.name}')")
                        task_manager.run_if_active(
                            gen_id,
                            lambda: update_queue_status(file_hash, status="failed", last_error=clear_msg),
                        )
                        processed += 1
                        fail_count += 1
                        failed_shas.append(file_hash)
                        try:
                            activity_service.record_event(
                                category="preparation",
                                severity="error",
                                title=f"Preparation failed: {video_path.name}",
                                description=safe_err,
                                session_id=task_manager.get_session_id(gen_id),
                                clip_sha256=file_hash,
                                clip_name=video_path.name,
                                outcome="failed",
                                details={"error_category": err_cat, "systemic": bool(is_systemic)},
                            )
                        except Exception:
                            pass
                        task_manager.update_progress(
                            processed=processed,
                            sub_progress=0.0,
                            message=f"Clip {processed} of {total_clips} (Timed out): {video_path.name}",
                            current_item=video_path.name,
                            stage="gemini_analysis",
                            stage_label="Gemini analysis",
                            indeterminate=False,
                            succeeded=success_count,
                            failed=fail_count,
                            skipped=skipped_count,
                            generation_id=gen_id,
                        )
                        continue

                    except Exception as gemini_err:
                        if _cancelled():
                            logger.info(f"[PREPARE] Cancellation intercepted error for '{video_path.name}'.")
                            task_manager.finish_task(
                                success=False,
                                message=f"Preparation cancelled by user ({success_count}/{total_clips} clip(s) finished).",
                                stage="cancelled",
                                generation_id=gen_id,
                                succeeded=success_count,
                                failed=fail_count,
                                skipped=skipped_count,
                                cancelled=max(0, total_clips - processed),
                                failed_shas=failed_shas,
                            )
                            return
                        safe_err = _sanitize_error_text(gemini_err)
                        from test_gemini import classify_gemini_error
                        err_cat, is_systemic, user_msg = classify_gemini_error(gemini_err)
                        logger.error(f"[PREPARE] Gemini metadata generation failed ({err_cat}) for '{video_path.name}': {safe_err}")
                        task_manager.run_if_active(
                            gen_id,
                            lambda: update_queue_status(file_hash, status="failed", last_error=safe_err),
                        )
                        processed += 1
                        fail_count += 1
                        failed_shas.append(file_hash)
                        try:
                            activity_service.record_event(
                                category="preparation",
                                severity="error",
                                title=f"Preparation failed: {video_path.name}",
                                description=safe_err,
                                session_id=task_manager.get_session_id(gen_id),
                                clip_sha256=file_hash,
                                clip_name=video_path.name,
                                outcome="failed",
                                details={"error_category": err_cat, "systemic": bool(is_systemic)},
                            )
                        except Exception:
                            pass
                        if is_systemic:
                            task_manager.finish_task(
                                success=False,
                                error=f"{user_msg} ({safe_err})",
                                stage="failed",
                                generation_id=gen_id,
                                succeeded=success_count,
                                failed=fail_count,
                                skipped=skipped_count,
                                failed_shas=failed_shas,
                            )
                            return
                        task_manager.update_progress(
                            processed=processed,
                            sub_progress=0.0,
                            message=f"Clip {processed} of {total_clips} (Failed analysis): {video_path.name}",
                            current_item=video_path.name,
                            stage="gemini_analysis",
                            stage_label="Gemini analysis",
                            indeterminate=False,
                            succeeded=success_count,
                            failed=fail_count,
                            skipped=skipped_count,
                            generation_id=gen_id,
                        )
                        continue

            tdb0 = time.perf_counter()
            if meta is not None:
                def _commit_clip_metadata():
                    fresh_now = get_queue_item(file_hash)
                    if fresh_now:
                        now_status = fresh_now.get("status")
                        now_has_meta = bool(fresh_now.get("title")) and fresh_now.get("title") != "(Pending Gemini Analysis)"
                        if now_status in ("uploading", "scheduled", "uploaded", "published") or (now_status == "approved" and now_has_meta):
                            return False
                    resolved_creator = (
                        clip_creator
                        if clip_creator_source == "manual" and clip_creator
                        else (meta.get("creator") or clip_creator)
                    )
                    resolved_creator_source = (
                        "manual"
                        if clip_creator_source == "manual" and clip_creator
                        else (clip_creator_source or ("gemini" if meta.get("creator") else "unknown"))
                    )
                    resolved_game = (
                        clip_game
                        if clip_game_source == "manual" and clip_game
                        else (meta.get("game") or clip_game)
                    )
                    resolved_game_source = (
                        "manual"
                        if clip_game_source == "manual" and clip_game
                        else (clip_game_source if (clip_game_source and clip_game_source != "unknown") else ("gemini" if meta.get("game") else "unknown"))
                    )
                    cache_metadata(
                        sha256=file_hash,
                        title=meta["title"],
                        description=meta["description"],
                        hashtags=meta["hashtags"],
                        search_tags=meta["tags"],
                        creator=resolved_creator,
                        creator_source=resolved_creator_source,
                        game=resolved_game,
                        game_source=resolved_game_source,
                    )
                    return True

                committed_meta, wrote_meta = task_manager.run_if_active(gen_id, _commit_clip_metadata)
                if not committed_meta:
                    logger.info(f"[PREPARE] Discarded metadata commit for '{video_path.name}' due to cancellation.")
                    task_manager.finish_task(
                        success=False,
                        message=f"Preparation cancelled by user ({success_count}/{total_clips} clip(s) finished).",
                        stage="cancelled",
                        generation_id=gen_id,
                    )
                    return

            # Stage 7: Saving metadata
            task_manager.set_item_stage(
                stage="saving_metadata",
                stage_label="Saving metadata",
                current_item=video_path.name,
                current_sha256=file_hash,
                current_index=idx + 1,
                indeterminate=False,
                message=f"Clip {idx+1} of {total_clips} (Saving metadata): {video_path.name}",
                generation_id=gen_id,
            )

            def _commit_clip_schedule():
                fresh_now = get_queue_item(file_hash)
                if fresh_now and fresh_now.get("status") in ("uploading", "scheduled", "uploaded", "published"):
                    return
                if fresh_now and fresh_now.get("status") == "approved" and item.get("status") != "approved":
                    return
                if not item.get("scheduled_time"):
                    assigned = planner_service.atomic_assign_tentative_slot_for_queue(file_hash)
                    if not assigned:
                        update_queue_status(file_hash, status="metadata_ready")
                        return
                update_queue_status(file_hash, status="metadata_ready")

            committed_sched, _ = task_manager.run_if_active(gen_id, _commit_clip_schedule)
            t_db_ms = (time.perf_counter() - tdb0) * 1000.0
            if not committed_sched:
                logger.info(f"[PREPARE] Aborted schedule update for '{video_path.name}' due to cancellation.")
                task_manager.finish_task(
                    success=False,
                    message=f"Preparation cancelled by user ({success_count}/{total_clips} clip(s) finished).",
                    stage="cancelled",
                    generation_id=gen_id,
                )
                return

            t_total_ms = (time.perf_counter() - t_stage_start) * 1000.0
            logger.info(
                f"[PREPARE_TIMING] '{video_path.name}' cache_hit={cache_hit} "
                f"cache_ms={t_cache_ms:.1f} gemini_ms={t_gemini_ms:.1f} val_ms={t_val_ms:.1f} db_ms={t_db_ms:.1f} total_ms={t_total_ms:.1f}"
            )

            processed += 1
            success_count += 1
            logger.info(f"[PREPARE] Completed preparation for '{video_path.name}' -> metadata_ready")
            task_manager.update_progress(
                processed=processed,
                sub_progress=0.0,
                message=f"Clip {processed} of {total_clips} ready for review: {video_path.name}",
                current_item=video_path.name,
                current_sha256=file_hash,
                current_index=idx + 1,
                stage="ready_for_review",
                stage_label="Ready for review",
                indeterminate=False,
                generation_id=gen_id,
                succeeded=success_count,
                failed=fail_count,
                skipped=skipped_count,
            )

        if _cancelled():
            task_manager.finish_task(
                success=False,
                message=f"Preparation cancelled by user ({success_count}/{total_clips} finished).",
                stage="cancelled",
                generation_id=gen_id,
                succeeded=success_count,
                failed=fail_count,
                skipped=skipped_count,
                cancelled=max(0, total_clips - processed),
                failed_shas=failed_shas,
            )
            return

        if fail_count > 0:
            err_detail = None
            if total_clips == 1 and fail_count == 1:
                failed_item = get_queue_item(clips_to_prepare[0].get("sha256", ""))
                if failed_item and failed_item.get("last_error"):
                    err_detail = failed_item["last_error"]
            task_manager.finish_task(
                success=(success_count > 0),
                message=f"Preparation finished: {success_count} ready for review, {fail_count} failed of {total_clips} clip(s).",
                error=err_detail,
                stage="completed" if success_count > 0 else "failed",
                generation_id=gen_id,
                succeeded=success_count,
                failed=fail_count,
                skipped=skipped_count,
                completion_outcome="completed_with_failures" if success_count > 0 else "failed",
                failed_shas=failed_shas,
            )
        else:
            task_manager.finish_task(
                success=True,
                message=f"Successfully prepared all {success_count} clip(s) ready for review.",
                stage="completed",
                generation_id=gen_id,
                succeeded=success_count,
                failed=fail_count,
                skipped=skipped_count,
                completion_outcome="completed_success",
            )

    except TaskCancelledException:
        task_manager.finish_task(
            success=False,
            message="Preparation cancelled by user.",
            stage="cancelled",
            generation_id=gen_id,
        )
    except Exception as e:
        safe_e = _sanitize_error_text(e)
        logger.error(f"[PREPARE] Error in preparation pipeline: {safe_e}")
        task_manager.finish_task(success=False, error=safe_e, stage="failed", generation_id=gen_id)
    finally:
        if task_manager.get_generation_id() == gen_id and task_manager.is_running():
            task_manager.finish_task(
                success=False,
                message="Preparation cancelled by user." if _cancelled() else "Preparation ended unexpectedly.",
                stage="cancelled" if _cancelled() else "failed",
                generation_id=gen_id,
            )


@app.route("/api/queue/prepare-all", methods=["POST"])
def prepare_all_clips():
    """Asynchronously prepares and analyzes pending clips with stage-based progress."""
    import privacy_service
    if privacy_service.is_consent_withdrawn():
        return jsonify({
            "error": "Privacy & AI processing consent has been withdrawn. Re-enable consent in Settings → Storage & Data → Privacy & Data before using Gemini."
        }), 403
    if task_manager.is_running():
        return jsonify({"error": "A background task is already running. Please wait or cancel it."}), 409

    scan_pending_folder()
    queued = list_queue()
    clips_to_prepare = [
        q for q in queued
        if (q["status"] in ("pending", "failed") or not q.get("title") or q.get("title") == "(Pending Gemini Analysis)")
        and q["status"] not in ("uploading", "scheduled", "uploaded", "published")
    ]
    if not clips_to_prepare:
        return jsonify({
            "success": True,
            "nothing_to_prepare": True,
            "eligible_count": 0,
            "message": "No clips require preparation.",
        })

    # Atomically claim task with exact eligible count
    claimed = task_manager.start_task(
        "prepare_all",
        total_items=len(clips_to_prepare),
        message=f"Preparing {len(clips_to_prepare)} clip(s)...",
        stage="file_preparation",
    )
    if not claimed:
        return jsonify({"error": "A background task is already running."}), 409

    gen_id = task_manager.get_generation_id()

    def worker():
        try:
            if task_manager.is_cancelled(generation_id=gen_id):
                task_manager.finish_task(success=False, message="Preparation cancelled by user.", stage="cancelled", generation_id=gen_id)
                return
            run_preparation_pipeline(clips_to_prepare, task_type="prepare_all", generation_id=gen_id)
        except Exception as err:
            logger.error(f"[PREPARE] Startup error: {err}")
            task_manager.finish_task(success=False, error=_sanitize_error_text(err), stage="failed", generation_id=gen_id)
        finally:
            if task_manager.get_generation_id() == gen_id and task_manager.is_running():
                task_manager.finish_task(success=False, message="Task terminated.", stage="failed", generation_id=gen_id)

    t = threading.Thread(target=worker, daemon=True)
    task_manager.register_worker_thread(t, generation_id=gen_id)
    t.start()
    return jsonify({"success": True, "eligible_count": len(clips_to_prepare), "message": "Batch preparation started. Review Activity Logs for live progress."})


@app.route("/api/queue/retry-failed", methods=["POST"])
def retry_failed_clips():
    """Asynchronously retries Gemini preparation strictly for clips in 'failed' status."""
    if task_manager.is_running():
        return jsonify({"error": "A background task is already running. Please wait or cancel it."}), 409

    queued = list_queue()
    failed_clips = [q for q in queued if q.get("status") == "failed"]
    if not failed_clips:
        return jsonify({"success": True, "message": "No failed clips found in queue to retry."})

    claimed = task_manager.start_task(
        "retry_failed",
        total_items=len(failed_clips),
        message=f"Starting retry for {len(failed_clips)} failed clip(s)...",
        stage="file_preparation",
    )
    if not claimed:
        return jsonify({"error": "A background task is already running."}), 409

    gen_id = task_manager.get_generation_id()

    def worker():
        run_preparation_pipeline(failed_clips, task_type="retry_failed", generation_id=gen_id)

    t = threading.Thread(target=worker, daemon=True)
    task_manager.register_worker_thread(t, generation_id=gen_id)
    t.start()
    return jsonify({"success": True, "message": f"Retrying preparation for {len(failed_clips)} failed clip(s)."})


@app.route("/api/queue/prepare/<sha256>", methods=["POST"])
def prepare_single_clip(sha256: str):
    """Asynchronously prepares a single clip with Gemini using context-aware prompting and caching."""
    import privacy_service
    if privacy_service.is_consent_withdrawn():
        return jsonify({
            "error": "Privacy & AI processing consent has been withdrawn. Re-enable consent in Settings → Storage & Data → Privacy & Data before using Gemini."
        }), 403
    if task_manager.is_running():
        return jsonify({"error": "A background task is already running. Please wait or cancel it."}), 409

    item = get_queue_item(sha256)
    if not item:
        return jsonify({"error": "Clip not found in queue"}), 404

    if item.get("status") in ("approved", "uploading", "scheduled", "uploaded", "published"):
        return jsonify({"error": f"Clip '{item['file_name']}' is already {item.get('status')} and cannot be overwritten."}), 400

    claimed = task_manager.start_task(
        "prepare_single",
        total_items=1,
        message=f"Preparing {item['file_name']}...",
        stage="file_preparation",
    )
    if not claimed:
        return jsonify({"error": "A background task is already running."}), 409

    gen_id = task_manager.get_generation_id()

    def worker():
        run_preparation_pipeline([item], task_type="prepare_single", generation_id=gen_id)

    t = threading.Thread(target=worker, daemon=True)
    task_manager.register_worker_thread(t, generation_id=gen_id)
    t.start()
    return jsonify({"success": True, "message": f"Preparation started for '{item['file_name']}'."})


REGEN_INELIGIBLE_STATUSES = ("uploaded", "published", "rejected", "uncertain", "uploading")


def _run_regeneration_queue_worker(gen_id: int) -> None:
    """Single authoritative FIFO worker for queued metadata regeneration requests."""
    processed = 0
    succeeded = 0
    failed = 0
    skipped = 0
    failed_shas: List[str] = []
    last_failure_reason: Optional[str] = None
    try:
        api_key = settings_service.resolve_gemini_api_key()
        if not api_key and os.environ.get("SHORTSUPLOADER_ISOLATED_TEST") == "1" and os.environ.get("SHORTSUPLOADER_STRICT_ISOLATION") == "1" and os.environ.get("SHORTSUPLOADER_TEST_GEMINI_MOCK", "").strip():
            api_key = "__ISOLATED_GEMINI_MOCK__"
        if not api_key:
            task_manager.drain_pending_regeneration()
            task_manager.finish_task(
                success=False,
                error="Gemini is not configured. Open Settings → Connections to add your API key.",
                stage="failed",
                generation_id=gen_id,
            )
            return

        import privacy_service
        if privacy_service.is_consent_withdrawn():
            task_manager.drain_pending_regeneration()
            task_manager.finish_task(
                success=False,
                error="Privacy & AI processing consent has been withdrawn. Re-enable consent in Settings → Storage & Data → Privacy & Data.",
                stage="failed",
                generation_id=gen_id,
            )
            return

        while True:
            if task_manager.is_cancelled(generation_id=gen_id):
                break
            if privacy_service.is_consent_withdrawn():
                task_manager.drain_pending_regeneration()
                last_failure_reason = "Privacy & AI processing consent was withdrawn during queued regeneration."
                break
            req = task_manager.pop_next_regeneration(gen_id)
            if req is None:
                break

            sha256 = req["sha256"]
            fresh_item = get_queue_item(sha256)
            if not fresh_item or fresh_item.get("status") in REGEN_INELIGIBLE_STATUSES:
                skipped += 1
                processed += 1
                task_manager.clear_active_regeneration(generation_id=gen_id)
                task_manager.update_progress(
                    processed=processed,
                    message=f"Skipped ineligible clip ({sha256[:8]}).",
                    stage="regeneration_skipped",
                    stage_label="Skipped ineligible clip",
                    generation_id=gen_id,
                    succeeded=succeeded,
                    failed=failed,
                    skipped=skipped,
                )
                continue

            if not req.get("overwrite_manual_metadata", True) and int(fresh_item.get("metadata_manual") or 0) == 1:
                skipped += 1
                processed += 1
                task_manager.clear_active_regeneration(generation_id=gen_id)
                task_manager.update_progress(
                    processed=processed,
                    message=f"Preserved manually edited metadata for '{fresh_item['file_name']}'.",
                    current_item=fresh_item["file_name"],
                    current_sha256=sha256,
                    stage="regeneration_skipped",
                    stage_label="Preserved manual metadata",
                    generation_id=gen_id,
                    succeeded=succeeded,
                    failed=failed,
                    skipped=skipped,
                )
                continue

            # Always read latest creator & game context from DB (or explicit single-request override if supplied)
            override_creator = req["override_creator"] if req.get("has_override_creator") else fresh_item.get("creator")
            override_game = req["override_game"] if req.get("has_override_game") else fresh_item.get("game")
            ctx_fingerprint = (
                (fresh_item.get("creator") or None),
                (fresh_item.get("game") or None),
            )

            video_path = Path(fresh_item["file_path"])
            if not video_path.is_file():
                video_path = get_pending_dir() / fresh_item["file_name"]
            if not video_path.is_file():
                failed += 1
                processed += 1
                failed_shas.append(sha256)
                task_manager.clear_active_regeneration(generation_id=gen_id)
                task_manager.update_progress(
                    processed=processed,
                    message=f"Missing video file for '{fresh_item['file_name']}'.",
                    current_item=fresh_item["file_name"],
                    current_sha256=sha256,
                    stage="failed",
                    stage_label="File missing",
                    generation_id=gen_id,
                    succeeded=succeeded,
                    failed=failed,
                    skipped=skipped,
                )
                continue

            task_manager.set_item_stage(
                stage="gemini_analysis",
                stage_label="Regenerating with Gemini",
                current_item=video_path.name,
                current_sha256=sha256,
                current_index=processed + 1,
                indeterminate=True,
                message=f"Regenerating metadata: {video_path.name}",
                generation_id=gen_id,
            )

            try:
                eff_primary, eff_models = settings_service.get_effective_gemini_models()
                meta_prefs = settings_service.get_effective_metadata_prefs()
                eff_lang = str(meta_prefs.get("metadata_default_language") or "en")
                eff_prompt_ver = PROMPT_VERSION if eff_lang == "en" else f"{PROMPT_VERSION}:lang={eff_lang}"
                analysis = _invoke_gemini_analysis(
                    generation_id=gen_id,
                    video_path=video_path,
                    api_key=api_key,
                    models_to_try=eff_models,
                    max_retries_per_model=3,
                    creator=override_creator,
                    game=override_game,
                    language=eff_lang,
                    min_cooldown_sec=float(meta_prefs.get("ai_cooldown_seconds", 0) or 0),
                )

                if task_manager.is_cancelled(generation_id=gen_id):
                    raise TaskCancelledException("Discarding late Gemini regeneration response.")

                meta = build_shorts_metadata(analysis, creator=override_creator, game=override_game)
                if not meta.get("hashtags") and meta_prefs.get("metadata_default_hashtags"):
                    meta["hashtags"] = [t for t in meta_prefs["metadata_default_hashtags"].split() if t]
                ok_meta, meta_err = validate_generated_metadata(meta)
                if not ok_meta:
                    raise ValueError(f"Metadata validation failed: {meta_err}")

                commit_outcome = {"status": "ok"}

                def _commit_regen():
                    latest = get_queue_item(sha256)
                    if not latest or latest.get("status") in REGEN_INELIGIBLE_STATUSES:
                        commit_outcome["status"] = "ineligible"
                        return False
                    latest_fp = ((latest.get("creator") or None), (latest.get("game") or None))
                    if not req.get("has_override_creator") and not req.get("has_override_game") and latest_fp != ctx_fingerprint:
                        commit_outcome["status"] = "context_changed"
                        return False
                    c_src = "manual" if (override_creator and (req.get("has_override_creator") or latest.get("creator_source") == "manual")) else ("gemini" if meta.get("creator") else (latest.get("creator_source") or "unknown"))
                    g_src = "manual" if (override_game and (req.get("has_override_game") or latest.get("game_source") == "manual")) else ("gemini" if meta.get("game") else (latest.get("game_source") or "unknown"))
                    resolved_c = override_creator if (c_src == "manual" and override_creator) else (meta.get("creator") or override_creator)
                    resolved_g = override_game if (g_src == "manual" and override_game) else (meta.get("game") or override_game)
                    store_cached_metadata(
                        sha256=sha256,
                        metadata=meta,
                        creator=resolved_c,
                        game=resolved_g,
                        prompt_version=eff_prompt_ver,
                        model=eff_primary,
                    )
                    cache_metadata(
                        sha256=sha256,
                        title=meta["title"],
                        description=meta["description"],
                        hashtags=meta["hashtags"],
                        search_tags=meta["tags"],
                        creator=resolved_c,
                        creator_source=c_src,
                        game=resolved_g,
                        game_source=g_src,
                    )
                    return True

                committed, commit_res = task_manager.run_if_active(gen_id, _commit_regen)
                if not committed:
                    raise TaskCancelledException("Metadata regeneration cancelled before commit.")

                if not commit_res:
                    if commit_outcome["status"] == "context_changed":
                        logger.warning(f"[REGENERATE] Discarded stale regeneration for '{video_path.name}' because creator/game changed mid-request.")
                    skipped += 1
                    processed += 1
                    task_manager.clear_active_regeneration(generation_id=gen_id)
                    task_manager.update_progress(
                        processed=processed,
                        message=f"Context changed for '{video_path.name}'; stale result discarded.",
                        current_item=video_path.name,
                        current_sha256=sha256,
                        stage="regeneration_skipped",
                        stage_label="Context changed",
                        generation_id=gen_id,
                        succeeded=succeeded,
                        failed=failed,
                        skipped=skipped,
                    )
                    continue

                succeeded += 1
                processed += 1
                task_manager.clear_active_regeneration(generation_id=gen_id)
                task_manager.update_progress(
                    processed=processed,
                    sub_progress=0.0,
                    message=f"Regenerated metadata for '{meta['title']}'",
                    current_item=video_path.name,
                    current_sha256=sha256,
                    stage="ready_for_review",
                    stage_label="Ready for review",
                    indeterminate=False,
                    generation_id=gen_id,
                    succeeded=succeeded,
                    failed=failed,
                    skipped=skipped,
                )

            except TaskCancelledException:
                raise
            except (GeminiTimeoutException, TimeoutError) as timeout_err:
                if task_manager.is_cancelled(generation_id=gen_id):
                    raise TaskCancelledException("Cancelled during Gemini timeout.") from timeout_err
                safe_err = _sanitize_error_text(timeout_err)
                logger.error(f"Gemini regeneration timed out for {sha256}: {safe_err}")
                failed += 1
                processed += 1
                failed_shas.append(sha256)
                last_failure_reason = f"Timed out: {safe_err}"
                task_manager.clear_active_regeneration(generation_id=gen_id)
                task_manager.update_progress(
                    processed=processed,
                    message=f"Regeneration timed out for '{video_path.name}': {safe_err}",
                    current_item=video_path.name,
                    current_sha256=sha256,
                    stage="failed",
                    stage_label="Timed out",
                    generation_id=gen_id,
                    succeeded=succeeded,
                    failed=failed,
                    skipped=skipped,
                )
            except Exception as exc:
                if task_manager.is_cancelled(generation_id=gen_id):
                    raise TaskCancelledException("Cancelled during Gemini error.") from exc
                try:
                    from test_gemini import classify_gemini_error
                    err_cat, is_sys_err, user_msg = classify_gemini_error(exc)
                except Exception:
                    err_cat, is_sys_err, user_msg = "error", False, "Gemini analysis failed."
                safe_err = _sanitize_error_text(exc)
                logger.error(f"Error regenerating clip {sha256} ({err_cat}): {safe_err}")
                failed += 1
                processed += 1
                failed_shas.append(sha256)
                last_failure_reason = f"{user_msg} ({safe_err})" if safe_err and safe_err != user_msg else user_msg
                task_manager.clear_active_regeneration(generation_id=gen_id)
                if is_sys_err:
                    rem_drained = task_manager.drain_pending_regeneration()
                    skipped += rem_drained
                    processed += rem_drained
                    task_manager.finish_task(
                        success=False,
                        error=f"{user_msg} ({safe_err})",
                        message=f"Regeneration stopped: {user_msg}",
                        stage="failed",
                        generation_id=gen_id,
                        succeeded=succeeded,
                        failed=failed,
                        skipped=skipped,
                        completion_outcome="failed",
                        failed_shas=failed_shas,
                    )
                    return
                task_manager.update_progress(
                    processed=processed,
                    message=f"Regeneration failed for '{video_path.name}': {safe_err}",
                    current_item=video_path.name,
                    current_sha256=sha256,
                    stage="failed",
                    stage_label="Failed",
                    generation_id=gen_id,
                    succeeded=succeeded,
                    failed=failed,
                    skipped=skipped,
                )

        if task_manager.is_cancelled(generation_id=gen_id):
            rem_cancelled = task_manager.drain_pending_regeneration() + 1
            task_manager.finish_task(
                success=False,
                message=f"Metadata regeneration cancelled ({succeeded} succeeded, {rem_cancelled} cancelled).",
                stage="cancelled",
                generation_id=gen_id,
                succeeded=succeeded,
                failed=failed,
                skipped=skipped,
                cancelled=rem_cancelled,
                failed_shas=failed_shas,
            )
            return

        if failed > 0:
            _reason_suffix = f" ({last_failure_reason})" if last_failure_reason else ""
            task_manager.finish_task(
                success=(succeeded > 0),
                message=f"Regeneration finished: {succeeded} updated, {failed} failed.{_reason_suffix}",
                error=(f"{failed} clip(s) failed regeneration: {last_failure_reason}" if last_failure_reason else f"{failed} clip(s) failed regeneration.") if succeeded == 0 else None,
                stage="completed" if succeeded > 0 else "failed",
                generation_id=gen_id,
                succeeded=succeeded,
                failed=failed,
                skipped=skipped,
                completion_outcome="completed_with_failures" if succeeded > 0 else "failed",
                failed_shas=failed_shas,
            )
        else:
            task_manager.finish_task(
                success=True,
                message=f"Regenerated metadata for {succeeded} clip(s) successfully.",
                stage="completed",
                generation_id=gen_id,
                succeeded=succeeded,
                failed=failed,
                skipped=skipped,
                completion_outcome="completed_success",
            )
    except TaskCancelledException:
        rem_cancelled = task_manager.drain_pending_regeneration() + 1
        logger.info(f"[REGENERATE] Cancelled regeneration queue ({succeeded} succeeded, {rem_cancelled} cancelled); existing metadata preserved.")
        task_manager.finish_task(
            success=False,
            message="Metadata regeneration cancelled by user.",
            stage="cancelled",
            generation_id=gen_id,
            succeeded=succeeded,
            failed=failed,
            skipped=skipped,
            cancelled=rem_cancelled,
            failed_shas=failed_shas,
        )
    except Exception as e:
        task_manager.drain_pending_regeneration()
        safe_err = _sanitize_error_text(e)
        logger.error(f"[REGENERATE] Fatal queue worker error: {safe_err}")
        task_manager.finish_task(success=False, error=safe_err, stage="failed", generation_id=gen_id)
    finally:
        if task_manager.get_generation_id() == gen_id and task_manager.is_running():
            task_manager.drain_pending_regeneration()
            task_manager.finish_task(success=False, message="Metadata regeneration ended.", stage="failed", generation_id=gen_id)


def _enqueue_regeneration_requests(requests_list: List[Dict[str, Any]], overwrite_manual_metadata: bool = False) -> Tuple[Dict[str, Any], int]:
    """Enqueues eligible clips into the authoritative FIFO regeneration queue or starts the worker."""
    import privacy_service
    if privacy_service.is_consent_withdrawn():
        return {
            "error": "Privacy & AI processing consent has been withdrawn. Re-enable consent in Settings → Storage & Data → Privacy & Data before using Gemini."
        }, 403
    if task_manager.is_cancelling():
        return {"error": "Regeneration is currently cancelling. Please wait."}, 409

    if task_manager.is_running():
        st = task_manager.get_status()
        if st.get("type") not in ("regenerate_queue", "regenerate_single"):
            return {"error": "Another incompatible operation is already running."}, 409

    eligible: List[Dict[str, Any]] = []
    ineligible_shas: List[str] = []
    manual_shas: List[str] = []
    for req in requests_list:
        sha = req["sha256"]
        item = get_queue_item(sha)
        if not item or item.get("status") in REGEN_INELIGIBLE_STATUSES:
            ineligible_shas.append(sha)
            continue
        if int(item.get("metadata_manual") or 0) == 1 and not overwrite_manual_metadata:
            manual_shas.append(sha)
        eligible.append({**req, "overwrite_manual_metadata": overwrite_manual_metadata})

    if manual_shas and not overwrite_manual_metadata:
        return {
            "success": False,
            "requires_overwrite_confirm": True,
            "manual_metadata_count": len(manual_shas),
            "manual_shas": manual_shas,
            "ineligible_shas": ineligible_shas,
        }, 200

    if not eligible:
        return {"error": "No eligible clips to regenerate.", "ineligible_shas": ineligible_shas}, 400

    if task_manager.is_running():
        gen_id = task_manager.get_generation_id()
        enq = task_manager.enqueue_regeneration(eligible, generation_id=gen_id)
        if enq.get("cancelling"):
            return {"error": "Regeneration is currently cancelling. Please wait."}, 409
        added = len(enq["queued_shas"])
        if added > 0:
            task_manager.add_total_items(added, generation_id=gen_id)
        snap = task_manager.get_status().get("regen_queue", {})
        return {
            "success": True,
            "queued_shas": enq["queued_shas"],
            "skipped_duplicate_shas": enq["skipped_duplicate_shas"],
            "ineligible_shas": ineligible_shas,
            "queue_positions": snap.get("positions", {}),
            "message": f"Added {added} clip(s) to regeneration queue." if added else "Clip(s) already queued for regeneration.",
        }, 200

    claimed = task_manager.start_task(
        "regenerate_queue",
        total_items=len(eligible),
        message=f"Starting metadata regeneration for {len(eligible)} clip(s)...",
        stage="gemini_analysis",
    )
    if not claimed:
        return {"error": "Another operation is already running."}, 409

    gen_id = task_manager.get_generation_id()
    enq = task_manager.enqueue_regeneration(eligible, generation_id=gen_id)
    t = threading.Thread(target=_run_regeneration_queue_worker, args=(gen_id,), daemon=True)
    task_manager.register_worker_thread(t, generation_id=gen_id)
    t.start()
    snap = task_manager.get_status().get("regen_queue", {})
    return {
        "success": True,
        "queued_shas": enq["queued_shas"],
        "skipped_duplicate_shas": enq["skipped_duplicate_shas"],
        "ineligible_shas": ineligible_shas,
        "queue_positions": snap.get("positions", {}),
        "message": "Metadata regeneration started.",
    }, 200


@app.route("/api/queue/regenerate/<sha256>", methods=["POST"])
def regenerate_single_clip(sha256: str):
    """Enqueues a single clip into the authoritative FIFO metadata regeneration queue."""
    item = get_queue_item(sha256)
    if not item:
        return jsonify({"error": "Clip not found in queue"}), 404

    data = request.get_json(silent=True) or {}
    req = {
        "sha256": sha256,
        "has_override_creator": "creator" in data,
        "override_creator": data.get("creator"),
        "has_override_game": "game" in data,
        "override_game": data.get("game"),
    }
    overwrite_manual = bool(data.get("overwrite_manual_metadata", True))
    body, status_code = _enqueue_regeneration_requests([req], overwrite_manual_metadata=overwrite_manual)
    return jsonify(body), status_code


@app.route("/api/queue/regenerate-batch", methods=["POST"])
def regenerate_batch_clips():
    """Enqueues multiple selected clips or all stale clips into the FIFO regeneration queue."""
    data = request.get_json(silent=True) or {}
    mode = str(data.get("mode", "")).strip().lower()
    overwrite_manual = bool(data.get("overwrite_manual_metadata", False))

    if mode == "stale":
        shas = [
            q["sha256"]
            for q in list_queue()
            if int(q.get("metadata_stale") or 0) == 1 and q.get("status") not in REGEN_INELIGIBLE_STATUSES
        ]
    else:
        shas = list(dict.fromkeys([str(s).strip() for s in (data.get("sha256_list") or []) if str(s).strip()]))

    if not shas:
        return jsonify({"error": "No eligible clips found to regenerate."}), 400

    reqs = [{"sha256": s, "has_override_creator": False, "has_override_game": False} for s in shas]
    body, status_code = _enqueue_regeneration_requests(reqs, overwrite_manual_metadata=overwrite_manual)
    return jsonify(body), status_code


@app.route("/api/queue/regenerate/remove/<sha256>", methods=["POST"])
def remove_pending_regeneration_clip(sha256: str):
    """Removes a pending clip from the regeneration queue without interrupting the active clip."""
    removed = task_manager.remove_pending_regeneration(sha256)
    if not removed:
        return jsonify({"error": "Clip is not pending in the regeneration queue (it may already be active or completed)."}), 404
    snap = task_manager.get_status().get("regen_queue", {})
    return jsonify({"success": True, "removed_sha256": sha256, "regen_queue": snap})


@app.route("/api/creators", methods=["GET"])
def get_creators():
    """Returns list of registered creators."""
    conn = get_connection()
    try:
        creators = list_creators_from_db(conn)
        return jsonify({"creators": creators})
    finally:
        conn.close()


@app.route("/api/creators", methods=["POST"])
def add_creator():
    """Adds or updates a creator in the registry (trimmed, validated, case-insensitive dedup)."""
    data = request.get_json() or {}
    try:
        canonical_name = validate_context_entry_name(data.get("canonical_name", ""), kind="streamer")
    except ValueError as ve:
        return jsonify({"error": str(ve)}), 400

    aliases = data.get("aliases", [])
    channel_info = str(data.get("channel_info", "")).strip()

    conn = get_connection()
    try:
        res = register_or_update_creator(conn, canonical_name, aliases, channel_info)
        return jsonify({"success": True, "creator": res, "created": res.get("created", True)})
    except ValueError as ve:
        return jsonify({"error": str(ve)}), 400
    finally:
        conn.close()


@app.route("/api/games", methods=["GET"])
def get_known_games():
    """Returns curated and previously seen game/content categories."""
    return jsonify({"games": list_known_games()})


@app.route("/api/games", methods=["POST"])
def add_game():
    """Persists a custom game/category to SQLite with case-insensitive deduplication."""
    data = request.get_json() or {}
    try:
        res = add_known_game(data.get("name", ""))
        return jsonify({"success": True, "game": res["name"], "created": res["created"], "games": list_known_games()})
    except ValueError as ve:
        return jsonify({"error": str(ve)}), 400


@app.route("/api/queue/context/<sha256>", methods=["POST"])
def update_clip_context(sha256: str):
    """Updates creator and/or game context for a queued clip without overwriting title/description/tags."""
    if task_manager.is_running():
        st = task_manager.get_status()
        if st.get("stage") == "upload" or st.get("type") in ("upload_batch", "upload_now"):
            return jsonify({"error": "Cannot modify clip context while an upload is active."}), 409

    data = request.get_json() or {}
    update_creator = "creator" in data
    update_game = "game" in data
    if not update_creator and not update_game:
        return jsonify({"error": "No creator or game provided"}), 400

    raw_creator = data.get("creator") if update_creator else None
    raw_game = data.get("game") if update_game else None
    creator_source = data.get("creator_source")
    game_source = data.get("game_source")

    if update_creator:
        c_str = str(raw_creator or "").strip()
        if c_str.lower() in ("", "unknown", "auto", "__auto__"):
            # Auto-detect mode: restore filename hint if available, else unknown
            item = get_queue_item(sha256)
            if item:
                det_c, det_src = parse_creator_from_filename(item.get("file_name", ""))
                raw_creator = det_c
                creator_source = det_src if det_c else "unknown"
            else:
                raw_creator = None
                creator_source = "unknown"
        else:
            raw_creator = c_str
            creator_source = creator_source or "manual"
            if data.get("register_creator"):
                conn = get_connection()
                try:
                    existing_creators = {c["canonical_name"].lower() for c in list_creators_from_db(conn)}
                    if c_str.lower() not in existing_creators:
                        register_or_update_creator(conn, c_str, [c_str.lower()], "")
                finally:
                    conn.close()

    if update_game:
        g_str = str(raw_game or "").strip()
        if g_str.lower() in ("", "unknown", "auto", "__auto__"):
            raw_game = None
            game_source = "unknown"
        else:
            raw_game = g_str
            game_source = game_source or "manual"
            if data.get("register_game"):
                try:
                    raw_game = add_known_game(g_str)["name"]
                except ValueError:
                    pass

    result = assign_clip_context(
        sha256=sha256,
        creator=raw_creator,
        update_creator=update_creator,
        creator_source=creator_source,
        game=raw_game,
        update_game=update_game,
        game_source=game_source,
    )
    if not result.get("updated"):
        reason = result.get("reason")
        if reason == "not_found":
            return jsonify({"error": "Clip not found in queue"}), 404
        if reason == "uploading":
            return jsonify({"error": "Cannot modify clip context while uploading."}), 409
        return jsonify({"error": "Failed to update clip context"}), 400

    return jsonify({
        "success": True,
        "item": result["item"],
        "had_prepared_metadata": result.get("had_prepared_metadata", False),
        "was_approved": result.get("was_approved", False),
        "needs_regeneration_hint": result.get("had_prepared_metadata", False),
    })


@app.route("/api/queue/batch_assign_context", methods=["POST"])
def batch_assign_context():
    """Assigns creator and/or game to multiple selected clips while respecting active uploads & manual selections."""
    if task_manager.is_running():
        st = task_manager.get_status()
        if st.get("stage") == "upload" or st.get("type") in ("upload_batch", "upload_now"):
            return jsonify({"error": "Cannot modify clip context while an upload is active."}), 409

    data = request.get_json() or {}
    sha256_list = data.get("sha256_list", [])
    if not sha256_list:
        return jsonify({"error": "sha256_list cannot be empty"}), 400

    assign_creator = "creator" in data and data.get("creator") is not None and str(data.get("creator")).strip() != ""
    assign_game = "game" in data and data.get("game") is not None and str(data.get("game")).strip() != ""
    if not assign_creator and not assign_game:
        return jsonify({"error": "Specify at least creator or game to assign."}), 400

    overwrite_manual = bool(data.get("overwrite_manual", False))
    if assign_creator and data.get("register_creator"):
        try:
            c_clean = validate_context_entry_name(data.get("creator", ""), kind="streamer")
            conn = get_connection()
            try:
                register_or_update_creator(conn, c_clean, [c_clean.lower()], "")
            finally:
                conn.close()
        except ValueError:
            pass
    if assign_game and data.get("register_game"):
        try:
            add_known_game(data.get("game", ""))
        except ValueError:
            pass

    res = batch_assign_context_to_queue(
        sha256_list=sha256_list,
        creator=data.get("creator") if assign_creator else None,
        assign_creator=assign_creator,
        game=data.get("game") if assign_game else None,
        assign_game=assign_game,
        overwrite_manual=overwrite_manual,
    )
    return jsonify({
        "success": True,
        **res,
        "requires_overwrite_confirm": (not overwrite_manual and res.get("skipped_manual_count", 0) > 0),
    })


@app.route("/api/queue/batch_assign_creator", methods=["POST"])
def batch_assign_creator():
    """Assigns a creator to multiple queued items in batch mode."""
    data = request.get_json() or {}
    sha256_list = data.get("sha256_list", [])
    creator = data.get("creator")
    if not sha256_list:
        return jsonify({"error": "sha256_list cannot be empty"}), 400

    count = batch_assign_creator_to_queue(sha256_list, creator)
    logger.info(f"Batch assigned creator '{creator or 'Unknown'}' to {count} clips.")
    return jsonify({"success": True, "updated_count": count})


@app.route("/api/queue/update/<sha256>", methods=["POST"])
def update_clip_metadata(sha256: str):
    """Updates editable metadata for a queued clip, including creator and game."""
    data = request.get_json() or {}
    item = get_queue_item(sha256)
    if not item:
        return jsonify({"error": "Clip not found in queue"}), 404

    title = str(data.get("title", item.get("title") or "")).strip()[:100]
    description = str(data.get("description", item.get("description") or "")).strip()
    hashtags = data.get("hashtags") if "hashtags" in data else json.loads(item.get("hashtags") or "[]")
    search_tags = data.get("search_tags") if "search_tags" in data else json.loads(item.get("search_tags") or "[]")
    visibility = str(data.get("visibility", item.get("visibility") or "private")).lower()
    category_id = str(data.get("category_id", item.get("category_id") or "20"))
    creator = data.get("creator") if "creator" in data else item.get("creator")
    game = data.get("game") if "game" in data else item.get("game")
    clear_stale = data.get("clear_stale") if "clear_stale" in data else None
    has_mfk = "made_for_kids" in data
    mfk_val: Optional[bool] = None
    if has_mfk:
        raw_mfk = data.get("made_for_kids")
        if raw_mfk is None or str(raw_mfk).strip().lower() in ("", "unknown", "none", "null"):
            mfk_val = None
        elif isinstance(raw_mfk, bool):
            mfk_val = raw_mfk
        elif str(raw_mfk).strip().lower() in ("true", "1", "yes"):
            mfk_val = True
        elif str(raw_mfk).strip().lower() in ("false", "0", "no"):
            mfk_val = False
        else:
            return jsonify({"error": "made_for_kids must be true, false, or null"}), 400

    if not title:
        return jsonify({"error": "Title cannot be empty"}), 400

    clean_creator = str(creator).strip() if creator is not None and str(creator).strip().lower() != "unknown" else None
    clean_game = str(game).strip() if game is not None and str(game).strip().lower() != "unknown" else None

    success = update_queue_metadata(
        sha256=sha256,
        title=title,
        description=description,
        hashtags=hashtags,
        search_tags=search_tags,
        visibility=visibility,
        category_id=category_id,
        creator=clean_creator,
        creator_source="manual" if clean_creator else "unknown",
        game=clean_game,
        clear_stale=bool(clear_stale) if clear_stale is not None else None,
        made_for_kids=mfk_val,
        update_made_for_kids=has_mfk,
    )
    if success:
        return jsonify({"success": True, "message": "Metadata updated successfully."})
    return jsonify({"error": "Failed to update metadata"}), 500


@app.route("/api/queue/approve/<sha256>", methods=["POST"])
def approve_clip(sha256: str):
    """
    Approves a single queued clip via the authoritative scheduler transaction.
    Enforces metadata readiness, uncertain confirmation, stale review, daily cap (1-50),
    slot collision checks, and expired-slot policy (block by default, optional auto-reassign).
    """
    item = get_queue_item(sha256)
    if not item:
        return jsonify(planner_service.build_planner_error("ITEM_NOT_FOUND", "Clip not found in queue", target_id=sha256)), 404

    data = request.get_json(silent=True) or {}
    confirm_uncertain = bool(data.get("confirm_uncertain", False))
    if item["status"] == "uncertain" and not confirm_uncertain:
        return jsonify(planner_service.build_planner_error(
            "RECONCILIATION_REQUIRED",
            "This clip is in 'uncertain' state (upload outcome unknown). Explicit confirmation (confirm_uncertain: true) is required before approving for retry.",
            target_id=sha256,
            reconciliation_required=True,
        )), 400

    if item["status"] == "pending" or not item.get("title") or item["title"] == "(Pending Gemini Analysis)":
        return jsonify(planner_service.build_planner_error(
            "METADATA_INCOMPLETE",
            "Cannot approve clip: Gemini metadata analysis has not been performed yet. Please run Prepare All Clips first.",
            target_id=sha256,
        )), 400

    confirm_stale = bool(data.get("confirm_stale", False))
    if item.get("metadata_stale") and not confirm_stale:
        return jsonify({
            **planner_service.build_planner_error(
                "METADATA_STALE",
                "Creator or game changed after metadata generation. Please regenerate metadata or explicitly confirm (confirm_stale: true) before approving.",
                target_id=sha256,
            ),
            "stale_requires_confirm": True,
        }), 400

    res = planner_service.atomic_approve_queue_item(
        sha256,
        confirm_uncertain=confirm_uncertain,
        confirm_stale=confirm_stale,
        allow_auto_reassign=bool(data.get("allow_auto_reassign", False)),
        target_slot_input=data.get("scheduled_time"),
        auto_assign_if_missing=bool(data.get("auto_assign_slot", False)),
    )
    if res.get("ok"):
        return jsonify({
            "success": True,
            "message": "Clip approved." if not res.get("reassigned") else f"Clip approved and reassigned to {res.get('scheduled_time')}.",
            **res,
        })
    status_code = 409 if res.get("error_code") in ("SLOT_OCCUPIED", "DAILY_CAP_EXCEEDED") else 400
    return jsonify(res), status_code


@app.route("/api/queue/reconcile/<sha256>", methods=["POST"])
def reconcile_clip(sha256: str):
    """
    Explicitly reconciles an uncertain item:
    Action 'mark_uploaded': Provide video_id -> records upload in history, removes from queue, moves file to Uploaded.
    Action 'approve_retry': Creator confirms video was not uploaded on YouTube -> marks status = 'approved'.
    """
    item = get_queue_item(sha256)
    if not item:
        return jsonify({"error": "Clip not found in queue"}), 404

    data = request.get_json() or {}
    action = data.get("action")

    if action == "mark_uploaded":
        video_id = str(data.get("video_id", "")).strip()
        if not video_id:
            return jsonify({"error": "Video ID required to mark as uploaded"}), 400

        video_path = Path(item["file_path"])
        if not video_path.is_file():
            video_path = get_pending_dir() / item["file_name"]

        record_upload(
            file_path=video_path,
            video_id=video_id,
            title=item.get("title") or video_path.stem,
            privacy_status=item.get("visibility", "private"),
            category_id=item.get("category_id", "20"),
            publish_at=item.get("publish_at"),
            status="scheduled" if item.get("publish_at") else "uploaded",
            source="manual_reconciliation",
        )
        safe_move_file(video_path, get_uploaded_dir())
        delete_queue_item(sha256)
        logger.info(f"Reconciled uncertain clip '{item['file_name']}' as uploaded (Video ID: {video_id}).")
        return jsonify({"success": True, "message": f"Clip reconciled and recorded as uploaded ({video_id})."})

    elif action == "approve_retry":
        if not data.get("confirmed"):
            return jsonify({"error": "Explicit confirmation required to re-attempt upload."}), 400

        update_queue_status(
            sha256,
            status="approved",
            last_error="Reconciled by user: confirmed not uploaded on YouTube; approved for retry.",
        )
        logger.info(f"Reconciled uncertain clip '{item['file_name']}': approved for retry by creator.")
        return jsonify({"success": True, "message": "Clip reconciled and approved for upload."})

    else:
        return jsonify({"error": "Invalid action. Use 'mark_uploaded' or 'approve_retry'."}), 400


@app.route("/api/queue/approve-all", methods=["POST"])
def approve_all_clips():
    """Bulk approves all clips that have Gemini metadata ready, enforcing stale metadata review and scheduling rules."""
    data = request.get_json(silent=True) or {}
    confirm_stale = bool(data.get("confirm_stale", False))
    allow_auto_reassign = bool(data.get("allow_auto_reassign", False))
    ready_items = list_queue(status_filter="metadata_ready")
    stale_items = [i for i in ready_items if i.get("metadata_stale")]
    if stale_items and not confirm_stale:
        non_stale_count = len(ready_items) - len(stale_items)
        if non_stale_count == 0:
            names = ", ".join(i.get("file_name", "clip") for i in stale_items[:3])
            return jsonify({
                "error": f"All ready clip(s) ({names}) have stale metadata after creator/game changes. Regenerate or confirm (confirm_stale: true).",
                "stale_requires_confirm": True,
                "skipped_stale_count": len(stale_items),
            }), 400
    res = planner_service.atomic_approve_all_queue_items(
        confirm_stale=confirm_stale,
        allow_auto_reassign=allow_auto_reassign,
    )
    skipped_stale = 0 if confirm_stale else len(stale_items)
    return jsonify({
        "success": True,
        "approved_count": res["approved_count"],
        "approved_shas": res.get("approved_shas", []),
        "skipped": res.get("skipped", []),
        "skipped_stale_count": skipped_stale,
    })


@app.route("/api/queue/reject/<sha256>", methods=["POST"])
def reject_clip(sha256: str):
    r"""
    Rejects a clip:
    1. Validates that the clip is not currently uploading, scheduled, or already uploaded.
    2. Moves the original MP4 from D:\YouTube\Pending to D:\YouTube\Rejected.
    3. Handles file collisions without overwriting.
    4. Handles locked files or missing files with clear errors.
    5. Records full audit history and reason in rejected_clips table.
    6. Removes the item from active upload queue atomically.
    7. Recovers (rolls back file move) if the database update fails.
    """
    item = get_queue_item(sha256)
    if not item:
        return jsonify({"error": "Clip not found in queue"}), 404

    # Safeguard 1: Never reject/move an already-uploaded or scheduled clip
    if item.get("status") in ("uploading", "scheduled", "uploaded", "published"):
        return jsonify({
            "error": f"Cannot reject clip in '{item['status']}' state. It is already registered or scheduled on YouTube."
        }), 400

    # Safeguard 2: Check if already in uploads history
    conn = get_connection()
    try:
        dup = conn.execute("SELECT video_id FROM uploads WHERE sha256 = ?", (sha256,)).fetchone()
        if dup:
            return jsonify({
                "error": f"Cannot reject clip: Video ID {dup['video_id']} is already recorded in YouTube upload history."
            }), 400
    finally:
        conn.close()

    # Locate source video file
    video_path = Path(item.get("file_path", ""))
    if not video_path.is_file():
        video_path = get_pending_dir() / item["file_name"]

    if not video_path.is_file():
        return jsonify({
            "error": f"Original video file '{item['file_name']}' not found on disk."
        }), 404

    # Check for file locks (read test)
    try:
        with open(video_path, "rb") as f:
            _ = f.read(1024)
    except (IOError, OSError, PermissionError) as lock_err:
        return jsonify({
            "error": f"Cannot reject '{item['file_name']}': File is currently locked or in use ({lock_err})."
        }), 409

    # Rejection reason from request body
    data = request.get_json(silent=True) or {}
    reason = data.get("reason", "").strip() or "User rejected from dashboard"

    # Safely move file to D:\YouTube\Rejected
    _rej_dir = get_rejected_dir()
    _rej_dir.mkdir(parents=True, exist_ok=True)
    try:
        moved_target = safe_move_file(video_path, _rej_dir)
    except Exception as move_err:
        logger.error(f"[REJECT] Failed to move '{video_path.name}' to Rejected folder: {move_err}")
        return jsonify({
            "error": f"Failed to move file to Rejected folder: {move_err}"
        }), 500

    # Record rejection in database and delete from queue
    try:
        rejected_record = reject_queue_item(
            sha256=sha256,
            rejected_path=str(moved_target),
            reason=reason,
        )
        if not rejected_record:
            # Rollback file move if queue item vanished
            import shutil
            shutil.move(str(moved_target), str(video_path))
            return jsonify({"error": "Failed to update database; queue item not found. File restored."}), 404

        logger.info(f"[REJECT] Successfully rejected and moved '{item['file_name']}' to '{moved_target}'. Reason: {reason}")
        return jsonify({
            "success": True,
            "message": f"Clip '{item['file_name']}' moved to Rejected folder and removed from queue.",
            "file_name": item["file_name"],
            "rejected_path": str(moved_target),
            "reason": reason,
        })
    except Exception as db_err:
        # Recover file move if database operation threw an exception
        logger.error(f"[REJECT] Database error after moving file, rolling back move: {db_err}")
        try:
            import shutil
            shutil.move(str(moved_target), str(video_path))
        except Exception as rollback_err:
            logger.critical(f"[REJECT] Rollback move also failed: {rollback_err}")
        return jsonify({
            "error": f"Database error occurred while rejecting clip: {db_err}. File move rolled back."
        }), 500


@app.route("/api/queue/rejected", methods=["GET"])
def get_rejected_clips_history():
    """Returns the list of rejected clips audit records."""
    records = list_rejected_clips(limit=50)
    return jsonify({"success": True, "rejected_clips": records})


@app.route("/api/queue/reschedule/<sha256>", methods=["POST"])
def reschedule_clip(sha256: str):
    """
    Reschedules a queued clip atomically to a valid future date and time in IST.
    Enforces >=15m lead time, daily cap (1-50), blocked slots, and collision prevention.
    """
    data = request.get_json() or {}
    dt_input = data.get("scheduled_time")
    allow_auto_reassign = bool(data.get("allow_auto_reassign", False))

    if not dt_input and not allow_auto_reassign:
        return jsonify(planner_service.build_planner_error(
            "INVALID_TIMESTAMP",
            "Invalid date/time format. Use YYYY-MM-DDTHH:MM.",
            target_id=sha256,
        )), 400

    res = planner_service.atomic_reserve_or_reschedule_queue_item(
        sha256=sha256,
        target_slot_input=dt_input,
        reserve_capacity=True,
        source="manual",
        min_lead_minutes=15,
        allow_auto_reassign=allow_auto_reassign,
    )
    if res.get("ok"):
        return jsonify({
            "success": True,
            "scheduled_time": res["scheduled_time"],
            "publish_at": res["publish_at"],
            "reassigned": res.get("reassigned", False),
            "message": f"Rescheduled to {res['scheduled_time']}.",
        })
    err_code = res.get("error_code")
    if err_code == "ITEM_NOT_FOUND":
        return jsonify(res), 404
    if err_code in ("SLOT_OCCUPIED", "DAILY_CAP_EXCEEDED"):
        return jsonify(res), 409
    return jsonify(res), 400


def _get_timed_mock_upload_spec() -> Optional[Dict[str, Any]]:
    if not (
        os.environ.get("SHORTSUPLOADER_ISOLATED_TEST") == "1"
        and os.environ.get("SHORTSUPLOADER_STRICT_ISOLATION") == "1"
    ):
        return None
    raw = os.environ.get("SHORTSUPLOADER_TEST_UPLOAD_MOCK", "").strip()
    if not raw:
        return None
    spec: Dict[str, Any] = {"duration_seconds": 16.0, "total_bytes": 16 * 1024 * 1024, "chunk_count": 16}
    try:
        mp = Path(raw)
        if mp.is_file():
            loaded = json.loads(mp.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                spec.update(loaded)
    except Exception:
        pass
    return spec


def _simulate_timed_mock_upload(
    video_path: Path,
    batch_bytes_prior: int,
    batch_total_bytes: int,
    gen_id: int,
    spec: Dict[str, Any],
) -> int:
    """Simulates chunked byte acknowledgements for isolated staging telemetry verification."""
    import test_gemini as _tg
    dur = max(1.0, float(spec.get("duration_seconds", 16.0)))
    tot_bytes = max(1024, int(spec.get("total_bytes", 16 * 1024 * 1024)))
    chunks = max(2, int(spec.get("chunk_count", 16)))
    step_sec = dur / float(chunks)
    task_manager.reset_transfer_metrics(generation_id=gen_id)
    for i in range(1, chunks + 1):
        if task_manager.is_cancelled(generation_id=gen_id):
            raise TaskCancelledException("Mock upload cancelled by user.")
        confirmed = int((tot_bytes * i) / chunks)
        task_manager.update_transfer_progress(
            bytes_confirmed=confirmed,
            total_bytes=tot_bytes,
            phase="transferring",
            batch_bytes_prior=batch_bytes_prior,
            batch_total_bytes=batch_total_bytes,
            generation_id=gen_id,
        )
        _tg._interruptible_sleep(
            step_sec,
            cancel_checker=lambda: task_manager.is_cancelled(generation_id=gen_id),
            cancel_event=task_manager.cancel_event,
            context=f"Mock upload ({video_path.name})",
        )
    task_manager.update_transfer_progress(
        bytes_confirmed=tot_bytes,
        total_bytes=tot_bytes,
        phase="confirming",
        batch_bytes_prior=batch_bytes_prior,
        batch_total_bytes=batch_total_bytes,
        generation_id=gen_id,
    )
    _tg._interruptible_sleep(
        0.4,
        cancel_checker=lambda: task_manager.is_cancelled(generation_id=gen_id),
        cancel_event=task_manager.cancel_event,
        context=f"Mock upload confirmation ({video_path.name})",
    )
    return tot_bytes


@app.route("/api/queue/upload-now", methods=["POST"])
def trigger_upload_now():
    """
    Executes immediate (non-scheduled) resumable upload for approved clips.
    - Explicitly sets publish_at = None, bypassing scheduled release delay.
    - Enforces explicit visibility selection ('private' or 'public').
    - Performs pre-upload duplicate reconciliation check.
    - Enforces daily release cap for today IST.
    - Safe exception isolation: errors on one clip do not crash the batch.
    - Moves file to Uploaded folder on success.
    """
    if task_manager.is_running():
        return jsonify({"error": "Another operation is already running."}), 409

    data = request.get_json() or {}
    default_dry_run = str(get_setting("dry_run", "true")).lower() == "true"
    dry_run = True if _is_forced_dry_run() else (bool(data["dry_run"]) if "dry_run" in data else default_dry_run)
    confirm = bool(data.get("confirm", False))

    if not dry_run and not confirm:
        return jsonify({"error": "Explicit confirmation required for live YouTube uploads."}), 400

    visibility = str(data.get("visibility", "private")).strip().lower()
    if visibility not in ("private", "unlisted", "public"):
        return jsonify({"error": "Visibility must be explicitly selected as 'private', 'unlisted', or 'public'."}), 400

    # Optional explicit audience override from Upload Now dialog
    has_req_mfk = "made_for_kids" in data and data.get("made_for_kids") is not None
    req_mfk_val: Optional[bool] = None
    if has_req_mfk:
        raw_mfk = data.get("made_for_kids")
        if isinstance(raw_mfk, bool):
            req_mfk_val = raw_mfk
        elif str(raw_mfk).strip().lower() in ("true", "1", "yes"):
            req_mfk_val = True
        elif str(raw_mfk).strip().lower() in ("false", "0", "no"):
            req_mfk_val = False
        else:
            return jsonify({"error": "made_for_kids must be a boolean (true or false)."}), 400

    # Determine target approved clips
    sha256_list = data.get("sha256_list")
    if not sha256_list and data.get("sha256"):
        sha256_list = [data["sha256"]]

    if sha256_list:
        items = [get_queue_item(sha) for sha in sha256_list]
        items = [i for i in items if i and i.get("status") == "approved"]
    else:
        items = list_queue(status_filter="approved")

    if not items:
        return jsonify({"error": "No approved clips ready for immediate upload."}), 400

    # Guard: Ensure incomplete clips without title/metadata cannot be uploaded
    incomplete = [i for i in items if not i.get("title") or i.get("title") == "(Pending Gemini Analysis)"]
    if incomplete:
        names = ", ".join(i.get("file_name", "clip") for i in incomplete)
        return jsonify({"error": f"Cannot upload incomplete clips ({names}): Gemini metadata has not been generated."}), 400

    # Guard: Require verified channel & deliberate audience selection for live uploads
    expected_ch_id = data.get("expected_channel_id")
    if expected_ch_id is not None:
        cur_ch = get_cached_channel_info() if "get_cached_channel_info" in globals() else None
        cur_ch_id = str((cur_ch or {}).get("channel_id") or "")
        if not dry_run and not get_oauth_status().get("authorized"):
            return jsonify({
                "error": "YouTube account is not connected. Connect YouTube in Settings before uploading.",
                "stale_confirmation": True,
            }), 400
        if cur_ch_id != str(expected_ch_id):
            return jsonify({
                "error": "Connected YouTube channel changed during review. Please review the updated account before uploading.",
                "stale_confirmation": True,
            }), 409

    if not dry_run:
        missing_mfk = [
            i for i in items
            if (req_mfk_val if has_req_mfk else i.get("made_for_kids")) is None
        ]
        if missing_mfk:
            names = ", ".join(i.get("file_name", "clip") for i in missing_mfk[:3])
            return jsonify({
                "error": f"Audience review required (Made for Kids: Yes or No) before live upload for: {names}.",
                "audience_review_required": True,
            }), 400

    # Guard: Enforce stale metadata review before immediate upload
    stale_items = [i for i in items if i.get("metadata_stale")]
    if stale_items and not bool(data.get("confirm_stale", False)):
        names = ", ".join(i.get("file_name", "clip") for i in stale_items[:3])
        return jsonify({
            "error": f"Cannot upload clip(s) with stale metadata ({names}) after creator/game changes. Regenerate or confirm (confirm_stale: true).",
            "stale_requires_confirm": True,
        }), 400

    # Daily release limit validation for today IST (canonical UTC->IST conversion + cap 1-50)
    now_ist = get_now_ist()
    today_str = now_ist.strftime("%Y-%m-%d")
    cap_info = planner_service.calculate_daily_capacity(today_str)
    today_uploads_count = int(cap_info["used_capacity"])
    already_slotted_today = sum(
        1 for i in items
        if database.utc_to_ist_date_str(i.get("publish_at") or i.get("scheduled_time")) == today_str
    )
    additional_slots_needed = max(0, len(items) - already_slotted_today)
    max_uploads_per_day = int(cap_info["effective_cap"] or planner_service.get_max_uploads_per_day())
    if not dry_run and (today_uploads_count + additional_slots_needed) > max_uploads_per_day:
        return jsonify(planner_service.build_planner_error(
            "DAILY_CAP_EXCEEDED",
            f"Daily upload limit reached: {today_uploads_count}/{max_uploads_per_day} releases today. Cannot upload {len(items)} more immediately.",
        )), 400

    claimed = task_manager.start_task(
        "upload_now",
        total_items=len(items),
        message="Starting simulation..." if dry_run else "Initializing immediate upload...",
        stage="simulating_upload" if dry_run else "upload",
        session_title="Upload simulation" if dry_run else "Immediate upload",
        dry_run=dry_run,
    )
    if not claimed:
        return jsonify({"error": "Another operation is already running."}), 409

    gen_id = task_manager.get_generation_id()

    def worker():
        try:
            youtube = None
            if not dry_run:
                youtube = get_youtube_client()
                ch = get_authorized_channel(youtube)
                logger.info(f"[UPLOAD NOW] Authorized YouTube Channel: {ch['channel_title']} ({ch['channel_id']})")

            success_count = 0
            fail_count = 0
            uncertain_count = 0
            skipped_count = 0
            failed_shas: List[str] = []
            paused_reason: Optional[str] = None

            def _item_size(it: Dict[str, Any]) -> int:
                vp = Path(it.get("file_path", ""))
                if not vp.is_file():
                    vp = get_pending_dir() / it.get("file_name", "")
                return int(vp.stat().st_size) if vp.is_file() else 0

            mock_up_spec = _get_timed_mock_upload_spec() if dry_run else None
            batch_total_bytes = (int(mock_up_spec["total_bytes"]) * len(items)) if mock_up_spec else (0 if dry_run else sum(_item_size(it) for it in items))
            batch_bytes_prior = 0

            for idx, item in enumerate(items):
                if task_manager.is_cancelled(generation_id=gen_id):
                    logger.info("[UPLOAD NOW] Upload Now cancelled by user before next clip.")
                    task_manager.finish_task(
                        success=False,
                        message=f"Upload Now cancelled by user ({success_count}/{len(items)} uploaded).",
                        stage="cancelled",
                        generation_id=gen_id,
                        succeeded=success_count,
                        failed=fail_count,
                        uncertain=uncertain_count,
                        skipped=skipped_count,
                        cancelled=max(0, len(items) - idx),
                        failed_shas=failed_shas,
                    )
                    return

                cur_file_size = _item_size(item)
                try:
                    video_path = Path(item["file_path"])
                    if not video_path.is_file():
                        video_path = get_pending_dir() / item["file_name"]

                    task_manager.update_progress(
                        processed=idx,
                        message=f"Validating metadata ({idx+1}/{len(items)}): {video_path.name}",
                        current_item=video_path.name,
                        current_sha256=item.get("sha256"),
                        current_index=idx + 1,
                        stage="validating_metadata",
                        stage_label="Validating metadata",
                        indeterminate=False,
                        succeeded=success_count,
                        failed=fail_count,
                        uncertain=uncertain_count,
                        skipped=skipped_count,
                        generation_id=gen_id,
                    )

                    # File existence & readability check
                    if not video_path.is_file():
                        err_msg = f"Video file not found or inaccessible at '{video_path}'."
                        logger.error(f"[UPLOAD NOW] {err_msg}")
                        update_queue_status(item["sha256"], status="failed", last_error=err_msg, increment_attempt=True)
                        fail_count += 1
                        if item.get("sha256"):
                            failed_shas.append(item["sha256"])
                        continue

                    try:
                        with open(video_path, "rb") as test_f:
                            _ = test_f.read(1024)
                    except (PermissionError, OSError) as read_err:
                        err_msg = f"Cannot read video file '{video_path.name}': {read_err}"
                        logger.error(f"[UPLOAD NOW] {err_msg}")
                        update_queue_status(item["sha256"], status="failed", last_error=err_msg, increment_attempt=True)
                        fail_count += 1
                        if item.get("sha256"):
                            failed_shas.append(item["sha256"])
                        continue

                    title = item["title"] or video_path.stem
                    description = item["description"] or ""
                    tags = json.loads(item["search_tags"]) if item.get("search_tags") else []
                    category_id = item.get("category_id", "20")

                    # Dry-Run Simulation: Bypass publishAt completely
                    if dry_run:
                        task_manager.set_item_stage(
                            stage="simulating_upload",
                            stage_label="Validating clip and scheduling settings",
                            current_item=video_path.name,
                            current_sha256=item.get("sha256"),
                            current_index=idx + 1,
                            indeterminate=False,
                            message=f"Simulating upload ({idx+1}/{len(items)}): {video_path.name}",
                            generation_id=gen_id,
                        )
                        logger.info(
                            f"[DRY-RUN] Verified Upload Now payload for '{video_path.name}': "
                            f"visibility='{visibility}', publishAt=None (immediate release)"
                        )
                        if mock_up_spec is not None:
                            batch_bytes_prior += _simulate_timed_mock_upload(
                                video_path=video_path,
                                batch_bytes_prior=batch_bytes_prior,
                                batch_total_bytes=batch_total_bytes,
                                gen_id=gen_id,
                                spec=mock_up_spec,
                            )
                        else:
                            time.sleep(0.5)
                        success_count += 1
                        try:
                            activity_service.record_event(
                                category="upload",
                                severity="success",
                                title=f"Simulated upload: {video_path.name}",
                                description="Validated clip and scheduling settings in simulation mode. No video was uploaded.",
                                session_id=task_manager.get_session_id(gen_id),
                                clip_sha256=item.get("sha256"),
                                clip_name=video_path.name,
                                outcome="success",
                                details={"dry_run": True, "publish_at": None},
                            )
                        except Exception:
                            pass
                        continue

                    task_manager.reset_transfer_metrics(generation_id=gen_id)

                    task_manager.set_item_stage(
                        stage="checking_daily_cap",
                        stage_label="Checking daily upload cap",
                        current_item=video_path.name,
                        current_sha256=item.get("sha256"),
                        current_index=idx + 1,
                        indeterminate=False,
                        generation_id=gen_id,
                    )

                    # Re-check daily cap right before live upload (protects against concurrent uploads)
                    cur_today_str = get_now_ist().strftime("%Y-%m-%d")
                    cur_today_cnt = count_uploads_for_day(cur_today_str)
                    item_slotted_today = 1 if (item.get("scheduled_time") or "").startswith(cur_today_str) else 0
                    if (cur_today_cnt - item_slotted_today) >= max_uploads_per_day:
                        cap_msg = f"Daily upload limit reached ({cur_today_cnt}/{max_uploads_per_day}). Stopping remaining instant uploads."
                        logger.warning(f"[UPLOAD NOW] {cap_msg}")
                        update_queue_status(item["sha256"], status="paused", last_error=cap_msg)
                        paused_reason = cap_msg
                        break

                    task_manager.set_item_stage(
                        stage="validating_context",
                        stage_label="Validating scheduling and upload context",
                        current_item=video_path.name,
                        current_sha256=item.get("sha256"),
                        current_index=idx + 1,
                        indeterminate=False,
                        generation_id=gen_id,
                    )

                    # Pre-upload reconciliation check with publish_at=None
                    rec_result, existing_vid, rec_reason = check_channel_upload_reconciliation(
                        youtube=youtube,
                        title=title,
                        description=description,
                        publish_at=None,
                        max_check=15,
                    )

                    if rec_result == ReconciliationResult.CONFIRMED_MATCH:
                        logger.warning(f"[UPLOAD NOW] Video '{title}' already uploaded (ID: {existing_vid}): {rec_reason}.")
                        record_upload(
                            file_path=video_path,
                            video_id=existing_vid,
                            title=title,
                            privacy_status=visibility,
                            category_id=category_id,
                            publish_at=None,
                            status="uploaded",
                            source="reconciliation",
                        )
                        safe_move_file(video_path, get_uploaded_dir())
                        success_count += 1
                        continue
                    elif rec_result == ReconciliationResult.UNCERTAIN:
                        logger.warning(f"[UPLOAD NOW] Ambiguous match for '{title}': {rec_reason}. Marking 'uncertain'.")
                        update_queue_status(item["sha256"], status="uncertain", last_error=rec_reason)
                        uncertain_count += 1
                        continue

                    # Outcome is DEFINITIVELY_NOT_FOUND: proceed to upload
                    update_queue_status(item["sha256"], status="uploading")

                    def _on_upload_progress(confirmed: int, total: int, phase: str) -> None:
                        task_manager.update_transfer_progress(
                            bytes_confirmed=confirmed,
                            total_bytes=total,
                            phase=phase,
                            batch_bytes_prior=batch_bytes_prior,
                            batch_total_bytes=batch_total_bytes,
                            generation_id=gen_id,
                        )

                    item_mfk: Optional[bool] = (
                        bool(req_mfk_val) if has_req_mfk
                        else (bool(item.get("made_for_kids")) if item.get("made_for_kids") is not None else None)
                    )
                    resp = perform_resumable_upload(
                        youtube=youtube,
                        video_path=video_path,
                        title=title,
                        description=description,
                        tags=tags,
                        privacy_status=visibility,
                        publish_at=None,  # Explicitly None for Upload Now!
                        category_id=category_id,
                        progress_callback=_on_upload_progress,
                        cancel_checker=task_manager.is_cancelled,
                        cancel_event=task_manager._cancel_event,
                        made_for_kids=item_mfk,
                    )
                    try:
                        settings_service.record_api_usage(
                            provider="youtube",
                            operation="videos.insert",
                            observed_requests=1,
                            estimated_units=1,
                            status="ok",
                            source_type="locally_observed",
                        )
                    except Exception:
                        pass

                    task_manager.set_item_stage(
                        stage="verifying_video_id",
                        stage_label="Verifying returned video ID",
                        current_item=video_path.name,
                        current_sha256=item.get("sha256"),
                        current_index=idx + 1,
                        indeterminate=True,
                        generation_id=gen_id,
                    )
                    video_id = resp.get("id") if isinstance(resp, dict) else None
                    if not video_id:
                        unc_msg = "Upload completed without a confirmed YouTube video ID; marking uncertain for reconciliation."
                        logger.critical(f"[UPLOAD NOW] {unc_msg} ('{video_path.name}')")
                        update_queue_status(item["sha256"], status="uncertain", last_error=unc_msg, increment_attempt=True)
                        uncertain_count += 1
                        continue

                    task_manager.set_item_stage(
                        stage="saving_upload_record",
                        stage_label="Saving upload record",
                        current_item=video_path.name,
                        current_sha256=item.get("sha256"),
                        current_index=idx + 1,
                        indeterminate=False,
                        generation_id=gen_id,
                    )
                    record_upload(
                        file_path=video_path,
                        video_id=video_id,
                        title=title,
                        privacy_status=visibility,
                        category_id=category_id,
                        publish_at=None,
                        status="uploaded",
                        source="upload_now",
                        made_for_kids=item_mfk,
                        youtube_sync_state="synced",
                    )

                    task_manager.set_item_stage(
                        stage="finalizing_file",
                        stage_label="Finalizing local file handling",
                        current_item=video_path.name,
                        current_sha256=item.get("sha256"),
                        current_index=idx + 1,
                        indeterminate=False,
                        generation_id=gen_id,
                    )
                    safe_move_file(video_path, get_uploaded_dir())
                    logger.info(f"[UPLOAD NOW] Successfully uploaded immediately: '{title}' (ID: {video_id}, Visibility: {visibility})")
                    success_count += 1

                except UploadCancelledError as cancel_err:
                    err_msg = "Upload cancelled mid-transfer; marked uncertain for reconciliation."
                    logger.warning(f"[UPLOAD NOW] {err_msg} ('{item.get('file_name')}'): {cancel_err}")
                    update_queue_status(item["sha256"], status="uncertain", last_error=err_msg)
                    uncertain_count += 1
                    break
                except HttpError as http_err:
                    err_msg = _sanitize_error_text(http_err)
                    code = getattr(http_err.resp, "status", None)
                    if code == 403 and any(k in err_msg for k in ("quotaExceeded", "dailyLimitExceeded", "uploadLimitExceeded")):
                        logger.critical("[UPLOAD NOW] YouTube upload quota exceeded. Pausing remaining uploads.")
                        paused_reason = "YouTube upload quota/daily limit exceeded."
                        update_queue_status(item["sha256"], status="paused", last_error=paused_reason)
                        break
                    elif code == 401 or "invalid_grant" in err_msg:
                        logger.critical("[UPLOAD NOW] YouTube authorization expired. Pausing remaining uploads.")
                        paused_reason = "YouTube authorization expired."
                        update_queue_status(item["sha256"], status="paused", last_error=paused_reason)
                        break
                    else:
                        logger.error(f"[UPLOAD NOW] HTTP error uploading '{item['file_name']}': {err_msg}")
                        update_queue_status(item["sha256"], status="uncertain", last_error=err_msg, increment_attempt=True)
                        uncertain_count += 1
                except Exception as upload_err:
                    err_msg = _sanitize_error_text(upload_err)
                    logger.error(f"[UPLOAD NOW] Error uploading '{item['file_name']}' (marking uncertain for reconciliation): {err_msg}")
                    update_queue_status(item["sha256"], status="uncertain", last_error=err_msg, increment_attempt=True)
                    uncertain_count += 1
                finally:
                    batch_bytes_prior += cur_file_size

            outcome = (
                "paused"
                if paused_reason
                else ("completed_uncertain" if uncertain_count > 0 else ("completed_with_failures" if fail_count > 0 else "completed_success"))
            )
            _noun_clip = "clip" if len(items) == 1 else "clips"
            _noun_vid = "video was" if len(items) == 1 else "videos were"
            _done_msg = (
                paused_reason
                or (
                    (
                        f"{success_count} of {len(items)} {_noun_clip} simulated successfully. No {_noun_vid} uploaded to YouTube."
                        if success_count > 0
                        else f"Simulation completed with 0 of {len(items)} {_noun_clip} processed."
                    )
                    if dry_run
                    else f"Upload Now completed: {success_count}/{len(items)} {_noun_clip} uploaded immediately."
                )
            )
            _done_ok = (
                (not paused_reason and uncertain_count == 0 and fail_count == 0 and (not dry_run or success_count > 0))
                or (success_count > 0 and not paused_reason)
            )
            task_manager.finish_task(
                success=_done_ok,
                message=_done_msg,
                error=paused_reason,
                stage="completed" if not paused_reason else "paused",
                generation_id=gen_id,
                succeeded=success_count,
                failed=fail_count,
                uncertain=uncertain_count,
                skipped=skipped_count,
                completion_outcome=outcome,
                failed_shas=failed_shas,
            )

        except Exception as e:
            logger.error(f"[UPLOAD NOW] Batch error: {e}")
            task_manager.finish_task(success=False, error=str(e), stage="failed", generation_id=gen_id)
        finally:
            if task_manager.get_generation_id() == gen_id and task_manager.is_running():
                task_manager.finish_task(success=False, message="Upload Now ended.", stage="failed", generation_id=gen_id)

    t = threading.Thread(target=worker, daemon=True)
    task_manager.register_worker_thread(t, generation_id=gen_id)
    t.start()
    return jsonify({
        "success": True,
        "message": f"Upload Now started for {len(items)} clip(s).",
    })


@app.route("/api/queue/upload", methods=["POST"])
def trigger_upload_batch():
    """
    Executes sequential resumable uploads for all approved clips.
    Supports Dry-Run mode and Live mode with explicit confirmation.
    """
    if task_manager.is_running():
        return jsonify({"error": "Another operation is already running."}), 409

    data = request.get_json() or {}
    default_dry_run = str(get_setting("dry_run", "true")).lower() == "true"
    dry_run = True if _is_forced_dry_run() else (bool(data["dry_run"]) if "dry_run" in data else default_dry_run)
    confirm = bool(data.get("confirm", False))

    if not dry_run and not confirm:
        return jsonify({"error": "Explicit confirmation required for live YouTube uploads."}), 400

    approved_items = list_queue(status_filter="approved")
    if not approved_items:
        return jsonify({
            "success": True,
            "nothing_to_upload": True,
            "eligible_count": 0,
            "message": "No approved clips are ready for upload.",
        })

    # Guard: Reject stale confirmation if approved clip set, effective plan, or channel changed during review
    expected_shas = data.get("expected_shas")
    if isinstance(expected_shas, list):
        current_shas = {str(i.get("sha256") or "") for i in approved_items}
        if {str(s) for s in expected_shas} != current_shas:
            return jsonify({
                "error": "Approved clips changed during review. Please review the updated clips before uploading.",
                "stale_confirmation": True,
            }), 409

    expected_plan = data.get("expected_plan")
    if isinstance(expected_plan, list):
        def _norm_plan_map(rows):
            out = {}
            for r in rows:
                s = str(r.get("sha256") or "")
                if not s:
                    continue
                mfk_r = r.get("made_for_kids")
                mfk_norm = None if mfk_r is None else bool(mfk_r)
                # Scheduled uploads always dispatch as 'private' with publishAt
                eff_vis = "private" if (r.get("publish_at") or r.get("scheduled_time")) else str(r.get("visibility") or "private").strip().lower()
                out[s] = (
                    str(r.get("title") or "").strip(),
                    mfk_norm,
                    eff_vis,
                    str(r.get("publish_at") or "").strip(),
                    str(r.get("scheduled_time") or "").strip(),
                )
            return out
        if _norm_plan_map(expected_plan) != _norm_plan_map(approved_items):
            return jsonify({
                "error": "Clip title, audience, visibility, or schedule changed during review. Please refresh before uploading.",
                "stale_confirmation": True,
            }), 409

    expected_ch_id = data.get("expected_channel_id")
    if expected_ch_id is not None:
        cur_ch = get_cached_channel_info() if "get_cached_channel_info" in globals() else None
        cur_ch_id = str((cur_ch or {}).get("channel_id") or "")
        if not dry_run and not get_oauth_status().get("authorized"):
            return jsonify({
                "error": "YouTube account is not connected. Connect YouTube in Settings before uploading.",
                "stale_confirmation": True,
            }), 400
        if cur_ch_id != str(expected_ch_id):
            return jsonify({
                "error": "Connected YouTube channel changed during review. Please review the updated account before uploading.",
                "stale_confirmation": True,
            }), 409

    if not dry_run:
        missing_mfk = [i for i in approved_items if i.get("made_for_kids") is None]
        if missing_mfk:
            names = ", ".join(i.get("file_name", "clip") for i in missing_mfk[:3])
            return jsonify({
                "error": f"Audience review required (Made for Kids: Yes or No) before live upload for: {names}.",
                "audience_review_required": True,
            }), 400

    # Guard: Ensure incomplete clips without title/metadata/schedule cannot be uploaded
    incomplete = [
        i for i in approved_items
        if not i.get("title") or i.get("title") == "(Pending Gemini Analysis)" or not i.get("scheduled_time")
    ]
    if incomplete:
        names = ", ".join(i.get("file_name", "clip") for i in incomplete)
        return jsonify({
            "error": f"Cannot upload incomplete clips ({names}): Must have generated metadata and scheduled release slots."
        }), 400

    # Guard: Enforce stale metadata review before batch upload
    stale_items = [i for i in approved_items if i.get("metadata_stale")]
    if stale_items and not bool(data.get("confirm_stale", False)):
        names = ", ".join(i.get("file_name", "clip") for i in stale_items[:3])
        return jsonify({
            "error": f"Cannot upload clip(s) with stale metadata ({names}) after creator/game changes. Regenerate or confirm (confirm_stale: true).",
            "stale_requires_confirm": True,
        }), 400

    # Authoritative Planner preflight: expired-slot block by default, optional explicit reassignment, and daily cap check
    preflight = planner_service.validate_upload_preflight_in_conn(
        approved_items,
        allow_auto_reassign=bool(data.get("allow_auto_reassign", False)),
        min_lead_minutes=15,
    )
    if not preflight.get("ok"):
        status_code = 409 if preflight.get("error_code") == "DAILY_CAP_EXCEEDED" else 400
        return jsonify(preflight), status_code
    if preflight.get("reassigned"):
        approved_items = list_queue(status_filter="approved")

    claimed = task_manager.start_task(
        "upload_batch",
        total_items=len(approved_items),
        message="Initializing upload batch...",
        stage="upload",
    )
    if not claimed:
        return jsonify({"error": "Another operation is already running."}), 409

    gen_id = task_manager.get_generation_id()

    def worker():
        try:
            youtube = None
            if not dry_run:
                youtube = get_youtube_client()
                ch = get_authorized_channel(youtube)
                logger.info(f"Authorized YouTube Channel: {ch['channel_title']} ({ch['channel_id']})")

            success_count = 0
            fail_count = 0
            uncertain_count = 0
            skipped_count = 0
            failed_shas: List[str] = []
            paused_reason: Optional[str] = None

            def _batch_item_size(it: Dict[str, Any]) -> int:
                vp = Path(it.get("file_path", ""))
                if not vp.is_file():
                    vp = get_pending_dir() / it.get("file_name", "")
                return int(vp.stat().st_size) if vp.is_file() else 0

            mock_up_spec = _get_timed_mock_upload_spec() if dry_run else None
            batch_total_bytes = (int(mock_up_spec["total_bytes"]) * len(approved_items)) if mock_up_spec else (0 if dry_run else sum(_batch_item_size(it) for it in approved_items))
            batch_bytes_prior = 0

            for idx, item in enumerate(approved_items):
                if task_manager.is_cancelled(generation_id=gen_id):
                    task_manager.finish_task(
                        success=False,
                        message=f"Upload batch cancelled by user ({success_count}/{len(approved_items)} uploaded).",
                        stage="cancelled",
                        generation_id=gen_id,
                        succeeded=success_count,
                        failed=fail_count,
                        uncertain=uncertain_count,
                        skipped=skipped_count,
                        cancelled=max(0, len(approved_items) - idx),
                        failed_shas=failed_shas,
                    )
                    return

                cur_file_size = _batch_item_size(item)
                try:
                    video_path = Path(item["file_path"])
                    if not video_path.is_file():
                        video_path = get_pending_dir() / item["file_name"]

                    task_manager.update_progress(
                        processed=idx,
                        message=f"Validating metadata ({idx+1}/{len(approved_items)}): {video_path.name}",
                        current_item=video_path.name,
                        current_sha256=item.get("sha256"),
                        current_index=idx + 1,
                        stage="validating_metadata",
                        stage_label="Validating metadata",
                        indeterminate=False,
                        succeeded=success_count,
                        failed=fail_count,
                        uncertain=uncertain_count,
                        skipped=skipped_count,
                        generation_id=gen_id,
                    )

                    # 1. Per-item file existence and accessibility check BEFORE updating status
                    if not video_path.is_file():
                        err_msg = f"Video file not found or inaccessible at '{video_path}'."
                        logger.error(f"[BATCH] {err_msg} Skipping and marking failed.")
                        update_queue_status(item["sha256"], status="failed", last_error=err_msg, increment_attempt=True)
                        fail_count += 1
                        if item.get("sha256"):
                            failed_shas.append(item["sha256"])
                        continue

                    # 2. Check file readability (not locked or corrupted)
                    try:
                        with open(video_path, "rb") as test_f:
                            _ = test_f.read(1024)
                    except (PermissionError, OSError) as read_err:
                        err_msg = f"Cannot read video file '{video_path.name}': {read_err}"
                        logger.error(f"[BATCH] {err_msg} Skipping and marking failed.")
                        update_queue_status(item["sha256"], status="failed", last_error=err_msg, increment_attempt=True)
                        fail_count += 1
                        if item.get("sha256"):
                            failed_shas.append(item["sha256"])
                        continue

                    title = item["title"] or video_path.stem
                    description = item["description"] or ""
                    tags = json.loads(item["search_tags"]) if item.get("search_tags") else []
                    publish_at_utc = item.get("publish_at")
                    scheduled_ist = item.get("scheduled_time")
                    category_id = item.get("category_id", "20")

                    # Dry-Run Simulation
                    if dry_run:
                        task_manager.set_item_stage(
                            stage="validating_context",
                            stage_label="Validating scheduling and upload context",
                            current_item=video_path.name,
                            current_sha256=item.get("sha256"),
                            current_index=idx + 1,
                            indeterminate=False,
                            message=f"[DRY-RUN] Simulating upload ({idx+1}/{len(approved_items)}): {video_path.name}",
                            generation_id=gen_id,
                        )
                        logger.info(f"[DRY-RUN] Verified status.publishAt payload for '{video_path.name}': {publish_at_utc}")
                        if mock_up_spec is not None:
                            batch_bytes_prior += _simulate_timed_mock_upload(
                                video_path=video_path,
                                batch_bytes_prior=batch_bytes_prior,
                                batch_total_bytes=batch_total_bytes,
                                gen_id=gen_id,
                                spec=mock_up_spec,
                            )
                        else:
                            time.sleep(0.5)
                        success_count += 1
                        try:
                            activity_service.record_event(
                                category="upload",
                                severity="success",
                                title=f"[Dry-Run] Simulated upload: {video_path.name}",
                                description="Verified scheduling payload and upload context in dry-run mode.",
                                session_id=task_manager.get_session_id(gen_id),
                                clip_sha256=item.get("sha256"),
                                clip_name=video_path.name,
                                outcome="success",
                                details={"dry_run": True, "publish_at": None},
                            )
                        except Exception:
                            pass
                        continue

                    task_manager.reset_transfer_metrics(generation_id=gen_id)

                    task_manager.set_item_stage(
                        stage="validating_context",
                        stage_label="Validating scheduling and upload context",
                        current_item=video_path.name,
                        current_sha256=item.get("sha256"),
                        current_index=idx + 1,
                        indeterminate=False,
                        generation_id=gen_id,
                    )

                    # Real Upload Execution
                    # Standardized bounded pre-upload reconciliation check (Never matches on title alone)
                    rec_result, existing_vid, rec_reason = check_channel_upload_reconciliation(
                        youtube=youtube,
                        title=title,
                        description=description,
                        publish_at=publish_at_utc,
                        max_check=15,
                    )

                    if rec_result == ReconciliationResult.CONFIRMED_MATCH:
                        logger.warning(
                            f"Video '{title}' confirmed already uploaded (ID: {existing_vid}) via reconciliation: {rec_reason}."
                        )
                        record_upload(
                            file_path=video_path,
                            video_id=existing_vid,
                            title=title,
                            privacy_status="private",
                            category_id=category_id,
                            publish_at=publish_at_utc,
                            status="scheduled" if publish_at_utc else "uploaded",
                            source="reconciliation",
                        )
                        safe_move_file(video_path, get_uploaded_dir())
                        success_count += 1
                        continue
                    elif rec_result == ReconciliationResult.UNCERTAIN:
                        logger.warning(
                            f"Ambiguous match found for '{title}': {rec_reason}. "
                            "Marking 'uncertain' for manual review; continuing batch."
                        )
                        update_queue_status(item["sha256"], status="uncertain", last_error=rec_reason)
                        uncertain_count += 1
                        continue

                    # Outcome is DEFINITIVELY_NOT_FOUND: proceed to upload
                    update_queue_status(item["sha256"], status="uploading")

                    def _on_batch_progress(confirmed: int, total: int, phase: str) -> None:
                        task_manager.update_transfer_progress(
                            bytes_confirmed=confirmed,
                            total_bytes=total,
                            phase=phase,
                            batch_bytes_prior=batch_bytes_prior,
                            batch_total_bytes=batch_total_bytes,
                            generation_id=gen_id,
                        )

                    item_mfk = bool(item["made_for_kids"]) if item.get("made_for_kids") is not None else None
                    # Resumable Upload
                    resp = perform_resumable_upload(
                        youtube=youtube,
                        video_path=video_path,
                        title=title,
                        description=description,
                        tags=tags,
                        privacy_status="private",
                        publish_at=publish_at_utc,
                        category_id=category_id,
                        progress_callback=_on_batch_progress,
                        cancel_checker=task_manager.is_cancelled,
                        cancel_event=task_manager._cancel_event,
                        made_for_kids=item_mfk,
                    )
                    try:
                        settings_service.record_api_usage(
                            provider="youtube",
                            operation="videos.insert",
                            observed_requests=1,
                            estimated_units=1,
                            status="ok",
                            source_type="locally_observed",
                        )
                    except Exception:
                        pass

                    task_manager.set_item_stage(
                        stage="verifying_video_id",
                        stage_label="Verifying returned video ID",
                        current_item=video_path.name,
                        current_sha256=item.get("sha256"),
                        current_index=idx + 1,
                        indeterminate=True,
                        generation_id=gen_id,
                    )
                    video_id = resp.get("id") if isinstance(resp, dict) else None
                    if not video_id:
                        unc_msg = "Upload completed without a confirmed YouTube video ID; marking uncertain for reconciliation."
                        update_queue_status(item["sha256"], status="uncertain", last_error=unc_msg, increment_attempt=True)
                        uncertain_count += 1
                        continue

                    status_dict = resp.get("status", {}) if isinstance(resp, dict) else {}
                    returned_publish_at = status_dict.get("publishAt")
                    req_dt = database.parse_utc_iso(publish_at_utc) if publish_at_utc else None
                    ret_dt = database.parse_utc_iso(returned_publish_at) if returned_publish_at else None
                    schedule_confirmed = bool(
                        req_dt is not None
                        and ret_dt is not None
                        and abs((ret_dt - req_dt).total_seconds()) < 1.0
                    )
                    if schedule_confirmed:
                        final_status = "scheduled"
                        recorded_publish_at = ret_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
                        sync_state = "synced"
                        sched_err = None
                    else:
                        final_status = "unverified"
                        recorded_publish_at = (ret_dt.strftime("%Y-%m-%dT%H:%M:%SZ") if ret_dt else publish_at_utc)
                        sync_state = "unverified"
                        if not returned_publish_at:
                            sched_err = "YouTube upload succeeded (video ID recorded) without a returned publishAt timestamp; schedule verification required."
                        else:
                            sched_err = f"YouTube returned publishAt={returned_publish_at} instead of requested {publish_at_utc}; schedule verification required."
                        logger.warning(f"[UPLOAD BATCH] {sched_err} (ID: {video_id})")

                    task_manager.set_item_stage(
                        stage="saving_upload_record",
                        stage_label="Saving upload record",
                        current_item=video_path.name,
                        current_sha256=item.get("sha256"),
                        current_index=idx + 1,
                        indeterminate=False,
                        generation_id=gen_id,
                    )
                    record_upload(
                        file_path=video_path,
                        video_id=video_id,
                        title=title,
                        privacy_status="private",
                        category_id=category_id,
                        publish_at=recorded_publish_at,
                        status=final_status,
                        source="dashboard_scheduler",
                        made_for_kids=item_mfk,
                        youtube_sync_state=sync_state,
                        last_schedule_error=sched_err,
                    )

                    task_manager.set_item_stage(
                        stage="finalizing_file",
                        stage_label="Finalizing local file handling",
                        current_item=video_path.name,
                        current_sha256=item.get("sha256"),
                        current_index=idx + 1,
                        indeterminate=False,
                        generation_id=gen_id,
                    )
                    safe_move_file(video_path, get_uploaded_dir())
                    if schedule_confirmed:
                        logger.info(f"Successfully uploaded & confirmed schedule: {title} (ID: {video_id})")
                        success_count += 1
                    else:
                        logger.warning(f"Uploaded video recorded for schedule verification: {title} (ID: {video_id})")
                        uncertain_count += 1

                except UploadCancelledError as cancel_err:
                    err_msg = "Upload cancelled mid-transfer; marked uncertain for reconciliation."
                    logger.warning(f"[UPLOAD BATCH] {err_msg} ('{item.get('file_name')}'): {cancel_err}")
                    update_queue_status(item["sha256"], status="uncertain", last_error=err_msg)
                    uncertain_count += 1
                    break
                except HttpError as http_err:
                    err_msg = _sanitize_error_text(http_err)
                    code = getattr(http_err.resp, "status", None)
                    if code == 403 and any(k in err_msg for k in ("quotaExceeded", "dailyLimitExceeded", "uploadLimitExceeded")):
                        logger.critical("YouTube upload quota exceeded. Pausing remaining uploads.")
                        paused_reason = "YouTube upload quota/daily limit exceeded."
                        update_queue_status(item["sha256"], status="paused", last_error=paused_reason)
                        break
                    elif code == 401 or "invalid_grant" in err_msg:
                        logger.critical("YouTube authorization expired. Pausing remaining uploads.")
                        paused_reason = "YouTube authorization expired."
                        update_queue_status(item["sha256"], status="paused", last_error=paused_reason)
                        break
                    else:
                        logger.error(f"HTTP error uploading {item.get('file_name')}: {err_msg}")
                        update_queue_status(item["sha256"], status="failed", last_error=err_msg, increment_attempt=True)
                        fail_count += 1
                        if item.get("sha256"):
                            failed_shas.append(item["sha256"])
                except Exception as item_err:
                    err_msg = f"Item upload failed: {_sanitize_error_text(item_err)}"
                    logger.error(f"Error processing item {item.get('file_name')}: {err_msg}")
                    update_queue_status(item["sha256"], status="uncertain", last_error=err_msg, increment_attempt=True)
                    uncertain_count += 1
                    try:
                        activity_service.record_event(
                            category="upload",
                            severity="warning",
                            title=f"Uncertain upload outcome: {item.get('file_name')}",
                            description=err_msg,
                            session_id=task_manager.get_session_id(gen_id),
                            clip_sha256=item.get("sha256"),
                            clip_name=item.get("file_name"),
                            outcome="uncertain",
                        )
                    except Exception:
                        pass
                finally:
                    batch_bytes_prior += cur_file_size

            mode_str = "Dry-run simulation" if dry_run else "Live upload"
            outcome = (
                "paused"
                if paused_reason
                else ("completed_uncertain" if uncertain_count > 0 else ("completed_with_failures" if fail_count > 0 else "completed_success"))
            )
            task_manager.finish_task(
                success=(not paused_reason and uncertain_count == 0 and fail_count == 0) or (success_count > 0 and not paused_reason),
                message=paused_reason or f"{mode_str} completed ({success_count}/{len(approved_items)} clips).",
                error=paused_reason,
                stage="completed" if not paused_reason else "paused",
                generation_id=gen_id,
                succeeded=success_count,
                failed=fail_count,
                uncertain=uncertain_count,
                skipped=skipped_count,
                completion_outcome=outcome,
                failed_shas=failed_shas,
            )

        except Exception as e:
            logger.error(f"Upload batch failed: {e}")
            task_manager.finish_task(success=False, error=str(e), generation_id=gen_id)
        finally:
            if task_manager.get_generation_id() == gen_id and task_manager.is_running():
                task_manager.finish_task(success=False, message="Upload batch ended.", stage="failed", generation_id=gen_id)

    t = threading.Thread(target=worker, daemon=True)
    task_manager.register_worker_thread(t, generation_id=gen_id)
    t.start()
    return jsonify({"success": True, "message": "Upload batch started."})


@app.route("/api/video/<sha256>", methods=["GET"])
def stream_video_preview(sha256: str):
    """
    Streams local MP4 file with HTTP 206 Partial Content (Range request) support
    so the browser video preview can seek and scrub smoothly.
    """
    import re as _re
    if not _re.fullmatch(r"[0-9a-fA-F]{16,64}", sha256 or ""):
        abort(400, description="Invalid clip identifier")
    sha256 = sha256.lower()

    # 1. Search in queue table
    isolated = _is_isolated_mode()
    item = get_queue_item(sha256)
    file_path = None
    if item:
        cand = Path(item["file_path"])
        if not (isolated and _is_production_media_path(cand)):
            file_path = cand

    # 2. Search in uploads table if not found in queue
    if not file_path or not file_path.is_file():
        conn = get_connection()
        try:
            row = conn.execute("SELECT file_path FROM uploads WHERE sha256 = ?", (sha256,)).fetchone()
            if row:
                cand = Path(row["file_path"])
                if not (isolated and _is_production_media_path(cand)):
                    file_path = cand
        finally:
            conn.close()

    # 3. Fallback: Search Pending and Uploaded folders
    if not file_path or not file_path.is_file():
        search_dirs = [
            d for d in (
                get_pending_dir(), get_uploaded_dir(), get_failed_dir(), get_rejected_dir(),
                DEFAULT_PENDING_DIR, DEFAULT_UPLOADED_DIR,
            )
            if not (isolated and _is_production_media_path(d))
        ]
        for sdir in search_dirs:
            if not sdir.is_dir():
                continue
            for f in sdir.glob("*.mp4"):
                try:
                    if _get_cached_sha256(f).lower() == sha256:
                        file_path = f
                        break
                except Exception:
                    pass
            if file_path and file_path.is_file():
                break

    if not file_path or not file_path.is_file():
        abort(404, description="Video file not found")

    return send_file(
        str(file_path),
        mimetype="video/mp4",
        conditional=True,  # Enables HTTP 206 Range headers automatically
    )


@app.route("/api/history", methods=["GET"])
def get_upload_history():
    """Returns completed, scheduled, and published uploads with optional server-side pagination and zero disk probing."""
    sync_published_state()
    limit_raw = request.args.get("limit")
    offset_raw = request.args.get("offset", "0")
    search = request.args.get("search")
    status_filter = request.args.get("status")
    privacy_filter = request.args.get("privacy")
    source_filter = request.args.get("source")
    date_range = request.args.get("date_range")
    creator_filter = request.args.get("creator")
    game_filter = request.args.get("game")
    sort = request.args.get("sort", "newest")

    has_query = any(
        v is not None and str(v).strip() != ""
        for v in (limit_raw, search, status_filter, privacy_filter, source_filter, date_range, creator_filter, game_filter)
    ) or sort != "newest" or offset_raw != "0"

    if has_query:
        try:
            limit_val = min(1000, max(1, int(limit_raw))) if limit_raw is not None else None
        except ValueError:
            limit_val = None
        try:
            offset_val = max(0, int(offset_raw))
        except ValueError:
            offset_val = 0
        page = list_uploads_paginated(
            limit=limit_val,
            offset=offset_val,
            search=search,
            status_filter=status_filter,
            privacy_filter=privacy_filter,
            source_filter=source_filter,
            date_range=date_range,
            creator_filter=creator_filter,
            game_filter=game_filter,
            sort=sort,
        )
        uploads = page["items"]
        total = page["total"]
        filtered_total = page["filtered_total"]
        filtered_duration_seconds = page.get("filtered_duration_seconds", 0.0)
        filtered_known_duration_count = page.get("filtered_known_duration_count", 0)
        counts = page["counts"]
        has_more = (offset_val + len(uploads)) < filtered_total
    else:
        uploads = list_uploads()
        total = len(uploads)
        filtered_total = total
        filtered_duration_seconds = sum(float(u.get("duration_seconds") or 0.0) for u in uploads if (u.get("duration_seconds") or 0) > 0)
        filtered_known_duration_count = sum(1 for u in uploads if (u.get("duration_seconds") or 0) > 0)
        counts = {"all": total, "published": 0, "scheduled": 0, "uploaded": 0, "failed": 0}
        for u in uploads:
            st = (u.get("status") or "uploaded").lower()
            if st == "published":
                counts["published"] += 1
            elif st == "scheduled":
                counts["scheduled"] += 1
            elif st in ("failed", "error", "uncertain"):
                counts["failed"] += 1
            elif st == "uploaded":
                counts["uploaded"] += 1
        has_more = False

    probe_count = 0
    for item in uploads:
        dur_sec = item.get("duration_seconds")
        if dur_sec is not None:
            item["duration_seconds"] = dur_sec
            item["duration_formatted"] = format_duration(dur_sec)
        elif probe_count < 10 and (len(uploads) <= 25 or limit_raw is not None):
            probe_count += 1
            dur_sec, fmt = _resolve_media_duration(item)
            item["duration_seconds"] = dur_sec
            item["duration_formatted"] = fmt
            if dur_sec is not None and item.get("id") is not None:
                try:
                    c = database.get_connection()
                    try:
                        with c:
                            c.execute(
                                "UPDATE uploads SET duration_seconds = ? WHERE id = ? AND duration_seconds IS NULL",
                                (dur_sec, item["id"]),
                            )
                    finally:
                        c.close()
                except Exception:
                    pass
        else:
            item["duration_seconds"] = None
            item["duration_formatted"] = ""

    return jsonify({
        "history": uploads,
        "total": total,
        "filtered_total": filtered_total,
        "filtered_duration_seconds": filtered_duration_seconds,
        "filtered_known_duration_count": filtered_known_duration_count,
        "filtered_duration_formatted": format_duration(filtered_duration_seconds) if filtered_known_duration_count > 0 else "",
        "counts": counts,
        "has_more": has_more,
    })


@app.route("/api/history/register", methods=["POST"])
def register_manual_clip():
    """Registers a previously manually uploaded video into SQLite."""
    data = request.get_json() or {}
    path_str = data.get("video_path")
    video_id = data.get("video_id")
    title = data.get("title")
    privacy = data.get("privacy", "public")

    if not path_str or not video_id:
        return jsonify({"error": "Both video_path and video_id are required"}), 400

    v_path = Path(path_str).resolve()
    if not v_path.is_file():
        return jsonify({"error": f"File not found: {v_path}"}), 404

    from register_clip import register_video
    try:
        record = register_video(video_path=v_path, video_id=video_id, title=title, privacy_status=privacy)
        return jsonify({"success": True, "record": record})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


_SYNC_LOCK = threading.Lock()


@app.route("/api/history/sync", methods=["POST"])
def sync_status():
    """
    Runs local stale schedule detection without blindly auto-publishing, and when
    YouTube read authorization is available (and not local_only), performs batched
    YouTube Studio reconciliation. Protected by an authoritative process-wide lock
    so Ctrl+R, Overview, Upload History, and native System Tray cannot overlap.
    """
    if not _SYNC_LOCK.acquire(blocking=False):
        return jsonify({
            "success": False,
            "already_in_progress": True,
            "error": "Synchronization is already in progress.",
        }), 409

    t0 = time.perf_counter()
    sid = None
    try:
        data = request.get_json(silent=True) or {}
        is_local_only = bool(data.get("local_only") or app.config.get("TESTING") or (os.environ.get("SHORTSUPLOADER_STRICT_ISOLATION") == "1" and _is_forced_dry_run()))
        include_historical = bool(data.get("include_historical") or data.get("reconcile_visibility"))
        try:
            sid = activity_service.start_session(
                "sync",
                ("Local Schedule Refresh" if is_local_only else "YouTube Studio Synchronization"),
                total_items=0,
            )
        except Exception:
            pass
        count = sync_published_state()
        remote_result: Optional[Dict[str, Any]] = None
        if not is_local_only:
            oauth_st = get_oauth_status()
            if oauth_st.get("authorized") and oauth_st.get("can_read"):
                try:
                    yt = get_youtube_client(interactive=False)
                    remote_result = reconcile_videos_with_youtube(
                        yt,
                        include_historical=include_historical,
                    )
                except Exception as sync_err:
                    remote_result = {"ok": False, "error": str(sync_err)}
            else:
                try:
                    activity_service.record_event(
                        category="auth",
                        severity="warning",
                        title="YouTube sync skipped (authorization unavailable)",
                        description=oauth_st.get("error") or "OAuth authorization is not configured or expired.",
                        session_id=sid,
                        outcome="warning",
                    )
                except Exception:
                    pass
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        remote_ok = bool(remote_result and remote_result.get("ok"))
        checked_cnt = int((remote_result or {}).get("checked") or 0) if remote_ok else 0
        published_cnt = len((remote_result or {}).get("published") or []) if remote_ok else 0
        drifted_cnt = len((remote_result or {}).get("drifted") or []) if remote_ok else 0
        vis_cnt = len((remote_result or {}).get("visibility_updated") or []) if remote_ok else 0
        unsched_cnt = len((remote_result or {}).get("unscheduled") or []) if remote_ok else 0
        missing_cnt = len((remote_result or {}).get("missing") or []) if remote_ok else 0
        updated_total = published_cnt + drifted_cnt + vis_cnt + unsched_cnt + missing_cnt
        if sid:
            try:
                if remote_result and not remote_ok:
                    activity_service.complete_session(
                        sid, status="failed", failed_items=1, summary=remote_result.get("error") or "Remote YouTube sync failed."
                    )
                elif remote_ok and checked_cnt > 0:
                    activity_service.complete_session(
                        sid,
                        status="completed",
                        succeeded_items=checked_cnt,
                        summary=f"Synced with YouTube Studio ({checked_cnt} checked, {updated_total} updated).",
                    )
                elif remote_ok:
                    activity_service.complete_session(
                        sid,
                        status="completed",
                        succeeded_items=0,
                        summary="Local release states refreshed (0 remote targets required check).",
                    )
                else:
                    activity_service.complete_session(
                        sid,
                        status="completed",
                        succeeded_items=0,
                        summary="Local release states refreshed (no remote YouTube call).",
                    )
            except Exception:
                pass
        payload: Dict[str, Any] = {
            "success": True,
            "updated_count": count,
            "checked_count": checked_cnt,
            "remote_synced": remote_ok,
            "remote_targets_checked": checked_cnt,
            "published_count": published_cnt,
            "drifted_count": drifted_cnt,
            "visibility_updated_count": vis_cnt,
            "unscheduled_count": unsched_cnt,
            "missing_count": missing_cnt,
            "sync_mode": "remote_youtube" if (remote_ok and checked_cnt > 0) else "local_refresh",
            "sync_duration_ms": elapsed_ms,
        }
        if remote_result:
            payload["reconciliation"] = remote_result
        return jsonify(payload)
    finally:
        _SYNC_LOCK.release()


@app.route("/api/failed", methods=["GET"])
def get_failed_clips():
    """Returns failed uploads."""
    _fdir = get_failed_dir()
    failed_files = [f.name for f in _fdir.glob("*.mp4")] if _fdir.is_dir() else []
    failed_queue = [q for q in list_queue() if q["status"] == "failed"]
    return jsonify({"failed_files": failed_files, "failed_queue": failed_queue})


@app.route("/api/failed/retry/<path:file_name>", methods=["POST"])
def retry_failed_clip(file_name: str):
    """Moves a quarantined failed file back to Pending and resets attempt count."""
    if (
        not file_name
        or file_name in (".", "..")
        or "/" in file_name
        or "\\" in file_name
        or ".." in file_name
        or Path(file_name).is_absolute()
    ):
        return jsonify({"error": "Invalid failed clip filename"}), 400

    _fdir = get_failed_dir()
    failed_root = _fdir.resolve()
    failed_file = (_fdir / file_name).resolve()
    if failed_file.parent != failed_root:
        return jsonify({"error": "Invalid failed clip path"}), 400
    if not failed_file.is_file():
        return jsonify({"error": "File not found in Failed folder"}), 404

    moved = safe_move_file(failed_file, get_pending_dir())
    file_hash = compute_sha256(moved)
    update_queue_status(file_hash, status="pending", last_error=None)
    logger.info(f"Retrying clip '{file_name}': moved back to Pending.")
    return jsonify({"success": True, "message": f"Moved '{file_name}' to Pending for retry."})


@app.route("/api/diagnostics/health-check", methods=["GET", "POST"])
def api_diagnostics_health_check():
    """Runs or returns the 6-component local Diagnostics Design A health check."""
    import diagnostics_service
    if request.method == "GET":
        return jsonify(diagnostics_service.get_last_health_check())
    res = diagnostics_service.run_health_check()
    if not res.get("ok") and res.get("already_in_progress"):
        return jsonify(res), 409
    return jsonify(res)


@app.route("/api/docs/<doc_key>", methods=["GET"])
def api_bundled_doc(doc_key: str):
    """Serves allowlisted bundled legal/support documents safely (zero path traversal)."""
    import diagnostics_service
    doc = diagnostics_service.load_bundled_doc(doc_key)
    if doc is None:
        return jsonify({"ok": False, "error": "Document not found."}), 404
    return jsonify(doc)


@app.route("/api/diagnostics/updates", methods=["GET"])
def api_diagnostics_updates():
    """Checks for updates only when DEXPORT_UPDATE_MANIFEST_URL is explicitly configured."""
    import diagnostics_service
    return jsonify(diagnostics_service.check_for_updates())


@app.route("/api/diagnostics/report", methods=["GET", "POST"])
def api_diagnostics_report():
    """Returns a strictly sanitized diagnostic preview/export report."""
    import diagnostics_service
    note = ""
    if request.method == "POST":
        body = request.get_json(silent=True) or {}
        note = str(body.get("user_note") or "")[:2000]
    return jsonify(diagnostics_service.build_sanitized_diagnostic_report(build_version=BUILD_VERSION, user_note=note))


@app.route("/api/onboarding/browse-folder", methods=["POST"])
def api_onboarding_browse_folder():
    """Open a native Windows folder picker for onboarding media workspace."""
    data = request.get_json(silent=True) or {}
    initial = str(data.get("initial") or data.get("initial_dir") or "").strip()
    result = pick_native_folder("Select DexPort Media Workspace", initial)
    status = 200 if result.get("ok") or result.get("cancelled") else 500
    return jsonify(result), status


@app.route("/api/onboarding/status", methods=["GET"])
def api_onboarding_status():
    """Returns non-secret first-run onboarding status."""
    import onboarding_service
    return jsonify(onboarding_service.get_onboarding_status())


@app.route("/api/onboarding/setup", methods=["POST"])
def api_onboarding_setup():
    """Validates and persists partial/complete public-user onboarding settings."""
    import onboarding_service
    data = request.get_json(silent=True) or {}
    ok, status, err = onboarding_service.apply_onboarding_setup(data)
    if not ok:
        return jsonify({"success": False, "error": err or "Onboarding setup failed.", "status": status}), 400
    return jsonify({"success": True, "status": status})


@app.route("/api/settings", methods=["GET"])
def get_settings():
    """Returns application configuration settings (secrets masked/excluded)."""
    include_schema = request.args.get("include_schema", "").strip() in ("1", "true", "yes")
    return jsonify(settings_service.get_all_settings(include_schema=include_schema))


@app.route("/api/settings", methods=["POST"])
def update_settings():
    """Validates and updates application settings atomically in SQLite."""
    data = request.get_json(silent=True)
    if data is None:
        data = {}
    ok, current_settings, err = settings_service.update_settings_validated(data)
    if not ok:
        return jsonify(err or {"error": "Invalid settings payload"}), 400
    if "monitor_interval_seconds" in data:
        _sync_folder_monitor_interval()
    warnings: List[str] = []
    if "max_uploads_per_day" in data:
        try:
            new_cap = int(current_settings.get("max_uploads_per_day", 10))
            today_ist = datetime.now(IST).strftime("%Y-%m-%d")
            with database.scoped_db_connection():
                conn = database.get_connection()
                day_counts: Dict[str, int] = {}
                def _ts_to_ist_date(raw_ts: str) -> Optional[str]:
                    try:
                        dt_u = datetime.fromisoformat(str(raw_ts).strip().replace("Z", "+00:00"))
                        if dt_u.tzinfo is None:
                            dt_u = dt_u.replace(tzinfo=timezone.utc)
                        return dt_u.astimezone(IST).strftime("%Y-%m-%d")
                    except Exception:
                        return None

                for r in conn.execute(
                    "SELECT publish_at, status FROM uploads WHERE status IN ('scheduled', 'uploaded', 'published', 'unverified')"
                ).fetchall():
                    ts = r["publish_at"]
                    if ts:
                        d_ist = _ts_to_ist_date(ts)
                        if d_ist and d_ist >= today_ist:
                            day_counts[d_ist] = day_counts.get(d_ist, 0) + 1
                for r in conn.execute(
                    "SELECT publish_at, scheduled_time, status FROM queue WHERE status IN ('approved', 'uploading') AND publish_at IS NOT NULL"
                ).fetchall():
                    ts = r["publish_at"] or r["scheduled_time"]
                    if ts:
                        d_ist = _ts_to_ist_date(ts)
                        if d_ist and d_ist >= today_ist:
                            day_counts[d_ist] = day_counts.get(d_ist, 0) + 1
                over_days = sorted(d for d, c in day_counts.items() if c > new_cap)
                if over_days:
                    warnings.append(
                        f"Daily limit lowered to {new_cap}; {len(over_days)} day(s) ({over_days[0]}) already have more than {new_cap} reserved releases. Existing schedules are preserved, and new reservations on those days are blocked."
                    )
        except Exception:
            pass
    return jsonify({
        "success": True,
        "message": "Settings updated.",
        "settings": current_settings,
        "warnings": warnings,
    })


@app.route("/api/settings/schema", methods=["GET"])
def get_settings_schema():
    """Returns the versioned Settings IA categories and schema manifest."""
    return jsonify(settings_service.get_schema_manifest())


@app.route("/api/settings/export", methods=["GET"])
def export_settings():
    """Exports non-sensitive portable configuration settings (excludes secrets/tokens)."""
    return jsonify(settings_service.export_settings_bundle())


@app.route("/api/settings/gemini-key/verify", methods=["POST"])
def verify_gemini_api_key():
    """Lightweight Gemini API key verification against configured primary_model (no media/generation)."""
    data = request.get_json(silent=True) or {}
    raw_key = str(data.get("api_key") or "").strip()
    if not raw_key:
        return jsonify({"success": False, "status": "missing", "error": "Enter an API key to verify."}), 400
    # Isolated/mock verification path — strictly gated to test/isolated execution
    is_isolated = any(
        os.environ.get(k) == "1"
        for k in ("SHORTSUPLOADER_TEST_MODE", "SHORTSUPLOADER_ISOLATED_TEST", "SHORTSUPLOADER_STRICT_ISOLATION")
    )
    mock_mode = os.environ.get("SHORTSUPLOADER_TEST_GEMINI_VERIFY_MOCK", "").strip().lower() if is_isolated else ""
    if mock_mode:
        mapping = {
            "valid": (200, {"success": True, "verified": True, "status": "verified", "message": "Gemini API key verified (mock)."}),
            "invalid": (401, {"success": False, "verified": False, "status": "invalid", "error": "Invalid Gemini API key."}),
            "permission_denied": (403, {"success": False, "verified": False, "status": "permission_denied", "error": "API key lacks required Gemini permissions."}),
            "model_unavailable": (404, {"success": False, "verified": False, "status": "model_unavailable", "error": "Configured Gemini model is unavailable for this key."}),
            "rate_limited": (429, {"success": False, "verified": False, "status": "rate_limited", "error": "Gemini rate limit reached. Try again later."}),
            "timeout": (504, {"success": False, "verified": False, "status": "timeout", "error": "Gemini verification timed out."}),
            "network_error": (503, {"success": False, "verified": False, "status": "network_error", "error": "Network unavailable while verifying key."}),
        }
        code, payload = mapping.get(mock_mode, mapping["invalid"])
        return jsonify(payload), code
    try:
        from google import genai
        try:
            model_name = database.get_setting("primary_model", "gemini-2.5-flash") or "gemini-2.5-flash"
        except Exception:
            model_name = "gemini-2.5-flash"
        client = genai.Client(api_key=raw_key, http_options={"timeout": 10000})
        client.models.get(model=model_name)
        return jsonify({"success": True, "verified": True, "status": "verified", "model": model_name, "message": f"Gemini API key verified for {model_name}."}), 200
    except Exception as exc:
        msg = str(exc).lower()
        if "401" in msg or "api_key_invalid" in msg or "invalid" in msg:
            return jsonify({"success": False, "verified": False, "status": "invalid", "error": "Invalid Gemini API key."}), 401
        if "403" in msg or "permission" in msg:
            return jsonify({"success": False, "verified": False, "status": "permission_denied", "error": "API key lacks required Gemini permissions."}), 403
        if "404" in msg or "not found" in msg:
            return jsonify({"success": False, "verified": False, "status": "model_unavailable", "error": "Configured Gemini model is unavailable for this key."}), 404
        if "429" in msg or "quota" in msg or "rate" in msg:
            return jsonify({"success": False, "verified": False, "status": "rate_limited", "error": "Gemini rate limit reached. Try again later."}), 429
        if "timeout" in msg or "timed out" in msg:
            return jsonify({"success": False, "verified": False, "status": "timeout", "error": "Gemini verification timed out."}), 504
        return jsonify({"success": False, "verified": False, "status": "network_error", "error": "Could not reach Gemini API."}), 503


@app.route("/api/settings/gemini-key", methods=["GET", "POST", "DELETE"])
def manage_gemini_api_key():
    """Secure non-exposing endpoint for Gemini API key status, DPAPI storage, and removal."""
    if request.method == "GET":
        return jsonify({"success": True, **settings_service.get_gemini_key_status()}), 200
    data = request.get_json(silent=True) or {}
    if request.method == "POST":
        raw_key = data.get("api_key", "")
        ok, status, err = settings_service.save_gemini_api_key(raw_key)
        if not ok:
            return jsonify({"success": False, "error": err or "Invalid Gemini API key.", **status}), 400
        try:
            activity_service.record_event(
                category="system",
                severity="info",
                title="Gemini API key updated",
                description="Saved Gemini API credential using protected local storage.",
                outcome="success",
                details={"source": status.get("source")},
            )
        except Exception:
            pass
        return jsonify({"success": True, "message": "Gemini API key saved securely.", **status}), 200
    # DELETE requires explicit confirmation
    if not data.get("confirm"):
        return jsonify({"success": False, "error": "Explicit confirm=true is required to remove Gemini API key."}), 400
    status = settings_service.remove_gemini_api_key(clear_dotenv=bool(data.get("clear_dotenv", False)))
    try:
        activity_service.record_event(
            category="system",
            severity="warning",
            title="Gemini API key removed",
            description="Removed stored Gemini API credential.",
            outcome="success",
            details={"remaining_source": status.get("source")},
        )
    except Exception:
        pass
    return jsonify({"success": True, "message": "Stored Gemini API key removed.", **status}), 200


@app.route("/api/settings/import", methods=["POST"])
def import_settings():
    """Validates and restores non-sensitive portable settings backup."""
    bundle = request.get_json(silent=True) or {}
    ok, updated, err = settings_service.import_settings_bundle(bundle)
    if not ok:
        return jsonify(err or {"error": "Invalid settings backup bundle"}), 400
    return jsonify({
        "success": True,
        "message": "Settings backup imported.",
        "settings": updated,
    })


@app.route("/api/settings/reset", methods=["POST"])
def reset_settings_category():
    """Resets resettable settings in a specific category to their defaults."""
    data = request.get_json(silent=True) or {}
    category = data.get("category", "")
    ok, updated, err = settings_service.reset_category_settings(category)
    if not ok:
        return jsonify(err or {"error": "Invalid category"}), 400
    return jsonify({
        "success": True,
        "message": f"Category '{category}' reset to defaults.",
        "settings": updated,
    })


@app.route("/api/privacy/status", methods=["GET"])
def api_privacy_status():
    """Returns non-secret LC-04/LC-05/LC-06 privacy, consent & retention status."""
    import privacy_service
    return jsonify({
        "ok": True,
        **privacy_service.get_privacy_status(),
        "data_classification": privacy_service.get_data_classification(),
    })


@app.route("/api/privacy/acknowledge", methods=["POST"])
def api_privacy_acknowledge():
    """Records informed user acknowledgment or withdrawal of Privacy Policy consent (LC-04)."""
    import privacy_service
    data = request.get_json(silent=True) or {}
    accepted = bool(data.get("accepted", True))
    status = privacy_service.acknowledge_privacy_policy(accepted=accepted)
    return jsonify({"ok": True, **status})


@app.route("/api/privacy/retention", methods=["GET", "POST"])
def api_privacy_retention():
    """Reads, updates, previews, or executes configurable local retention cleanup (LC-05)."""
    import privacy_service
    if request.method == "GET":
        return jsonify({"ok": True, "retention": privacy_service.get_retention_policy()})
    data = request.get_json(silent=True) or {}
    action = str(data.get("action") or "update").strip().lower()
    if action == "preview":
        return jsonify(privacy_service.preview_retention_purge())
    if action == "purge":
        ok, res, err = privacy_service.execute_retention_purge(confirm=bool(data.get("confirm")))
        if not ok:
            return jsonify({"ok": False, "error": err}), 400
        return jsonify(res)
    ok, pol, err = privacy_service.update_retention_policy(data)
    if not ok:
        return jsonify({"ok": False, "error": err, "retention": pol}), 400
    return jsonify({"ok": True, "retention": pol})


@app.route("/api/privacy/clear-history", methods=["POST"])
def api_privacy_clear_history():
    """Clears terminal upload history only; preserves scheduled jobs & original media (LC-06)."""
    import privacy_service
    data = request.get_json(silent=True) or {}
    ok, res, err = privacy_service.clear_eligible_history(confirm=bool(data.get("confirm")))
    if not ok:
        return jsonify({"ok": False, "error": err}), 400
    return jsonify(res)


@app.route("/api/privacy/clear-logs", methods=["POST"])
def api_privacy_clear_logs():
    """Clears local activity events and truncates uploader.log (LC-06)."""
    import privacy_service
    data = request.get_json(silent=True) or {}
    ok, res, err = privacy_service.clear_application_logs(
        confirm=bool(data.get("confirm")),
        log_file=LOG_FILE,
    )
    if not ok:
        return jsonify({"ok": False, "error": err}), 400
    return jsonify(res)


@app.route("/api/privacy/youtube-disconnect", methods=["POST"])
def api_privacy_youtube_disconnect():
    """Separates local YouTube disconnection from external revocation (LC-06, LC-17)."""
    import privacy_service
    data = request.get_json(silent=True) or {}
    ok, res, err = privacy_service.disconnect_youtube_account(
        confirm=bool(data.get("confirm")),
        revoke_remote=bool(data.get("revoke_remote", False)),
    )
    if not ok:
        return jsonify({"ok": False, "error": err}), 400
    return jsonify(res)


@app.route("/api/privacy/youtube-api-purge", methods=["POST"])
def api_privacy_youtube_api_purge():
    """Enforces YouTube API Services 30-day refresh/delete or 7-day revocation field scrub (LC-05, LC-17)."""
    import privacy_service
    data = request.get_json(silent=True) or {}
    dry_run = bool(data.get("dry_run", True))
    revoked = bool(data.get("revoked", False))
    force_immediate = bool(data.get("force_immediate", False))
    ok, res, err = privacy_service.enforce_youtube_api_retention(
        revoked=revoked,
        force_immediate=force_immediate,
        dry_run=dry_run,
        confirm=bool(data.get("confirm", False)),
    )
    if not ok:
        return jsonify({"ok": False, "error": err}), 400
    return jsonify(res)


@app.route("/api/privacy/reset", methods=["POST"])
def api_privacy_reset():
    """Full local DexPort reset preserving original video files (LC-06)."""
    import privacy_service
    data = request.get_json(silent=True) or {}
    ok, res, err = privacy_service.reset_dexport_local_state(
        confirm=bool(data.get("confirm")),
        log_file=LOG_FILE,
    )
    if not ok:
        return jsonify({"ok": False, "error": err}), 400
    return jsonify(res)


@app.route("/api/usage/summary", methods=["GET"])
def get_usage_summary_endpoint():
    """Returns locally observed and estimated API usage statistics (never fabricated)."""
    try:
        hours = int(request.args.get("hours", 24))
    except (TypeError, ValueError):
        hours = 24
    return jsonify(settings_service.get_api_usage_summary(hours=hours))


@app.route("/api/settings/startup", methods=["GET", "POST"])
def settings_startup_endpoint():
    """Reads or toggles Windows HKCU Run startup preference."""
    if request.method == "GET":
        return jsonify(settings_service.get_windows_startup_status())
    data = request.get_json(silent=True) or {}
    if "enabled" not in data:
        return jsonify({"error": "Missing 'enabled' boolean"}), 400
    ok, res = settings_service.set_windows_startup_status(bool(data["enabled"]))
    if not ok:
        return jsonify(res), 400
    return jsonify({"success": True, **res})


@app.route("/api/system/resources", methods=["GET"])
def get_system_resources_endpoint():
    """On-demand CPU and RAM resource snapshot (zero background polling)."""
    return jsonify(settings_service.get_system_resources_snapshot())


@app.route("/api/system/storage", methods=["GET"])
def get_system_storage_endpoint():
    """On-demand storage summary for authorized directories and thumbnail cache."""
    from thumbnail_service import get_thumbnail_cache_dir
    dirs = {
        "pending": get_pending_dir(),
        "uploaded": get_uploaded_dir(),
        "failed": get_failed_dir(),
        "rejected": get_rejected_dir(),
    }
    return jsonify(settings_service.get_storage_summary(dirs, get_thumbnail_cache_dir()))


def _current_media_folders() -> Dict[str, Path]:
    return {
        "pending": get_pending_dir(),
        "uploaded": get_uploaded_dir(),
        "failed": get_failed_dir(),
        "rejected": get_rejected_dir(),
    }


@app.route("/api/system/folders", methods=["GET"])
def get_system_folders_endpoint():
    """Returns current resolved media folder paths."""
    cur = _current_media_folders()
    return jsonify({
        "success": True,
        "folders": {k: str(v) for k, v in cur.items()},
    })


@app.route("/api/system/folders/preview", methods=["POST"])
def preview_system_folders_endpoint():
    """Validates target media folders and previews migration impact without moving files."""
    data = request.get_json(silent=True) or {}
    folders = data.get("folders") if isinstance(data.get("folders"), dict) else data
    ok, preview, err = settings_service.preview_media_folder_migration(folders, _current_media_folders())
    if not ok:
        return jsonify({"success": False, "error": err}), 400
    return jsonify({"success": True, **preview}), 200


@app.route("/api/system/folders/apply", methods=["POST"])
def apply_system_folders_endpoint():
    """Applies new media folders and optionally performs verified migration after explicit confirmation."""
    data = request.get_json(silent=True) or {}
    folders = data.get("folders") if isinstance(data.get("folders"), dict) else {}
    migrate = bool(data.get("migrate", False))
    confirm_migration = bool(data.get("confirm_migration", False))

    def _pause_mon() -> bool:
        try:
            st = folder_monitor.get_status()
            if st.get("running"):
                folder_monitor.stop(timeout=3.0)
                return True
        except Exception:
            pass
        return False

    def _resume_mon() -> None:
        try:
            folder_monitor.start(immediate_scan=False)
        except Exception:
            pass

    ok, res, err = settings_service.apply_media_folders_and_migrate(
        folders,
        _current_media_folders(),
        migrate=migrate,
        confirm_migration=confirm_migration,
        pause_monitoring_cb=_pause_mon,
        resume_monitoring_cb=_resume_mon,
        scan_lock=SCAN_LOCK,
    )
    if not ok:
        return jsonify({"success": False, "error": err}), 400
    try:
        activity_service.record_event(
            category="system",
            severity="warning" if res.get("partial_failure") else "info",
            title="Updated media folder configuration",
            description=f"Updated media folders (migrated {res.get('migrated_files', 0)} file(s)).",
            outcome="partial" if res.get("partial_failure") else "success",
            details={"migrated_files": res.get("migrated_files", 0), "failed_count": len(res.get("failed_files") or [])},
        )
    except Exception:
        pass
    return jsonify({"success": True, **res}), 200


@app.route("/api/system/folders/browse", methods=["POST"])
def browse_system_folder_endpoint():
    """Opens native folder dialog safely via the Qt main-thread bridge."""
    data = request.get_json(silent=True) or {}
    initial = str(data.get("initial_dir") or data.get("initial") or "").strip()
    result = pick_native_folder("Select Media Folder", initial)
    return jsonify(result), 200


@app.route("/api/system/cache/clear", methods=["POST"])
def clear_system_cache_endpoint():
    """Safely clears cached thumbnails strictly inside authorized cache roots."""
    from thumbnail_service import get_thumbnail_cache_dir
    cache_dir = get_thumbnail_cache_dir()
    ok, res = settings_service.clear_safe_cache(cache_dir, [cache_dir])
    if not ok:
        return jsonify(res), 400
    return jsonify({"success": True, **res})


@app.route("/api/system/health-check", methods=["GET"])
def get_system_health_check_endpoint():
    """On-demand local Application Health Check (no external network requests)."""
    return jsonify(
        settings_service.run_application_health_check(
            pending_dir=get_pending_dir(),
            oauth_status=get_oauth_status(verify_refresh=False),
        )
    )


@app.route("/api/logs", methods=["GET"])
def get_activity_logs():
    """Returns the last 80 sanitized lines from uploader.log."""
    if not LOG_FILE.is_file():
        return jsonify({"logs": ["No logs recorded yet."]})

    try:
        tail_bytes = 65536
        with open(LOG_FILE, "rb") as f:
            f.seek(0, os.SEEK_END)
            file_size = f.tell()
            start_pos = max(0, file_size - tail_bytes)
            f.seek(start_pos, os.SEEK_SET)
            raw_chunk = f.read().decode("utf-8", errors="replace")
        lines = raw_chunk.splitlines()
        if start_pos > 0 and len(lines) > 1:
            lines = lines[1:]
        recent = [activity_service.sanitize_text(line.strip(), max_len=1200) for line in lines[-80:]]
        return jsonify({"logs": recent})
    except Exception as e:
        return jsonify({"logs": [f"Error reading logs: {activity_service.sanitize_text(e)}"]})


@app.route("/api/activity/events", methods=["GET"])
def get_structured_activity_events():
    """Returns paginated, sanitized structured activity events."""
    return jsonify(
        activity_service.query_activity_events(
            limit=request.args.get("limit", 50, type=int),
            offset=request.args.get("offset", 0, type=int),
            category=request.args.get("category"),
            severity=request.args.get("severity"),
            session_id=request.args.get("session_id"),
            outcome=request.args.get("outcome"),
            clip_sha256=request.args.get("clip_sha256"),
            search=request.args.get("search"),
            hours=request.args.get("hours", type=int),
        )
    )


@app.route("/api/activity/sessions", methods=["GET"])
def get_structured_activity_sessions():
    """Returns paginated operation sessions for timeline grouping."""
    return jsonify(
        activity_service.query_activity_sessions(
            limit=request.args.get("limit", 30, type=int),
            offset=request.args.get("offset", 0, type=int),
            session_type=request.args.get("session_type"),
            status=request.args.get("status"),
            hours=request.args.get("hours", type=int),
        )
    )


@app.route("/api/activity/sessions/<session_id>", methods=["GET"])
def get_structured_activity_session_detail(session_id: str):
    """Returns a single operation session and its ordered child events."""
    detail = activity_service.get_session_detail(session_id)
    if not detail:
        return jsonify({"error": "Session not found"}), 404
    return jsonify(detail)


@app.route("/api/activity/pulse", methods=["GET"])
def get_structured_activity_pulse():
    """Returns real 24-hour hourly activity aggregation."""
    hours = request.args.get("hours", 24, type=int)
    return jsonify(activity_service.get_activity_pulse(hours=hours))


@app.route("/api/activity/timeline", methods=["GET"])
def get_structured_activity_timeline():
    """Returns unified, session-grouped chronological activity timeline."""
    return jsonify(
        activity_service.get_activity_timeline(
            limit=request.args.get("limit", 40, type=int),
            offset=request.args.get("offset", 0, type=int),
            view=request.args.get("view", "all"),
            category=request.args.get("category"),
            severity=request.args.get("severity"),
            outcome=request.args.get("outcome"),
            search=request.args.get("search"),
            hours=request.args.get("hours", type=int),
        )
    )


@app.route("/api/activity/export", methods=["GET"])
def export_sanitized_activity_diagnostics():
    """Returns a sanitized diagnostic snapshot (JSON, CSV, or TXT) for safe local export."""
    raw_hours = request.args.get("hours", 24, type=int)
    hours = max(1, min(8760, int(raw_hours))) if raw_hours is not None else 24
    fmt = (request.args.get("format") or "json").strip().lower()
    include_traces = bool(settings_service.get_all_settings().get("diagnostics_include_traces", False))
    pulse = activity_service.sanitize_details(activity_service.get_activity_pulse(hours=hours))
    sessions = activity_service.query_activity_sessions(limit=50, offset=0, hours=hours)
    events = activity_service.query_activity_events(limit=200, offset=0, hours=hours)
    sess_list = [activity_service.sanitize_details(s) for s in sessions.get("sessions", [])]
    evt_list = [activity_service.sanitize_details(e) for e in events.get("events", [])]
    if not include_traces:
        sess_list = [{k: v for k, v in s.items() if k != "metadata"} for s in sess_list]
        evt_list = [{k: v for k, v in e.items() if k != "details"} for e in evt_list]
    if fmt == "csv":
        import csv
        import io
        def _safe_csv_cell(val: Any) -> str:
            s = activity_service.sanitize_text(str(val or ""), max_len=500)
            s = "".join(ch for ch in s if ch >= " " or ch == " ")
            if s and s[0] in ("=", "+", "-", "@", "\t", "\r"):
                s = "'" + s
            return s
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["Timestamp (UTC)", "Category", "Severity", "Outcome", "Title", "Description"])
        for ev in evt_list:
            w.writerow([
                _safe_csv_cell(ev.get("created_at")),
                _safe_csv_cell(ev.get("category")),
                _safe_csv_cell(ev.get("severity")),
                _safe_csv_cell(ev.get("outcome")),
                _safe_csv_cell(ev.get("title")),
                _safe_csv_cell(ev.get("description")),
            ])
        resp = make_response(buf.getvalue())
        resp.headers["Content-Type"] = "text/csv; charset=utf-8"
        resp.headers["Content-Disposition"] = "attachment; filename=dexport-activity-sanitized.csv"
        return resp
    if fmt == "txt":
        lines = [
            f"DexPort Sanitized Activity Export ({datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')})",
            f"Window: last {hours} hours | Events: {len(evt_list)} | Sessions: {len(sess_list)}",
            "-" * 72,
        ]
        for ev in evt_list:
            t = activity_service.sanitize_text(str(ev.get("created_at") or ""), max_len=40)
            cat = activity_service.sanitize_text(str(ev.get("category") or ""), max_len=30)
            title = activity_service.sanitize_text(str(ev.get("title") or ""), max_len=200)
            desc = activity_service.sanitize_text(str(ev.get("description") or ""), max_len=400)
            lines.append(f"[{t}] [{cat}] {title} — {desc}")
        resp = make_response("\n".join(lines) + "\n")
        resp.headers["Content-Type"] = "text/plain; charset=utf-8"
        resp.headers["Content-Disposition"] = "attachment; filename=dexport-activity-sanitized.txt"
        return resp
    return jsonify({
        "exported_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "hours": hours,
        "include_traces": include_traces,
        "pulse": pulse,
        "sessions": sess_list,
        "events": evt_list,
    })


# =====================================================================
# YouTube OAuth Credentials Management
# =====================================================================

@app.route("/api/credentials/status", methods=["GET"])
def get_credentials_status():
    """Returns non-sensitive OAuth credential discovery and authorization status."""
    return jsonify(get_oauth_status())


@app.route("/api/credentials/import", methods=["POST"])
def import_credentials():
    """
    Safely imports client_secret.json without logging or exposing secrets.
    Accepts JSON body {"path": "..."} or {"content": "..."} or multipart file upload.
    """
    try:
        if request.is_json:
            data = request.get_json() or {}
            if "path" in data and data["path"]:
                target_path = Path(str(data["path"]).strip())
                if not target_path.is_file():
                    return jsonify({"error": f"File not found at specified path: {target_path}"}), 400
                import_client_secret(target_path)
            elif "content" in data and data["content"]:
                import_client_secret(data["content"])
            else:
                return jsonify({"error": "No file path or JSON content provided"}), 400
        elif "file" in request.files:
            file_item = request.files["file"]
            if not file_item.filename:
                return jsonify({"error": "No file selected"}), 400
            file_bytes = file_item.read()
            import_client_secret(file_bytes)
        elif "path" in request.form:
            target_path = Path(request.form["path"].strip())
            if not target_path.is_file():
                return jsonify({"error": f"File not found at specified path: {target_path}"}), 400
            import_client_secret(target_path)
        else:
            return jsonify({"error": "No credential file or path provided"}), 400

        invalidate_channel_cache()
        st = get_oauth_status()
        logger.info(f"OAuth client_secret.json successfully imported into {st.get('credentials_dir')}")
        return jsonify({
            "success": True,
            "message": "OAuth client_secret.json successfully imported and verified.",
            "oauth": st,
        })
    except ValueError as val_err:
        return jsonify({"error": str(val_err)}), 400
    except Exception as exc:
        logger.error(f"Error importing client secret: {exc}")
        return jsonify({"error": f"Failed to import client credentials: {exc}"}), 500



# =====================================================================
# Stage 11.3D.1 — Publishing Planner & Capability-Aware OAuth Endpoints
# =====================================================================

@app.route("/api/planner/data", methods=["GET"])
def get_planner_data():
    """Returns unified Planner dataset for a requested IST date range."""
    sync_published_state()
    now_ist = get_now_ist()
    default_start = (now_ist.date() - database.timedelta(days=7)).isoformat()
    default_end = (now_ist.date() + database.timedelta(days=30)).isoformat()

    start_raw = request.args.get("start_date", default_start)
    end_raw = request.args.get("end_date", default_end)
    s_date, s_err = planner_service.validate_date_ist_str(start_raw)
    if s_err:
        return jsonify(s_err), 400
    e_date, e_err = planner_service.validate_date_ist_str(end_raw)
    if e_err:
        return jsonify(e_err), 400

    payload = planner_service.get_planner_range_data(s_date, e_date)
    payload["oauth"] = get_oauth_status()
    payload["daily_cap_limits"] = {"min": 1, "max": 50, "default": 10}
    return jsonify(payload)


@app.route("/api/planner/templates", methods=["GET", "POST"])
def manage_planner_templates():
    """Lists or updates recurring schedule templates (default/weekday/weekend/dow) and per-day overrides."""
    if request.method == "GET":
        return jsonify({
            "ok": True,
            "global_cap": planner_service.get_max_uploads_per_day(),
            "templates": database.get_schedule_templates(),
            "day_overrides": list(database.get_schedule_day_overrides().values()),
            "conflicts": planner_service.detect_template_impact_conflicts(),
        })

    data = request.get_json() or {}
    if data.get("date_ist"):
        d_ist, d_err = planner_service.validate_date_ist_str(data["date_ist"])
        if d_err:
            return jsonify(d_err), 400
        mode = str(data.get("mode", "custom")).strip().lower()
        if mode not in ("custom", "disabled", "holiday"):
            return jsonify(planner_service.build_planner_error(
                "INVALID_OVERRIDE_MODE", "Override mode must be 'custom', 'disabled', or 'holiday'."
            )), 400
        cap_ovr = data.get("daily_cap_override")
        if cap_ovr is not None:
            cap_val, cap_err = planner_service.validate_daily_cap_value(cap_ovr)
            if cap_err:
                return jsonify(cap_err), 400
        else:
            cap_val = None
        slots_list: List[str] = []
        if mode == "custom":
            slots_list, slot_err = planner_service.validate_slot_list_ist(data.get("slots", []))
            if slot_err:
                return jsonify(slot_err), 400
        saved = database.upsert_schedule_day_override(
            date_ist=d_ist,
            mode=mode,
            slots_ist=slots_list,
            daily_cap_override=cap_val,
            reason=str(data.get("reason", "")).strip() or None,
        )
        return jsonify({
            "ok": True,
            "override": saved,
            "template_conflicts": planner_service.detect_template_impact_conflicts(),
        })

    scope_type = str(data.get("scope_type", "default")).strip().lower()
    if scope_type not in ("default", "weekday", "weekend", "dow"):
        return jsonify(planner_service.build_planner_error(
            "INVALID_TEMPLATE_SCOPE", "scope_type must be 'default', 'weekday', 'weekend', or 'dow'."
        )), 400

    dow = int(data.get("day_of_week", -1)) if scope_type == "dow" else -1
    if scope_type == "dow" and not (0 <= dow <= 6):
        return jsonify(planner_service.build_planner_error(
            "INVALID_DAY_OF_WEEK", "day_of_week must be 0 (Mon) through 6 (Sun) when scope_type='dow'."
        )), 400

    is_enabled = bool(data.get("is_enabled", True))
    slots_val: List[str] = []
    if is_enabled or ("slots" in data and data.get("slots")):
        slots_val, slot_err = planner_service.validate_slot_list_ist(data.get("slots", []))
        if slot_err:
            return jsonify(slot_err), 400

    cap_ovr = data.get("daily_cap_override")
    if cap_ovr is not None:
        cap_val, cap_err = planner_service.validate_daily_cap_value(cap_ovr)
        if cap_err:
            return jsonify(cap_err), 400
    else:
        cap_val = None

    saved = database.upsert_schedule_template(
        scope_type=scope_type,
        slots_ist=slots_val,
        day_of_week=dow,
        template_name=str(data.get("template_name", "")).strip() or None,
        daily_cap_override=cap_val,
        is_enabled=is_enabled,
    )
    return jsonify({
        "ok": True,
        "template": saved,
        "template_conflicts": planner_service.detect_template_impact_conflicts(),
    })


@app.route("/api/planner/templates/override/<date_ist>", methods=["DELETE"])
def delete_planner_day_override(date_ist: str):
    """Deletes a per-day schedule override."""
    d_ist, d_err = planner_service.validate_date_ist_str(date_ist)
    if d_err:
        return jsonify(d_err), 400
    deleted = database.delete_schedule_day_override(d_ist)
    return jsonify({
        "ok": True,
        "deleted": deleted,
        "template_conflicts": planner_service.detect_template_impact_conflicts(),
    })


@app.route("/api/planner/blocks", methods=["GET", "POST", "DELETE"])
def manage_planner_blocks():
    """Lists, creates, or removes blocked dates/slots."""
    if request.method == "GET":
        return jsonify({
            "ok": True,
            "blocked_slots": database.list_blocked_slots(),
            "conflicts": planner_service.detect_schedule_conflicts(),
        })

    data = request.get_json(silent=True) or {}
    if request.method == "DELETE":
        block_id = data.get("id")
        removed = database.remove_blocked_slot(
            block_id=int(block_id) if block_id is not None else None,
            block_scope=data.get("block_scope"),
            date_ist=str(data.get("date_ist", "") or ""),
            slot_time_ist=str(data.get("slot_time_ist", "") or ""),
            day_of_week=int(data.get("day_of_week", -1)) if data.get("day_of_week") is not None else -1,
        )
        return jsonify({"ok": True, "removed": removed, "conflicts": planner_service.detect_schedule_conflicts()})

    block_scope = str(data.get("block_scope", "slot")).strip().lower()
    if block_scope not in ("slot", "day", "weekday_slot"):
        return jsonify(planner_service.build_planner_error(
            "INVALID_BLOCK_SCOPE", "block_scope must be 'slot', 'day', or 'weekday_slot'."
        )), 400

    d_ist = ""
    slot_ist = ""
    dow = -1
    if block_scope in ("slot", "day"):
        d_ist, d_err = planner_service.validate_date_ist_str(data.get("date_ist"))
        if d_err:
            return jsonify(d_err), 400
    if block_scope in ("slot", "weekday_slot"):
        validated_slots, s_err = planner_service.validate_slot_list_ist([data.get("slot_time_ist")])
        if s_err:
            return jsonify(s_err), 400
        slot_ist = validated_slots[0]
    if block_scope == "weekday_slot":
        try:
            dow = int(data.get("day_of_week"))
        except (TypeError, ValueError):
            dow = -1
        if not (0 <= dow <= 6):
            return jsonify(planner_service.build_planner_error(
                "INVALID_DAY_OF_WEEK", "day_of_week (0..6) required for weekday_slot block."
            )), 400

    saved = database.add_blocked_slot(
        block_scope=block_scope,
        date_ist=d_ist,
        slot_time_ist=slot_ist,
        day_of_week=dow,
        reason=str(data.get("reason", "")).strip() or None,
    )
    return jsonify({
        "ok": True,
        "block": saved,
        "conflicts": planner_service.detect_schedule_conflicts(),
    })


@app.route("/api/planner/blocks/<int:block_id>", methods=["DELETE"])
def delete_planner_block_by_id(block_id: int):
    removed = database.remove_blocked_slot(block_id=block_id)
    if not removed:
        return jsonify(planner_service.build_planner_error("ITEM_NOT_FOUND", f"Block {block_id} not found.")), 404
    return jsonify({"ok": True, "removed": True, "conflicts": planner_service.detect_schedule_conflicts()})


@app.route("/api/planner/conflicts/check", methods=["POST"])
def check_planner_conflicts():
    """Evaluates global schedule conflicts and optional single-item target slot proposal."""
    data = request.get_json(silent=True) or {}
    conflicts = planner_service.detect_schedule_conflicts()
    proposal_error = None

    if data.get("scheduled_time"):
        dt_utc, _, p_err = planner_service.parse_slot_input_to_utc(data["scheduled_time"])
        if p_err:
            proposal_error = p_err
        else:
            conn = get_connection()
            try:
                proposal_error = planner_service.validate_target_slot_in_conn(
                    conn,
                    dt_utc,
                    exclude_queue_sha=data.get("item_id") if data.get("item_kind") == "queue" else None,
                    exclude_upload_id=int(data["item_id"]) if data.get("item_kind") == "upload" and str(data.get("item_id", "")).isdigit() else None,
                    target_id=data.get("item_id"),
                )
            finally:
                conn.close()

    return jsonify({
        "ok": proposal_error is None,
        "proposal_error": proposal_error,
        "conflicts": conflicts,
        "template_conflicts": planner_service.detect_template_impact_conflicts(),
    })


@app.route("/api/planner/smart-assign", methods=["POST"])
def smart_assign_planner():
    """Atomically smart-assigns open future slots to ready/unslotted queue clips."""
    data = request.get_json(silent=True) or {}
    pref_date = data.get("preferred_date")
    if pref_date:
        pref_date, d_err = planner_service.validate_date_ist_str(pref_date)
        if d_err:
            return jsonify(d_err), 400
    res = planner_service.atomic_smart_assign_queue_items(
        shas=data.get("sha256_list"),
        preferred_date_ist=pref_date,
        include_tentative=bool(data.get("include_tentative", True)),
        preserve_manual=bool(data.get("preserve_manual", True)),
    )
    res["conflicts"] = planner_service.detect_schedule_conflicts()
    return jsonify(res)


def _execute_planner_reschedule_item(
    kind: str,
    item_id: str,
    scheduled_time_input: Optional[str],
    *,
    allow_auto_reassign: bool = False,
) -> Tuple[Dict[str, Any], int]:
    """Shared internal handler for single and bulk Planner rescheduling."""
    kind_norm = str(kind).strip().lower()
    if kind_norm == "queue":
        if not scheduled_time_input and not allow_auto_reassign:
            return planner_service.build_planner_error(
                "INVALID_TIMESTAMP", "scheduled_time is required.", target_id=item_id
            ), 400
        res = planner_service.atomic_reserve_or_reschedule_queue_item(
            sha256=item_id,
            target_slot_input=scheduled_time_input,
            reserve_capacity=True,
            source="manual",
            allow_auto_reassign=allow_auto_reassign,
        )
        if res.get("ok"):
            return res, 200
        code = res.get("error_code")
        if code == "ITEM_NOT_FOUND":
            return res, 404
        if code in ("SLOT_OCCUPIED", "DAILY_CAP_EXCEEDED"):
            return res, 409
        return res, 400

    elif kind_norm == "upload":
        rec = database.get_upload_record(item_id)
        if not rec:
            return planner_service.build_planner_error(
                "ITEM_NOT_FOUND", f"Upload record '{item_id}' not found.", target_id=item_id
            ), 404
        if (rec.get("status") or "").lower() == "published":
            return planner_service.build_planner_error(
                "ALREADY_PUBLISHED", "Already-published live videos cannot be rescheduled.", target_id=item_id, retry_safe=False
            ), 400
        dt_utc, _, p_err = planner_service.parse_slot_input_to_utc(scheduled_time_input or "")
        if p_err:
            p_err["target_id"] = item_id
            return p_err, 400

        conn = get_connection()
        try:
            val_err = planner_service.validate_target_slot_in_conn(
                conn, dt_utc, exclude_upload_id=int(rec["id"]), target_id=str(rec["id"])
            )
        finally:
            conn.close()
        if val_err:
            code = val_err.get("error_code")
            return val_err, (409 if code in ("SLOT_OCCUPIED", "DAILY_CAP_EXCEEDED") else 400)

        ok_auth, auth_err = check_remote_schedule_capability(
            expected_channel_id=rec.get("channel_id"),
            oauth_status=get_oauth_status(),
        )
        if not ok_auth and auth_err:
            err = planner_service.build_planner_error(
                auth_err["error_code"],
                auth_err["message"],
                target_id=str(rec["id"]),
                requested_slot=database.format_utc_iso_canonical(dt_utc),
                auth_required=bool(auth_err.get("auth_required", True)),
                extra={"missing_scopes": auth_err.get("missing_scopes")},
            )
            return err, (403 if auth_err["error_code"] == "OAUTH_SCOPE_UPGRADE_REQUIRED" else 401)

        try:
            youtube = get_youtube_client(interactive=False)
        except Exception as exc:
            return planner_service.build_planner_error(
                "OAUTH_NOT_AUTHORIZED",
                str(exc),
                target_id=str(rec["id"]),
                auth_required=True,
            ), 401

        res = reschedule_uploaded_video(
            youtube,
            rec,
            database.format_utc_iso_canonical(dt_utc),
            expected_channel_id=rec.get("channel_id"),
        )
        if res.get("ok"):
            return res, 200
        code = res.get("error_code")
        if code == "OAUTH_SCOPE_UPGRADE_REQUIRED":
            return res, 403
        if code == "REMOTE_UPDATE_UNCERTAIN":
            return res, 502
        if code in ("VIDEO_NOT_FOUND",):
            return res, 404
        return res, 400

    return planner_service.build_planner_error(
        "INVALID_ITEM_KIND", f"Unknown planner item kind '{kind}'; expected 'queue' or 'upload'."
    ), 400


@app.route("/api/planner/items/<kind>/<item_id>/reschedule", methods=["POST"])
def planner_reschedule_item(kind: str, item_id: str):
    """Reschedules either a queue item (atomic SQLite) or an uploaded video (YouTube videos.update)."""
    data = request.get_json() or {}
    payload, status_code = _execute_planner_reschedule_item(
        kind=kind,
        item_id=item_id,
        scheduled_time_input=data.get("scheduled_time"),
        allow_auto_reassign=bool(data.get("allow_auto_reassign", False)),
    )
    return jsonify(payload), status_code


@app.route("/api/planner/unschedule-expired", methods=["POST"])
def planner_unschedule_expired_items():
    """Safely unschedules explicitly selected expired local queue-only items after confirmation."""
    data = request.get_json(silent=True) or {}
    if not data.get("confirm"):
        return jsonify({"error": "Explicit confirm=true is required to unschedule expired queue items."}), 400
    sha_list = data.get("sha256_list")
    if not isinstance(sha_list, list) or not [str(s or "").strip() for s in sha_list if str(s or "").strip()]:
        return jsonify({"error": "A non-empty sha256_list of selected expired queue items is required."}), 400
    res = planner_service.atomic_unschedule_expired_queue_items(sha256_list=sha_list)
    if not res.get("ok"):
        return jsonify(res), 400
    try:
        activity_service.record_event(
            category="planner",
            severity="info",
            title=f"Unscheduled {res.get('unscheduled_count', 0)} expired queue item(s)",
            description="Cleared expired local queue slot reservations while preserving clips and metadata.",
            outcome="success",
            details={"unscheduled_count": res.get("unscheduled_count", 0)},
        )
    except Exception:
        pass
    return jsonify(res), 200


@app.route("/api/planner/items/<kind>/<item_id>/unschedule", methods=["POST"])
def planner_unschedule_item(kind: str, item_id: str):
    """Removes scheduled publish time from a queue clip or uploaded private video (non-destructive)."""
    kind_norm = str(kind).strip().lower()
    if kind_norm == "queue":
        res = planner_service.atomic_unschedule_queue_item(item_id)
        if res.get("ok"):
            return jsonify(res), 200
        return jsonify(res), (404 if res.get("error_code") == "ITEM_NOT_FOUND" else 400)

    if kind_norm == "upload":
        rec = database.get_upload_record(item_id)
        if not rec:
            return jsonify(planner_service.build_planner_error(
                "ITEM_NOT_FOUND", f"Upload record '{item_id}' not found.", target_id=item_id
            )), 404
        ok_auth, auth_err = check_remote_schedule_capability(
            expected_channel_id=rec.get("channel_id"),
            oauth_status=get_oauth_status(),
        )
        if not ok_auth and auth_err:
            err = planner_service.build_planner_error(
                auth_err["error_code"],
                auth_err["message"],
                target_id=str(rec["id"]),
                auth_required=bool(auth_err.get("auth_required", True)),
                extra={"missing_scopes": auth_err.get("missing_scopes")},
            )
            return jsonify(err), (403 if auth_err["error_code"] == "OAUTH_SCOPE_UPGRADE_REQUIRED" else 401)
        try:
            youtube = get_youtube_client(interactive=False)
        except Exception as exc:
            return jsonify(planner_service.build_planner_error(
                "OAUTH_NOT_AUTHORIZED", str(exc), target_id=str(rec["id"]), auth_required=True
            )), 401
        res = unschedule_uploaded_video(youtube, rec, expected_channel_id=rec.get("channel_id"))
        if res.get("ok"):
            return jsonify(res), 200
        code = res.get("error_code")
        return jsonify(res), (403 if code == "OAUTH_SCOPE_UPGRADE_REQUIRED" else (502 if code == "REMOTE_UPDATE_UNCERTAIN" else 400))

    return jsonify(planner_service.build_planner_error(
        "INVALID_ITEM_KIND", f"Unknown planner item kind '{kind}'."
    )), 400


@app.route("/api/planner/bulk-reschedule", methods=["POST"])
def planner_bulk_reschedule():
    """Executes bulk reschedule operations with explicit per-item partial success/failure reporting."""
    data = request.get_json() or {}
    ops = data.get("operations")
    if not isinstance(ops, list) or not ops:
        return jsonify(planner_service.build_planner_error(
            "INVALID_BULK_REQUEST", "operations must be a non-empty list of {kind, id, scheduled_time}."
        )), 400

    succeeded: List[Dict[str, Any]] = []
    failed: List[Dict[str, Any]] = []
    allow_auto = bool(data.get("allow_auto_reassign", False))

    for op in ops:
        if not isinstance(op, dict):
            failed.append(planner_service.build_planner_error("INVALID_OPERATION", "Malformed operation entry."))
            continue
        k = op.get("kind", "queue")
        i_id = str(op.get("id", "")).strip()
        ts = op.get("scheduled_time")
        res, _ = _execute_planner_reschedule_item(k, i_id, ts, allow_auto_reassign=allow_auto)
        if res.get("ok"):
            succeeded.append(res)
        else:
            failed.append(res)

    status_code = 200 if not failed else (207 if succeeded else 400)
    return jsonify({
        "ok": len(failed) == 0,
        "partial_success": bool(succeeded and failed),
        "succeeded_count": len(succeeded),
        "failed_count": len(failed),
        "succeeded": succeeded,
        "failed": failed,
        "conflicts": planner_service.detect_schedule_conflicts(),
    }), status_code


@app.route("/api/planner/sync-youtube", methods=["POST"])
def planner_sync_youtube():
    """Reconciles local scheduled/unverified videos cleanly with YouTube Studio via batched videos.list."""
    data = request.get_json(silent=True) or {}
    sid = None
    try:
        sid = activity_service.start_session("sync", "Publishing Planner YouTube Sync", total_items=0)
    except Exception:
        pass
    oauth_st = get_oauth_status()
    if not oauth_st.get("configured"):
        if sid:
            try:
                activity_service.complete_session(sid, status="failed", failed_items=1, summary="OAuth client_secret.json is not configured.")
            except Exception:
                pass
        return jsonify(planner_service.build_planner_error(
            "OAUTH_NOT_CONFIGURED", "OAuth client_secret.json is not configured.", auth_required=True
        )), 401
    if not oauth_st.get("authorized") or not oauth_st.get("can_read"):
        err_txt = oauth_st.get("error") or "YouTube read authorization required to sync Studio state."
        if sid:
            try:
                activity_service.complete_session(sid, status="failed", failed_items=1, summary=err_txt)
            except Exception:
                pass
        return jsonify(planner_service.build_planner_error(
            oauth_st.get("error_code") or "OAUTH_NOT_AUTHORIZED",
            err_txt,
            auth_required=True,
        )), 401

    try:
        youtube = get_youtube_client(interactive=False)
    except Exception as exc:
        if sid:
            try:
                activity_service.complete_session(sid, status="failed", failed_items=1, summary=str(exc))
            except Exception:
                pass
        return jsonify(planner_service.build_planner_error(
            "OAUTH_NOT_AUTHORIZED", str(exc), auth_required=True
        )), 401

    res = reconcile_videos_with_youtube(
        youtube,
        video_ids=data.get("video_ids"),
    )
    if not res.get("ok"):
        if sid:
            try:
                activity_service.complete_session(sid, status="failed", failed_items=1, summary=res.get("error") or "Remote YouTube sync failed.")
            except Exception:
                pass
        return jsonify(res), 502
    if sid:
        try:
            chk = int(res.get("checked") or 0)
            activity_service.complete_session(
                sid,
                status="completed",
                succeeded_items=1,
                summary=("Checked 0 scheduled/unverified videos." if chk == 0 else f"Synced {chk} video(s) with YouTube Studio."),
            )
        except Exception:
            pass
    res["conflicts"] = planner_service.detect_schedule_conflicts()
    return jsonify(res), 200


@app.route("/api/planner/analytics", methods=["GET"])
def planner_analytics():
    """Returns Planner publishing analytics, capacity vs physical uploads, and Studio consistency stats."""
    try:
        days = max(1, min(366, int(request.args.get("days", 14))))
    except (TypeError, ValueError):
        days = 14

    base_analytics = get_publishing_analytics(days=min(days, 90))
    now_ist = get_now_ist()
    start_ist = (now_ist.date() - database.timedelta(days=days - 1)).isoformat()
    end_ist = (now_ist.date() + database.timedelta(days=14)).isoformat()

    range_data = planner_service.get_planner_range_data(start_ist, end_ist)
    today_str = now_ist.strftime("%Y-%m-%d")
    today_summary = next((d for d in range_data["days"] if d["date_ist"] == today_str), None) or planner_service.build_day_summary(
        today_str, range_data["items"], {"global_cap": range_data["global_cap"], "templates": {}, "overrides": {}, "blocks": []}
    )

    items = range_data["items"]
    uploads_only = [it for it in items if it["kind"] == "upload"]
    sync_health = {
        "total_uploads": len(uploads_only),
        "synced": sum(1 for u in uploads_only if u.get("youtube_sync_state") == "synced"),
        "published": sum(1 for u in uploads_only if u.get("status") == "published" or u.get("youtube_sync_state") == "published"),
        "stale_unverified": sum(1 for u in uploads_only if u.get("youtube_sync_state") == "stale_unverified"),
        "drifted": sum(1 for u in uploads_only if u.get("youtube_sync_state") == "drifted"),
        "missing": sum(1 for u in uploads_only if u.get("youtube_sync_state") == "missing"),
        "uncertain": sum(1 for u in items if u.get("status") == "uncertain" or u.get("youtube_sync_state") == "uncertain"),
    }

    return jsonify({
        "ok": True,
        "publishing": base_analytics,
        "today_capacity": {
            "date_ist": today_str,
            "effective_cap": today_summary["effective_cap"],
            "used_capacity": today_summary["used_capacity"],
            "remaining_capacity": today_summary["remaining_capacity"],
            "tentative_count": today_summary["tentative_count"],
            "physical_uploads_count": today_summary["physical_uploads_count"],
        },
        "sync_health": sync_health,
        "conflict_count": len(range_data["conflicts"]),
        "conflicts": range_data["conflicts"],
        "sync_meta": range_data["sync_meta"],
    })


@app.route("/api/oauth/reauthorize", methods=["POST"])
def trigger_explicit_oauth_reauth():
    """
    Explicit user-controlled YouTube OAuth re-authorization / scope upgrade.
    NEVER runs automatically in background or startup paths; requires confirm=True.
    """
    data = request.get_json(silent=True) or {}
    if not data.get("confirm"):
        return jsonify(planner_service.build_planner_error(
            "CONFIRMATION_REQUIRED",
            "Explicit user confirmation (confirm: true) is required before launching YouTube OAuth sign-in.",
            auth_required=True,
        )), 400

    oauth_st = get_oauth_status()
    if not oauth_st.get("configured"):
        return jsonify(planner_service.build_planner_error(
            "OAUTH_NOT_CONFIGURED",
            "client_secret.json is not configured. Import your Google OAuth Desktop credentials first.",
            auth_required=True,
        )), 400

    try:
        invalidate_channel_cache()
        yt = get_youtube_client(force_reauth=True, interactive=True)
        ch = get_authorized_channel(yt)
        try:
            fetch_and_cache_channel_avatar(force_refresh=True)
        except Exception:
            pass
        refreshed_status = get_oauth_status()
        cap_label = refreshed_status.get("connection_label") or (
            "Remote scheduling authorized" if refreshed_status.get("can_remote_schedule")
            else "Upload authorized" if refreshed_status.get("can_upload")
            else "Read-only connected" if refreshed_status.get("can_read")
            else "Authorization pending"
        )
        ch_label = ch.get("channel_title") or "channel"
        return jsonify({
            "ok": True,
            "success": True,
            "message": f"Authorized channel '{ch_label}' ({cap_label}).",
            "oauth": refreshed_status,
            "channel": ch,
        })
    except Exception as exc:
        logger.error(f"Explicit OAuth re-authorization failed: {exc}")
        return jsonify(planner_service.build_planner_error(
            "OAUTH_REAUTH_FAILED",
            f"OAuth authorization failed: {exc}",
            auth_required=True,
        )), 400


# =====================================================================
# Main Application Launcher
# =====================================================================

def run_server(port: int = 5000):
    """Binds exclusively to localhost (127.0.0.1)."""
    write_pid_file()
    ident = get_runtime_identity()
    logger.info(
        f"Starting DexPort Web Server on http://127.0.0.1:{port}/ "
        f"[build={ident['build_version']}, launch_id={ident['launch_id']}, pid={ident['pid']}, "
        f"exe={ident['exe_path']}, templates={ident['template_dir']}, db={ident['db_path']}]"
    )
    print(f"\n=======================================================")
    print(f"  DexPort Management Dashboard Server Active")
    print(f"  Address: http://127.0.0.1:{port}/")
    print(f"  Bound strictly to localhost for security.")
    print(f"  Process ID (PID): {os.getpid()} recorded in dashboard.pid")
    print(f"=======================================================\n")
    try:
        app.run(host="127.0.0.1", port=port, debug=False, threaded=True)
    finally:
        remove_pid_file()


if __name__ == "__main__":
    run_server(port=5000)
