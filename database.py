"""
database.py - SQLite and SHA-256 Duplicate Prevention, Persistent Queue & Status Lifecycle

Tracks uploaded videos using SHA-256 file hashes to prevent accidental duplicate
uploads to YouTube, maintains a persistent upload queue that survives restarts,
caches Gemini-generated metadata, and tracks distinct lifecycle states:
- metadata_ready: Gemini metadata generated, awaiting approval
- approved:       Approved by user, ready for upload
- uploading:      Currently undergoing resumable upload
- scheduled:      Uploaded to YouTube servers with future status.publishAt timestamp
- uploaded:       Uploaded immediately as private or unlisted without future scheduling
- published:      The publishAt timestamp has passed and video is live on YouTube
- failed:         Permanently failed after retry attempts
- paused:         API quota or authorization paused
"""

import logging
import hashlib
import json
import os
import sqlite3
import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from creators import (
    init_creators_table,
    list_creators_from_db,
    parse_creator_from_filename,
    register_or_update_creator,
)

IST = timezone(timedelta(hours=5, minutes=30), name="IST")
PROJECT_DIR = Path(__file__).resolve().parent

def _is_isolated_mode() -> bool:
    return (
        os.environ.get("SHORTSUPLOADER_ISOLATED_TEST") == "1"
        or os.environ.get("SHORTSUPLOADER_STRICT_ISOLATION") == "1"
    )


def _validate_isolated_db_path(raw: str) -> Path:
    cleaned = str(raw or "").strip()
    if not cleaned:
        raise RuntimeError("Isolated mode requires SHORTSUPLOADER_DB_PATH to be set to a safe non-production path.")
    if ".." in cleaned.replace("/", "\\").split("\\"):
        raise RuntimeError("Unsafe path traversal rejected for SHORTSUPLOADER_DB_PATH.")
    p = Path(cleaned)
    if not p.is_absolute():
        raise RuntimeError("SHORTSUPLOADER_DB_PATH must be an absolute path in isolated mode.")
    # Check symlink / reparse point in existing ancestor chain
    cur = p
    seen = set()
    while str(cur) not in seen:
        seen.add(str(cur))
        try:
            st = os.lstat(str(cur))
            if cur.is_symlink() or (getattr(st, "st_file_attributes", 0) & 0x400):
                raise RuntimeError("Unsafe symlink/junction/reparse point rejected for SHORTSUPLOADER_DB_PATH.")
        except FileNotFoundError:
            pass
        if cur.parent == cur:
            break
        cur = cur.parent
    prod_canon = os.path.normcase(os.path.normpath(os.path.realpath(r"D:\YouTube\ShortsUploader")))
    canon = os.path.normcase(os.path.normpath(os.path.realpath(str(p))))
    if canon == prod_canon or canon.startswith(prod_canon + os.sep):
        raise RuntimeError("SHORTSUPLOADER_DB_PATH must not resolve inside protected production directory.")
    return Path(os.path.realpath(str(p)))


def migrate_legacy_appdata_if_needed(target_dir: Path, legacy_dir: Optional[Path] = None) -> bool:
    """Safely copies (NEVER moves or deletes) legacy %LOCALAPPDATA%\\ShortsUploader data into DexPort.

    - Never overwrites an existing target uploads.db.
    - Leaves legacy folder untouched so frozen RC2-VIS10 remains 100% isolated and safe.
    - DPAPI-protected tokens remain decryptable because Windows DPAPI is user-scoped, not path-scoped.
    Returns True if a one-time copy migration was performed.
    """
    import shutil
    target_db = target_dir / "uploads.db"
    if target_db.exists():
        return False
    if legacy_dir is None:
        local_app_data = os.environ.get("LOCALAPPDATA")
        if not local_app_data:
            return False
        legacy_dir = Path(local_app_data) / "ShortsUploader"
    if not (legacy_dir / "uploads.db").is_file():
        return False
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(legacy_dir / "uploads.db", target_db)
        for name in ("channel_avatar.png", "window_state.ini"):
            src_f = legacy_dir / name
            dst_f = target_dir / name
            if src_f.is_file() and not dst_f.exists():
                shutil.copy2(src_f, dst_f)
        legacy_creds = legacy_dir / "credentials"
        if legacy_creds.is_dir():
            target_creds = target_dir / "credentials"
            target_creds.mkdir(parents=True, exist_ok=True)
            for item in legacy_creds.iterdir():
                if item.is_file():
                    dst_item = target_creds / item.name
                    if not dst_item.exists():
                        shutil.copy2(item, dst_item)
        (target_dir / ".migrated_from_shortsuploader").write_text(
            f"copied_at={datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}\n",
            encoding="utf-8",
        )
        return True
    except Exception:
        return False


def get_default_db_path() -> Path:
    isolated = _is_isolated_mode()
    env_db = os.environ.get("SHORTSUPLOADER_DB_PATH", "").strip()
    if env_db:
        p = _validate_isolated_db_path(env_db) if isolated else Path(env_db)
        p.parent.mkdir(parents=True, exist_ok=True)
        return p
    if isolated:
        raise RuntimeError(
            "Isolated mode requires SHORTSUPLOADER_DB_PATH to be set; refusing to fall back to production database."
        )
    if getattr(sys, "frozen", False):
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            data_dir = Path(local_app_data) / "DexPort"
        else:
            data_dir = Path.home() / ".dexport"
        data_dir.mkdir(parents=True, exist_ok=True)
        migrate_legacy_appdata_if_needed(data_dir)
        return data_dir / "uploads.db"
    return PROJECT_DIR / "uploads.db"

try:
    DEFAULT_DB_PATH = get_default_db_path()
except RuntimeError:
    DEFAULT_DB_PATH = None  # type: ignore[assignment]


def parse_utc_iso(utc_str: Optional[str]) -> Optional[datetime]:
    """Parses a UTC ISO 8601 string (e.g. from YouTube publishAt) to datetime in UTC."""
    if not utc_str:
        return None
    cleaned = utc_str.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(cleaned)
    except Exception:
        return None


def compute_sha256(file_path: Path, chunk_size: int = 1024 * 1024) -> str:
    """Computes the SHA-256 hex digest of a file in chunks."""
    if not file_path.is_file():
        raise FileNotFoundError(f"File not found: {file_path}")

    hasher = hashlib.sha256()
    with open(file_path, "rb") as f:
        while chunk := f.read(chunk_size):
            hasher.update(chunk)
    return hasher.hexdigest()


import contextlib
import threading

_INIT_LOCK = threading.Lock()
_INITIALIZED_DB_PATHS: set[str] = set()
_SCOPED_LOCAL = threading.local()


class _ScopedConnectionProxy:
    """Delegates all sqlite3.Connection operations while deferring close() to the enclosing scope."""

    def __init__(self, real_conn: sqlite3.Connection):
        self._real_conn = real_conn

    def close(self):
        # Deferred to scope exit
        pass

    def __enter__(self):
        self._real_conn.__enter__()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        return self._real_conn.__exit__(exc_type, exc_val, exc_tb)

    def __getattr__(self, name):
        return getattr(self._real_conn, name)


@contextlib.contextmanager
def scoped_db_connection(db_path: Optional[Path] = None):
    """Reuse a single SQLite connection per thread within this scope and close it deterministically."""
    stack = getattr(_SCOPED_LOCAL, "stack", None)
    if stack is None:
        stack = []
        _SCOPED_LOCAL.stack = stack

    target_key = os.path.normcase(os.path.abspath(str(Path(db_path or DEFAULT_DB_PATH))))
    # If already inside a scope for the same DB path, nest without opening a second connection
    for existing_key, _ in stack:
        if existing_key == target_key:
            yield
            return

    entry = [target_key, None]
    stack.append(entry)
    try:
        yield
    except Exception:
        if entry[1] is not None:
            try:
                entry[1].rollback()
            except Exception as _dbg_exc:
                logging.getLogger("ShortsUploader").debug("database.py:%d ignored %s", 223, type(_dbg_exc).__name__)
        raise
    finally:
        stack.pop()
        if entry[1] is not None:
            try:
                entry[1].close()
            except Exception as _dbg_exc:
                logging.getLogger("ShortsUploader").debug("database.py:%d ignored %s", 231, type(_dbg_exc).__name__)


def get_connection(db_path: Optional[Path] = None, timeout: float = 30.0, readonly: bool = False) -> sqlite3.Connection:
    """Creates or reuses a scoped connection to SQLite with one-time WAL/schema initialization."""
    path = Path(db_path or DEFAULT_DB_PATH)
    import test_isolation
    test_isolation.assert_not_production_db(path, context="database.get_connection")
    if readonly:
        uri = f"{path.resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=timeout)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 30000;")
        return conn

    norm_key = os.path.normcase(os.path.abspath(str(path)))
    stack = getattr(_SCOPED_LOCAL, "stack", None)
    if stack:
        for entry in reversed(stack):
            if entry[0] == norm_key:
                if entry[1] is not None:
                    return _ScopedConnectionProxy(entry[1])
                break

    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(path), timeout=timeout)
        conn.execute("SELECT 1;")
    except sqlite3.OperationalError as op_err:
        if "unable to open database file" in str(op_err) and path.is_file():
            uri = f"{path.resolve().as_uri()}?immutable=1"
            conn = sqlite3.connect(uri, uri=True, timeout=timeout)
            conn.row_factory = sqlite3.Row
            return conn
        raise

    conn.row_factory = sqlite3.Row
    with _INIT_LOCK:
        already_init = norm_key in _INITIALIZED_DB_PATHS

    try:
        if not already_init:
            conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA busy_timeout = 30000;")
        conn.execute("PRAGMA synchronous = NORMAL;")
    except sqlite3.OperationalError:
        pass

    if not already_init:
        try:
            init_db(conn)
            with _INIT_LOCK:
                _INITIALIZED_DB_PATHS.add(norm_key)
        except sqlite3.OperationalError:
            pass

    if stack:
        for entry in reversed(stack):
            if entry[0] == norm_key and entry[1] is None:
                entry[1] = conn
                return _ScopedConnectionProxy(conn)
    return conn


def backup_database(dest_path: Path, src_path: Optional[Path] = None) -> None:
    """
    Creates a consistent, atomic SQLite online backup using the SQLite backup API.
    Safe to execute even with active concurrent writers and WAL mode.
    """
    src = src_path or DEFAULT_DB_PATH
    import test_isolation
    test_isolation.assert_not_production_db(src, context="database.backup_database(src)")
    test_isolation.assert_not_production_db(dest_path, context="database.backup_database(dest)")
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    conn_src = sqlite3.connect(str(src), timeout=30.0)
    conn_dest = sqlite3.connect(str(dest_path), timeout=30.0)
    try:
        conn_src.backup(conn_dest)
    finally:
        conn_dest.close()
        conn_src.close()


def recover_stuck_uploading_records(db_path: Optional[Path] = None) -> List[Dict[str, Any]]:
    """
    Recovers records left in 'uploading' state due to an application crash or system restart.
    Transitions them to 'uncertain' state to prevent blind duplicate uploads and require reconciliation/review.
    Returns the list of transitioned items.
    """
    conn = get_connection(db_path)
    now_str = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")
    try:
        with conn:
            cursor = conn.execute("SELECT * FROM queue WHERE status = 'uploading'")
            stuck_items = [dict(row) for row in cursor.fetchall()]
            if stuck_items:
                conn.execute(
                    """
                    UPDATE queue
                    SET status = 'uncertain',
                        last_error = 'Upload interrupted by application crash or restart. Outcome uncertain; reconciliation required.',
                        updated_at = ?
                    WHERE status = 'uploading'
                    """,
                    (now_str,),
                )
        return stuck_items
    finally:
        conn.close()


def init_db(conn: sqlite3.Connection) -> None:
    """Initializes and migrates the database schema."""
    with conn:
        # Table 1: Completed or registered uploads
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS uploads (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                sha256 TEXT UNIQUE NOT NULL,
                file_name TEXT NOT NULL,
                file_path TEXT NOT NULL,
                video_id TEXT NOT NULL,
                title TEXT,
                privacy_status TEXT DEFAULT 'private',
                category_id TEXT DEFAULT '20',
                uploaded_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                publish_at TEXT,
                status TEXT DEFAULT 'uploaded',
                source TEXT DEFAULT 'automated',
                made_for_kids INTEGER DEFAULT NULL
            );
            """
        )
        # Safely migrate older columns if needed before creating indexes on them
        for col, table, col_def in [
            ("publish_at", "uploads", "TEXT"),
            ("status", "uploads", "TEXT DEFAULT 'uploaded'"),
            ("publish_at", "queue", "TEXT"),
            ("creator", "queue", "TEXT"),
            ("creator_source", "queue", "TEXT DEFAULT 'unknown'"),
            ("game", "queue", "TEXT"),
            ("game_source", "queue", "TEXT DEFAULT 'unknown'"),
            ("metadata_stale", "queue", "INTEGER DEFAULT 0"),
            ("metadata_manual", "queue", "INTEGER DEFAULT 0"),
            ("metadata_base_creator", "queue", "TEXT"),
            ("metadata_base_game", "queue", "TEXT"),
            ("duration_seconds", "uploads", "REAL"),
            ("duration_seconds", "queue", "REAL"),
            ("made_for_kids", "uploads", "INTEGER DEFAULT NULL"),
            ("made_for_kids", "queue", "INTEGER DEFAULT NULL"),
        ]:
            try:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {col_def}")
            except sqlite3.OperationalError:
                pass

        conn.execute("CREATE INDEX IF NOT EXISTS idx_uploads_sha256 ON uploads(sha256);")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_uploads_video_id ON uploads(video_id);")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_uploads_status ON uploads(status);")

        # Table 2: Persistent queue, Gemini metadata cache, and scheduling lifecycle
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS queue (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                sha256 TEXT UNIQUE NOT NULL,
                file_name TEXT NOT NULL,
                file_path TEXT NOT NULL,
                title TEXT,
                description TEXT,
                hashtags TEXT,
                search_tags TEXT,
                category_id TEXT DEFAULT '20',
                visibility TEXT DEFAULT 'private',
                status TEXT DEFAULT 'pending',
                scheduled_time TEXT,
                publish_at TEXT,
                creator TEXT,
                creator_source TEXT DEFAULT 'unknown',
                game TEXT,
                game_source TEXT DEFAULT 'unknown',
                metadata_stale INTEGER DEFAULT 0,
                metadata_manual INTEGER DEFAULT 0,
                attempts INTEGER DEFAULT 0,
                max_attempts INTEGER DEFAULT 3,
                last_error TEXT,
                video_id TEXT,
                made_for_kids INTEGER DEFAULT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_queue_sha256 ON queue(sha256);")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_queue_status ON queue(status);")

        # Table 3: Application settings
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS known_games (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT UNIQUE NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            """
        )
        conn.execute(
            "INSERT OR IGNORE INTO settings (key, value) VALUES ('config_schema_version', '1')"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS api_usage_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                provider TEXT NOT NULL,
                operation TEXT NOT NULL,
                model TEXT,
                observed_requests INTEGER NOT NULL DEFAULT 1,
                estimated_units INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'ok',
                source_type TEXT NOT NULL DEFAULT 'locally_observed'
            );
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_api_usage_created_provider ON api_usage_events(created_at DESC, provider)"
        )

        # Table 4: Context-aware Gemini metadata cache
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS metadata_cache (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                cache_key TEXT UNIQUE NOT NULL,
                sha256 TEXT NOT NULL,
                creator TEXT,
                game TEXT,
                prompt_version TEXT NOT NULL,
                model TEXT NOT NULL,
                metadata_json TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_metadata_cache_key ON metadata_cache(cache_key);")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_metadata_cache_sha256 ON metadata_cache(sha256);")

        # Table 5: Configurable Creator Registry
        init_creators_table(conn)

        # Table 6: Rejected Clips Audit & History
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS rejected_clips (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                sha256 TEXT NOT NULL,
                file_name TEXT NOT NULL,
                original_path TEXT NOT NULL,
                rejected_path TEXT NOT NULL,
                creator TEXT,
                game TEXT,
                title TEXT,
                description TEXT,
                hashtags TEXT,
                search_tags TEXT,
                rejection_reason TEXT,
                rejected_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_rejected_clips_sha ON rejected_clips(sha256);")
        ensure_planner_schema(conn)
        ensure_activity_schema(conn)


def check_duplicate(
    file_path: Path,
    db_path: Optional[Path] = None,
    file_hash: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Checks if the video SHA-256 already exists in the uploads table."""
    file_hash = file_hash or compute_sha256(file_path)
    conn = get_connection(db_path)
    try:
        cursor = conn.execute("SELECT * FROM uploads WHERE sha256 = ?", (file_hash,))
        row = cursor.fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def _extract_duration_safe(file_path: Optional[Path]) -> Optional[float]:
    """Extracts MP4 duration once without raising if file is missing or unreadable."""
    if not file_path:
        return None
    try:
        p = Path(file_path)
        if not p.is_file():
            return None
        from media_metadata import get_video_duration_info
        dur_s, _ = get_video_duration_info(p)
        return dur_s
    except Exception:
        return None


def record_upload(
    file_path: Path,
    video_id: str,
    title: str = "",
    privacy_status: str = "private",
    category_id: str = "20",
    publish_at: Optional[str] = None,
    status: str = "uploaded",
    source: str = "automated",
    db_path: Optional[Path] = None,
    file_hash: Optional[str] = None,
    duration_seconds: Optional[float] = None,
    made_for_kids: Optional[bool] = None,
    youtube_sync_state: Optional[str] = None,
    last_schedule_error: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Records a completed upload in the SQLite database and distinguishes
    'uploaded', 'scheduled', and 'published' states.
    """
    file_hash = file_hash or compute_sha256(file_path)
    conn = get_connection(db_path)
    now_str = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")

    # If publish_at is provided, default state is 'scheduled'
    final_status = status
    if publish_at and status == "uploaded":
        final_status = "scheduled"

    try:
        with conn:
            made_for_kids_val: Optional[int] = (1 if made_for_kids else 0) if made_for_kids is not None else None
            if duration_seconds is None or made_for_kids_val is None:
                try:
                    q_row = conn.execute(
                        "SELECT duration_seconds, made_for_kids FROM queue WHERE sha256 = ?",
                        (file_hash,),
                    ).fetchone()
                    if q_row:
                        if duration_seconds is None and q_row["duration_seconds"] is not None:
                            duration_seconds = q_row["duration_seconds"]
                        if made_for_kids_val is None and q_row["made_for_kids"] is not None:
                            made_for_kids_val = int(q_row["made_for_kids"])
                except sqlite3.OperationalError:
                    pass
            if duration_seconds is None:
                duration_seconds = _extract_duration_safe(file_path)

            sync_state_val = (youtube_sync_state or ("unverified" if publish_at else "synced")).strip()
            conn.execute(
                """
                INSERT INTO uploads (sha256, file_name, file_path, video_id, title, privacy_status, category_id, uploaded_at, publish_at, status, source, duration_seconds, made_for_kids, youtube_sync_state, last_schedule_error)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(sha256) DO UPDATE SET
                    video_id=excluded.video_id,
                    title=excluded.title,
                    privacy_status=excluded.privacy_status,
                    category_id=excluded.category_id,
                    uploaded_at=excluded.uploaded_at,
                    publish_at=excluded.publish_at,
                    status=excluded.status,
                    source=excluded.source,
                    duration_seconds=COALESCE(excluded.duration_seconds, uploads.duration_seconds),
                    made_for_kids=COALESCE(excluded.made_for_kids, uploads.made_for_kids),
                    youtube_sync_state=excluded.youtube_sync_state,
                    last_schedule_error=excluded.last_schedule_error;
                """,
                (
                    file_hash,
                    file_path.name,
                    str(file_path.resolve()),
                    video_id,
                    title,
                    privacy_status,
                    category_id,
                    now_str,
                    publish_at,
                    final_status,
                    source,
                    duration_seconds,
                    made_for_kids_val,
                    sync_state_val,
                    last_schedule_error,
                ),
            )
            # Remove from active queue once recorded in uploads
            conn.execute("DELETE FROM queue WHERE sha256 = ?", (file_hash,))

        return {
            "sha256": file_hash,
            "file_name": file_path.name,
            "video_id": video_id,
            "title": title,
            "privacy_status": privacy_status,
            "category_id": category_id,
            "uploaded_at": now_str,
            "publish_at": publish_at,
            "status": final_status,
            "source": source,
            "duration_seconds": duration_seconds,
            "made_for_kids": (bool(made_for_kids_val) if made_for_kids_val is not None else None),
        }
    finally:
        conn.close()


def get_uploads_status_snapshot(db_path: Optional[Path] = None) -> Tuple[Dict[str, int], List[Dict[str, Any]]]:
    """
    Returns (status_counts, scheduled_rows) in a single SQLite read snapshot
    without loading all non-scheduled upload rows. Includes legacy schema fallback.
    """
    conn = get_connection(db_path)
    try:
        conn.execute("BEGIN")
        counts: Dict[str, int] = {}
        try:
            for row in conn.execute(
                "SELECT COALESCE(NULLIF(status, ''), 'uploaded') AS st, COUNT(*) AS cnt FROM uploads GROUP BY st"
            ).fetchall():
                counts[str(row["st"])] = int(row["cnt"] or 0)
        except sqlite3.OperationalError:
            # Legacy schema without status column
            total = conn.execute("SELECT COUNT(*) FROM uploads").fetchone()[0]
            counts["uploaded"] = int(total or 0)

        try:
            cursor = conn.execute(
                """
                SELECT
                    u.id, u.file_name, u.video_id, u.title, u.privacy_status, u.category_id,
                    u.source, u.uploaded_at, u.publish_at, u.status, u.sha256,
                    u.youtube_publish_at, u.youtube_sync_state, u.youtube_last_synced_at,
                    u.last_schedule_error, u.channel_id, u.duration_seconds, u.made_for_kids,
                    q.creator AS creator, q.game AS game, q.description AS description, q.hashtags AS tags
                FROM uploads u
                LEFT JOIN queue q ON q.sha256 = u.sha256 AND u.sha256 IS NOT NULL AND u.sha256 != ''
                WHERE u.status = 'scheduled'
                ORDER BY u.id DESC
                """
            )
            scheduled_rows = [dict(row) for row in cursor.fetchall()]
        except sqlite3.OperationalError:
            try:
                cursor = conn.execute(
                    """
                    SELECT id, file_name, video_id, title, privacy_status, category_id, source, uploaded_at, publish_at, status, sha256, duration_seconds
                    FROM uploads WHERE status = 'scheduled' ORDER BY id DESC
                    """
                )
                scheduled_rows = [dict(row) for row in cursor.fetchall()]
            except sqlite3.OperationalError:
                scheduled_rows = []
        conn.commit()
        return counts, scheduled_rows
    finally:
        conn.close()


def list_uploads(db_path: Optional[Path] = None) -> List[Dict[str, Any]]:
    """Returns a list of all recorded uploads enriched with sync state and queue metadata when available."""
    conn = get_connection(db_path)
    try:
        try:
            cursor = conn.execute(
                """
                SELECT
                    u.id, u.file_name, u.video_id, u.title, u.privacy_status, u.category_id,
                    u.source, u.uploaded_at, u.publish_at, u.status, u.sha256,
                    u.youtube_publish_at, u.youtube_sync_state, u.youtube_last_synced_at,
                    u.last_schedule_error, u.channel_id, u.duration_seconds, u.made_for_kids,
                    q.creator AS creator, q.game AS game, q.description AS description, q.hashtags AS tags
                FROM uploads u
                LEFT JOIN queue q ON q.sha256 = u.sha256 AND u.sha256 IS NOT NULL AND u.sha256 != ''
                ORDER BY u.id DESC
                """
            )
        except sqlite3.OperationalError:
            cursor = conn.execute(
                """
                SELECT id, file_name, video_id, title, privacy_status, category_id, source, uploaded_at, publish_at, status, sha256, duration_seconds
                FROM uploads ORDER BY id DESC
                """
            )
        return [dict(row) for row in cursor.fetchall()]
    finally:
        conn.close()


def list_uploads_paginated(
    limit: Optional[int] = None,
    offset: int = 0,
    search: Optional[str] = None,
    status_filter: Optional[str] = None,
    privacy_filter: Optional[str] = None,
    source_filter: Optional[str] = None,
    date_range: Optional[str] = None,
    creator_filter: Optional[str] = None,
    game_filter: Optional[str] = None,
    sort: str = "newest",
    db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Server-side paginated + full-dataset filtered upload history query.
    Returns {items, total, filtered_total, counts}.
    """
    conn = get_connection(db_path)
    try:
        count_rows = conn.execute(
            "SELECT LOWER(COALESCE(status, 'uploaded')) AS st, COUNT(*) AS cnt FROM uploads GROUP BY st"
        ).fetchall()
        counts = {"all": 0, "published": 0, "scheduled": 0, "uploaded": 0, "failed": 0}
        for r in count_rows:
            st = r["st"]
            c = int(r["cnt"])
            counts["all"] += c
            if st == "published":
                counts["published"] += c
            elif st == "scheduled":
                counts["scheduled"] += c
            elif st in ("failed", "error", "uncertain"):
                counts["failed"] += c
            elif st == "uploaded":
                counts["uploaded"] += c

        where_clauses: List[str] = []
        params: List[Any] = []

        if status_filter and status_filter.lower() != "all":
            sf = status_filter.lower()
            if sf == "failed":
                where_clauses.append("LOWER(COALESCE(u.status, 'uploaded')) IN ('failed', 'error', 'uncertain')")
            else:
                where_clauses.append("LOWER(COALESCE(u.status, 'uploaded')) = ?")
                params.append(sf)

        if privacy_filter and privacy_filter.lower() != "all":
            where_clauses.append("LOWER(COALESCE(u.privacy_status, 'private')) = ?")
            params.append(privacy_filter.lower())

        if source_filter and source_filter.lower() != "all":
            src_f = source_filter.lower()
            if src_f in ("queue", "auto"):
                where_clauses.append("LOWER(COALESCE(u.source, 'queue')) IN ('queue', 'auto', 'automated')")
            else:
                where_clauses.append("LOWER(COALESCE(u.source, 'queue')) = ?")
                params.append(src_f)

        if date_range and date_range.lower() in ("today", "7d", "30d"):
            now_ist = datetime.now(IST)
            if date_range.lower() == "today":
                cutoff = now_ist.strftime("%Y-%m-%d")
                where_clauses.append("substr(COALESCE(u.uploaded_at, ''), 1, 10) >= ?")
                params.append(cutoff)
            elif date_range.lower() == "7d":
                cutoff = (now_ist - timedelta(days=7)).strftime("%Y-%m-%d")
                where_clauses.append("substr(COALESCE(u.uploaded_at, ''), 1, 10) >= ?")
                params.append(cutoff)
            elif date_range.lower() == "30d":
                cutoff = (now_ist - timedelta(days=30)).strftime("%Y-%m-%d")
                where_clauses.append("substr(COALESCE(u.uploaded_at, ''), 1, 10) >= ?")
                params.append(cutoff)

        if creator_filter and creator_filter.lower() != "all":
            where_clauses.append("LOWER(COALESCE(q.creator, '')) = ?")
            params.append(creator_filter.strip().lower())

        if game_filter and game_filter.lower() != "all":
            where_clauses.append("LOWER(COALESCE(q.game, '')) = ?")
            params.append(game_filter.strip().lower())

        if search and search.strip():
            like_term = f"%{search.strip().lower()}%"
            where_clauses.append(
                "(LOWER(COALESCE(u.title, '')) LIKE ? OR LOWER(COALESCE(u.file_name, '')) LIKE ? "
                "OR LOWER(COALESCE(u.video_id, '')) LIKE ? OR LOWER(COALESCE(q.creator, '')) LIKE ? "
                "OR LOWER(COALESCE(q.game, '')) LIKE ?)"
            )
            params.extend([like_term, like_term, like_term, like_term, like_term])

        where_sql = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""
        if sort == "oldest":
            order_sql = "u.id ASC"
        elif sort == "title":
            order_sql = "LOWER(COALESCE(u.title, u.file_name, '')) ASC, u.id DESC"
        elif sort == "publishing_date":
            order_sql = "COALESCE(u.publish_at, u.uploaded_at, '') DESC, u.id DESC"
        elif sort == "status":
            order_sql = "LOWER(COALESCE(u.status, '')) ASC, u.id DESC"
        else:
            order_sql = "u.id DESC"

        agg_row = conn.execute(
            f"""
            SELECT COUNT(*) AS cnt,
                   COALESCE(SUM(CASE WHEN u.duration_seconds IS NOT NULL AND u.duration_seconds > 0 THEN u.duration_seconds ELSE 0 END), 0) AS total_dur_sec,
                   SUM(CASE WHEN u.duration_seconds IS NOT NULL AND u.duration_seconds > 0 THEN 1 ELSE 0 END) AS known_dur_cnt
            FROM uploads u
            LEFT JOIN queue q ON q.sha256 = u.sha256 AND u.sha256 IS NOT NULL AND u.sha256 != ''
            {where_sql}
            """,
            params,
        ).fetchone()
        filtered_total = agg_row["cnt"]
        filtered_duration_seconds = float(agg_row["total_dur_sec"] or 0.0)
        filtered_known_duration_count = int(agg_row["known_dur_cnt"] or 0)

        limit_sql = ""
        query_params = list(params)
        if limit is not None:
            limit_sql = "LIMIT ? OFFSET ?"
            query_params.extend([max(1, int(limit)), max(0, int(offset))])

        cursor = conn.execute(
            f"""
            SELECT
                u.id, u.file_name, u.video_id, u.title, u.privacy_status, u.category_id,
                u.source, u.uploaded_at, u.publish_at, u.status, u.sha256,
                u.youtube_publish_at, u.youtube_sync_state, u.youtube_last_synced_at,
                u.last_schedule_error, u.channel_id, u.duration_seconds,
                q.creator AS creator, q.game AS game, q.description AS description, q.hashtags AS tags
            FROM uploads u
            LEFT JOIN queue q ON q.sha256 = u.sha256 AND u.sha256 IS NOT NULL AND u.sha256 != ''
            {where_sql}
            ORDER BY {order_sql}
            {limit_sql}
            """,
            query_params,
        )
        return {
            "items": [dict(r) for r in cursor.fetchall()],
            "total": counts["all"],
            "filtered_total": int(filtered_total),
            "filtered_duration_seconds": filtered_duration_seconds,
            "filtered_known_duration_count": filtered_known_duration_count,
            "counts": counts,
        }
    finally:
        conn.close()


# =====================================================================
# Persistent Queue & Metadata Cache Functions
# =====================================================================

def enqueue_clip(
    file_path: Path,
    visibility: str = "private",
    category_id: str = "20",
    creator: Optional[str] = None,
    creator_source: Optional[str] = None,
    game: Optional[str] = None,
    db_path: Optional[Path] = None,
    file_hash: Optional[str] = None,
    duration_seconds: Optional[float] = None,
) -> Dict[str, Any]:
    """Adds a clip to the persistent queue if not already enqueued or uploaded."""
    file_hash = file_hash or compute_sha256(file_path)
    conn = get_connection(db_path)
    now_str = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")

    try:
        with conn:
            cursor = conn.execute("SELECT * FROM queue WHERE sha256 = ?", (file_hash,))
            existing = cursor.fetchone()
            if existing:
                return dict(existing)

            if duration_seconds is None:
                duration_seconds = _extract_duration_safe(file_path)

            # Auto-parse creator from filename if not explicitly provided
            if creator is None:
                detected_c, detected_src = parse_creator_from_filename(file_path.name)
                final_creator = detected_c
                final_source = detected_src
            else:
                final_creator = creator.strip() if creator.strip() and creator.strip().lower() != "unknown" else None
                final_source = creator_source or ("manual" if final_creator else "unknown")

            conn.execute(
                """
                INSERT INTO queue (
                    sha256, file_name, file_path, visibility, category_id,
                    status, creator, creator_source, game, duration_seconds, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?, ?)
                """,
                (
                    file_hash,
                    file_path.name,
                    str(file_path.resolve()),
                    visibility,
                    category_id,
                    final_creator,
                    final_source,
                    game,
                    duration_seconds,
                    now_str,
                    now_str,
                ),
            )
            cursor = conn.execute("SELECT * FROM queue WHERE sha256 = ?", (file_hash,))
            return dict(cursor.fetchone())
    finally:
        conn.close()


def compute_metadata_cache_key(
    sha256: str,
    creator: Optional[str] = None,
    game: Optional[str] = None,
    prompt_version: str = "2.0",
    model: str = "gemini-3.5-flash-lite",
) -> str:
    """Computes a unique SHA-256 cache key based on video content and metadata context."""
    raw = f"{sha256}:{creator or ''}:{game or ''}:{prompt_version}:{model}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def get_cached_metadata(
    sha256: str,
    creator: Optional[str] = None,
    game: Optional[str] = None,
    prompt_version: str = "2.0",
    model: str = "gemini-3.5-flash-lite",
    db_path: Optional[Path] = None,
) -> Optional[Dict[str, Any]]:
    """Retrieves cached Gemini metadata if available for the exact content and context."""
    cache_key = compute_metadata_cache_key(sha256, creator, game, prompt_version, model)
    conn = get_connection(db_path)
    try:
        cursor = conn.execute("SELECT metadata_json FROM metadata_cache WHERE cache_key = ?", (cache_key,))
        row = cursor.fetchone()
        if row:
            try:
                return json.loads(row[0])
            except Exception as _dbg_exc:
                logging.getLogger("ShortsUploader").debug("database.py:%d ignored %s", 983, type(_dbg_exc).__name__)
        return None
    finally:
        conn.close()


def store_cached_metadata(
    sha256: str,
    metadata: Dict[str, Any],
    creator: Optional[str] = None,
    game: Optional[str] = None,
    prompt_version: str = "2.0",
    model: str = "gemini-3.5-flash-lite",
    db_path: Optional[Path] = None,
) -> None:
    """Stores Gemini metadata into the persistent context-aware cache."""
    cache_key = compute_metadata_cache_key(sha256, creator, game, prompt_version, model)
    conn = get_connection(db_path)
    try:
        with conn:
            conn.execute(
                """
                INSERT INTO metadata_cache (cache_key, sha256, creator, game, prompt_version, model, metadata_json)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    metadata_json = excluded.metadata_json,
                    created_at = CURRENT_TIMESTAMP
                """,
                (
                    cache_key,
                    sha256,
                    creator,
                    game,
                    prompt_version,
                    model,
                    json.dumps(metadata),
                ),
            )
    finally:
        conn.close()


def get_queue_item(sha256: str, db_path: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    """Retrieves a single item from the queue by its SHA-256 hash."""
    conn = get_connection(db_path)
    try:
        cursor = conn.execute("SELECT * FROM queue WHERE sha256 = ?", (sha256,))
        row = cursor.fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def cache_metadata(
    sha256: str,
    title: str,
    description: str,
    hashtags: List[str],
    search_tags: List[str],
    creator: Optional[str] = None,
    creator_source: Optional[str] = None,
    game: Optional[str] = None,
    game_source: Optional[str] = None,
    db_path: Optional[Path] = None,
) -> None:
    """Caches Gemini-generated metadata in the queue table while preserving manual overrides."""
    conn = get_connection(db_path)
    now_str = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")
    try:
        with conn:
            # Check existing queue item to avoid clobbering manual creator or game assignments
            cur = conn.execute("SELECT creator, creator_source, game, game_source FROM queue WHERE sha256 = ?", (sha256,))
            existing = cur.fetchone()
            cur_creator = creator
            cur_source = creator_source
            cur_game = game
            cur_game_source = game_source or ("gemini" if game else None)

            if existing:
                if existing["creator_source"] == "manual" and existing["creator"]:
                    cur_creator = existing["creator"]
                    cur_source = "manual"
                elif cur_creator is None and existing["creator"]:
                    cur_creator = existing["creator"]
                    cur_source = existing["creator_source"]
                if existing["game_source"] == "manual" and existing["game"]:
                    cur_game = existing["game"]
                    cur_game_source = "manual"
                elif cur_game is None and existing["game"]:
                    cur_game = existing["game"]
                    cur_game_source = existing["game_source"]

            conn.execute(
                """
                UPDATE queue
                SET title = ?,
                    description = ?,
                    hashtags = ?,
                    search_tags = ?,
                    creator = COALESCE(?, creator),
                    creator_source = COALESCE(?, creator_source),
                    game = COALESCE(?, game),
                    game_source = COALESCE(?, game_source),
                    metadata_stale = 0,
                    status = CASE WHEN status = 'approved' THEN 'approved' ELSE 'metadata_ready' END,
                    updated_at = ?
                WHERE sha256 = ?
                """,
                (
                    title,
                    description,
                    json.dumps(hashtags),
                    json.dumps(search_tags),
                    cur_creator,
                    cur_source,
                    cur_game,
                    cur_game_source,
                    now_str,
                    sha256,
                ),
            )
    finally:
        conn.close()


def atomic_commit_prepared_metadata(
    sha256: str,
    expected_creator: Optional[str],
    expected_game: Optional[str],
    title: str,
    description: str,
    hashtags: List[str],
    search_tags: List[str],
    creator: Optional[str] = None,
    creator_source: Optional[str] = None,
    game: Optional[str] = None,
    game_source: Optional[str] = None,
    db_path: Optional[Path] = None,
) -> str:
    """
    Atomically validates current queue state and commits prepared metadata in a single
    SQLite transaction, preventing TOCTOU races with concurrent approvals, manual edits,
    deletions, or creator/game context changes.
    Returns one of: 'committed', 'deleted', 'protected_status', 'context_changed', 'manual_metadata'.
    """
    conn = get_connection(db_path)
    now_str = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")
    expected_fp = ((expected_creator or None), (expected_game or None))
    try:
        with conn:
            cur = conn.execute(
                "SELECT status, metadata_manual, title, creator, creator_source, game, game_source FROM queue WHERE sha256 = ?",
                (sha256,),
            )
            existing = cur.fetchone()
            if not existing:
                return "deleted"
            if existing["status"] in ("approved", "uploading", "scheduled", "uploaded", "published"):
                return "protected_status"
            current_fp = ((existing["creator"] or None), (existing["game"] or None))
            if current_fp != expected_fp:
                return "context_changed"
            if (
                int(existing["metadata_manual"] or 0) == 1
                and existing["title"]
                and existing["title"] != "(Pending Gemini Analysis)"
            ):
                return "manual_metadata"

            cur_creator = creator
            cur_source = creator_source
            cur_game = game
            cur_game_source = game_source or ("gemini" if game else None)

            if existing["creator_source"] == "manual" and existing["creator"]:
                cur_creator = existing["creator"]
                cur_source = "manual"
            elif cur_creator is None and existing["creator"]:
                cur_creator = existing["creator"]
                cur_source = existing["creator_source"]
            if existing["game_source"] == "manual" and existing["game"]:
                cur_game = existing["game"]
                cur_game_source = "manual"
            elif cur_game is None and existing["game"]:
                cur_game = existing["game"]
                cur_game_source = existing["game_source"]

            upd = conn.execute(
                """
                UPDATE queue
                SET title = ?,
                    description = ?,
                    hashtags = ?,
                    search_tags = ?,
                    creator = COALESCE(?, creator),
                    creator_source = COALESCE(?, creator_source),
                    game = COALESCE(?, game),
                    game_source = COALESCE(?, game_source),
                    metadata_stale = 0,
                    status = 'metadata_ready',
                    updated_at = ?
                WHERE sha256 = ?
                  AND status NOT IN ('approved', 'uploading', 'scheduled', 'uploaded', 'published')
                """,
                (
                    title,
                    description,
                    json.dumps(hashtags),
                    json.dumps(search_tags),
                    cur_creator,
                    cur_source,
                    cur_game,
                    cur_game_source,
                    now_str,
                    sha256,
                ),
            )
            return "committed" if upd.rowcount > 0 else "protected_status"
    finally:
        conn.close()


def update_queue_schedule(
    sha256: str,
    scheduled_time: str,
    publish_at: Optional[str] = None,
    status: str = "metadata_ready",
    db_path: Optional[Path] = None,
) -> None:
    """Updates the scheduled slot (IST) and publishAt (UTC ISO 8601)."""
    conn = get_connection(db_path)
    now_str = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")
    try:
        with conn:
            conn.execute(
                """
                UPDATE queue
                SET scheduled_time = ?,
                    publish_at = ?,
                    status = CASE WHEN status = 'approved' THEN 'approved' ELSE ? END,
                    updated_at = ?
                WHERE sha256 = ?
                """,
                (scheduled_time, publish_at, status, now_str, sha256),
            )
    finally:
        conn.close()


def approve_queue_item(identifier: str, allow_stale: bool = False, db_path: Optional[Path] = None) -> bool:
    """Approves a single queued item by ID, filename, or SHA-256 hash.
    Requires title and metadata to be present. Only allows approving items in 'metadata_ready'
    or 'uncertain' (after review). Rejects unanalyzed 'pending' clips and stale metadata unless allow_stale=True."""
    conn = get_connection(db_path)
    now_str = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")
    stale_clause = "" if allow_stale else "AND COALESCE(metadata_stale, 0) = 0"
    try:
        with conn:
            cursor = conn.execute(
                f"""
                UPDATE queue
                SET status = 'approved', updated_at = ?
                WHERE (sha256 = ? OR file_name = ? OR CAST(id AS TEXT) = ?)
                  AND status IN ('metadata_ready', 'uncertain')
                  AND title IS NOT NULL
                  AND title != ''
                  AND title != '(Pending Gemini Analysis)'
                  {stale_clause}
                """,
                (now_str, identifier, identifier, identifier),
            )
            return cursor.rowcount > 0
    finally:
        conn.close()


def approve_all_queue_items(allow_stale: bool = False, db_path: Optional[Path] = None) -> int:
    """Bulk approves all queued items that have Gemini metadata ready (excluding stale items unless allow_stale=True)."""
    conn = get_connection(db_path)
    now_str = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")
    stale_clause = "" if allow_stale else "AND COALESCE(metadata_stale, 0) = 0"
    try:
        with conn:
            cursor = conn.execute(
                f"""
                UPDATE queue
                SET status = 'approved', updated_at = ?
                WHERE status = 'metadata_ready'
                  AND title IS NOT NULL
                  AND title != ''
                  AND title != '(Pending Gemini Analysis)'
                  {stale_clause}
                """,
                (now_str,),
            )
            return cursor.rowcount
    finally:
        conn.close()


def update_queue_status(
    sha256: str,
    status: str,
    last_error: Optional[str] = None,
    video_id: Optional[str] = None,
    publish_at: Optional[str] = None,
    increment_attempt: bool = False,
    db_path: Optional[Path] = None,
) -> None:
    """Updates status, attempts counter, and error messages for a queued item."""
    conn = get_connection(db_path)
    now_str = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")
    try:
        with conn:
            if increment_attempt:
                conn.execute(
                    """
                    UPDATE queue
                    SET status = ?,
                        attempts = attempts + 1,
                        last_error = COALESCE(?, last_error),
                        video_id = COALESCE(?, video_id),
                        publish_at = COALESCE(?, publish_at),
                        updated_at = ?
                    WHERE sha256 = ?
                    """,
                    (status, last_error, video_id, publish_at, now_str, sha256),
                )
            else:
                conn.execute(
                    """
                    UPDATE queue
                    SET status = ?,
                        last_error = COALESCE(?, last_error),
                        video_id = COALESCE(?, video_id),
                        publish_at = COALESCE(?, publish_at),
                        updated_at = ?
                    WHERE sha256 = ?
                    """,
                    (status, last_error, video_id, publish_at, now_str, sha256),
                )
    finally:
        conn.close()


def list_queue(status_filter: Optional[str] = None, db_path: Optional[Path] = None) -> List[Dict[str, Any]]:
    """Returns queued items, optionally filtered by status."""
    conn = get_connection(db_path)
    try:
        if status_filter:
            cursor = conn.execute(
                "SELECT * FROM queue WHERE status = ? ORDER BY id ASC",
                (status_filter,),
            )
        else:
            cursor = conn.execute("SELECT * FROM queue ORDER BY id ASC")
        return [dict(row) for row in cursor.fetchall()]
    finally:
        conn.close()


def list_queue_paginated(
    limit: Optional[int] = None,
    offset: int = 0,
    status_filter: Optional[str] = None,
    search: Optional[str] = None,
    db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Server-side paginated + filtered queue query."""
    conn = get_connection(db_path)
    try:
        total = int(conn.execute("SELECT COUNT(*) FROM queue").fetchone()[0])
        where_clauses: List[str] = []
        params: List[Any] = []
        if status_filter and status_filter.lower() != "all":
            where_clauses.append("status = ?")
            params.append(status_filter)
        if search and search.strip():
            like_term = f"%{search.strip().lower()}%"
            where_clauses.append(
                "(LOWER(COALESCE(file_name, '')) LIKE ? OR LOWER(COALESCE(title, '')) LIKE ? "
                "OR LOWER(COALESCE(creator, '')) LIKE ? OR LOWER(COALESCE(game, '')) LIKE ?)"
            )
            params.extend([like_term, like_term, like_term, like_term])
        where_sql = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""
        filtered_total = int(conn.execute(f"SELECT COUNT(*) FROM queue {where_sql}", params).fetchone()[0])
        limit_sql = ""
        q_params = list(params)
        if limit is not None:
            limit_sql = "LIMIT ? OFFSET ?"
            q_params.extend([max(1, int(limit)), max(0, int(offset))])
        rows = conn.execute(
            f"SELECT * FROM queue {where_sql} ORDER BY id ASC {limit_sql}",
            q_params,
        ).fetchall()
        return {
            "items": [dict(r) for r in rows],
            "total": total,
            "filtered_total": filtered_total,
        }
    finally:
        conn.close()


def count_uploads_for_day(
    date_str_ist: str,
    db_path: Optional[Path] = None,
    include_tentative: bool = False,
) -> int:
    """
    Counts how many unique clips reserve capacity or were published/uploaded on a
    given IST day (YYYY-MM-DD).
    - Converts UTC publish_at timestamps to IST cleanly for release-date grouping.
    - Deduplicates by sha256 and video_id so a clip in both uploads & queue is counted once.
    - Pending / metadata_ready items are tentative and excluded unless explicitly reserved
      (schedule_reserved = 1) or include_tentative=True.
    - Unresolved uncertain clips reserve capacity conservatively until reconciled.
    """
    conn = get_connection(db_path)
    seen_shas = set()
    seen_vids = set()
    count = 0
    try:
        # 1. Inspect uploads table (all non-discarded uploads reserve or used capacity)
        cursor = conn.execute(
            """
            SELECT sha256, video_id, uploaded_at, publish_at, pending_target_publish_at, status
            FROM uploads
            """
        )
        for row in cursor.fetchall():
            sha = (row["sha256"] or "").strip()
            vid = (row["video_id"] or "").strip()
            pub_at = row["pending_target_publish_at"] or row["publish_at"]
            matched = False
            if pub_at:
                ist_day = utc_to_ist_date_str(pub_at)
                if ist_day == date_str_ist:
                    matched = True
            else:
                up_day = utc_to_ist_date_str(row["uploaded_at"])
                if up_day == date_str_ist:
                    matched = True
            if matched:
                if sha:
                    seen_shas.add(sha)
                if vid:
                    seen_vids.add(vid)
                count += 1

        # 2. Inspect queue table for capacity-reserving states (deduplicated against uploads)
        cursor2 = conn.execute(
            """
            SELECT sha256, scheduled_time, publish_at, status, schedule_reserved
            FROM queue
            WHERE status IN ('scheduled', 'approved', 'uploading', 'uncertain', 'pending', 'metadata_ready')
            """
        )
        for row in cursor2.fetchall():
            sha = (row["sha256"] or "").strip()
            if sha and sha in seen_shas:
                continue
            status = (row["status"] or "").lower()
            reserved_flag = int(row["schedule_reserved"] or 0)
            if status in ("pending", "metadata_ready") and not (include_tentative or reserved_flag):
                continue

            sched_time = row["scheduled_time"]
            pub_at = row["publish_at"]
            matched = False
            if pub_at:
                if utc_to_ist_date_str(pub_at) == date_str_ist:
                    matched = True
            elif sched_time:
                if utc_to_ist_date_str(sched_time) == date_str_ist:
                    matched = True
            if matched:
                if sha:
                    seen_shas.add(sha)
                count += 1

        return count
    finally:
        conn.close()


def sync_published_state(db_path: Optional[Path] = None) -> int:
    """
    Evaluates local 'scheduled' uploads using canonical UTC timestamps without blindly
    marking them 'published'.
    A video must ONLY become 'published' via verified YouTube API reconciliation.
    When a scheduled timestamp has passed locally and has not yet been confirmed by YouTube,
    it remains status='scheduled' and its youtube_sync_state is updated to 'stale_unverified'.
    Returns 0 (number of auto-published transitions, always 0 without remote confirmation).
    """
    conn = get_connection(db_path)
    now_utc = datetime.now(timezone.utc)
    now_utc_iso = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        with conn:
            rows = conn.execute(
                """
                SELECT id, publish_at, youtube_sync_state
                FROM uploads
                WHERE status = 'scheduled' AND publish_at IS NOT NULL
                """
            ).fetchall()
            stale_ids: List[int] = []
            for r in rows:
                dt = parse_utc_iso_canonical(r["publish_at"])
                sync_state = (r["youtube_sync_state"] or "unverified").lower()
                if dt and dt <= now_utc and sync_state in ("unverified", "synced", ""):
                    stale_ids.append(int(r["id"]))
            if stale_ids:
                placeholders = ",".join("?" for _ in stale_ids)
                conn.execute(
                    f"""
                    UPDATE uploads
                    SET youtube_sync_state = 'stale_unverified',
                        youtube_last_synced_at = COALESCE(youtube_last_synced_at, ?)
                    WHERE id IN ({placeholders})
                    """,
                    [now_utc_iso] + stale_ids,
                )
        return 0
    except sqlite3.OperationalError:
        return 0
    finally:
        conn.close()


# =====================================================================
# Dashboard & Interactive Management Functions
# =====================================================================

def get_setting(key: str, default: Any = None, db_path: Optional[Path] = None) -> Any:
    """Retrieves an application setting value from SQLite."""
    conn = get_connection(db_path)
    try:
        cursor = conn.execute("SELECT value FROM settings WHERE key = ?", (key,))
        row = cursor.fetchone()
        return row[0] if row else default
    finally:
        conn.close()


def set_setting(key: str, value: Any, db_path: Optional[Path] = None) -> None:
    """Stores an application setting in SQLite."""
    conn = get_connection(db_path)
    try:
        with conn:
            conn.execute(
                """
                INSERT INTO settings (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (key, str(value)),
            )
    finally:
        conn.close()


def get_settings_batch(db_path: Optional[Path] = None) -> Dict[str, str]:
    """Retrieves all application settings in a single SQLite query."""
    conn = get_connection(db_path)
    try:
        rows = conn.execute("SELECT key, value FROM settings").fetchall()
        return {str(r[0]): str(r[1]) for r in rows}
    finally:
        conn.close()


def set_settings_batch(items: Dict[str, Any], db_path: Optional[Path] = None) -> None:
    """Atomically stores multiple application settings in a single SQLite transaction."""
    if not items:
        return
    conn = get_connection(db_path)
    try:
        with conn:
            conn.executemany(
                """
                INSERT INTO settings (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                [(str(k), str(v)) for k, v in items.items()],
            )
    finally:
        conn.close()


def update_queue_metadata(
    sha256: str,
    title: str,
    description: str,
    hashtags: List[str],
    search_tags: List[str],
    visibility: str = "private",
    category_id: str = "20",
    creator: Optional[str] = None,
    creator_source: Optional[str] = "manual",
    game: Optional[str] = None,
    game_source: Optional[str] = None,
    clear_stale: Optional[bool] = None,
    made_for_kids: Optional[bool] = None,
    update_made_for_kids: bool = False,
    db_path: Optional[Path] = None,
) -> bool:
    """Updates editable metadata fields for a queued clip, including creator and game.
    Preserves metadata_stale on partial edits or when creator/game changes without full metadata review."""
    conn = get_connection(db_path)
    now_str = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")

    clean_creator = creator.strip() if creator and creator.strip().lower() not in ("unknown", "auto", "__auto__") else None
    clean_game = game.strip() if game and game.strip().lower() not in ("unknown", "auto", "__auto__") else None
    final_game_source = game_source or ("manual" if clean_game else "unknown")

    try:
        existing = conn.execute(
            "SELECT title, description, creator, game, metadata_stale, COALESCE(metadata_manual, 0) AS metadata_manual, made_for_kids FROM queue WHERE sha256 = ?",
            (sha256,),
        ).fetchone()
        if not existing:
            return False

        old_title = (existing["title"] or "").strip()
        old_desc = (existing["description"] or "").strip()
        old_stale = int(existing["metadata_stale"] or 0)
        old_manual = int(existing["metadata_manual"] or 0)
        has_prepared = old_title != "" and old_title != "(Pending Gemini Analysis)"
        context_changed = ((existing["creator"] or None) != clean_creator) or ((existing["game"] or None) != clean_game)
        both_core_edited = (title.strip() != old_title) and (description.strip() != old_desc) and bool(title.strip()) and bool(description.strip())
        any_core_edited = ((title.strip() != old_title) or (description.strip() != old_desc)) and bool(title.strip())
        new_manual = 1 if (old_manual or any_core_edited) else 0

        if clear_stale is True:
            new_stale = 1 if (has_prepared and context_changed and not both_core_edited) else 0
        elif clear_stale is False:
            new_stale = 1 if (old_stale or (has_prepared and context_changed)) else 0
        else:
            if has_prepared and context_changed and not both_core_edited:
                new_stale = 1
            elif old_stale:
                # Partial edit (e.g. only title or only visibility/tags) must NOT clear stale flag
                new_stale = 0 if both_core_edited else 1
            else:
                new_stale = 0

        new_made_for_kids = (
            (1 if made_for_kids else 0) if made_for_kids is not None
            else (None if update_made_for_kids else existing["made_for_kids"])
        )

        with conn:
            cursor = conn.execute(
                """
                UPDATE queue
                SET title = ?,
                    description = ?,
                    hashtags = ?,
                    search_tags = ?,
                    visibility = ?,
                    category_id = ?,
                    creator = ?,
                    creator_source = ?,
                    game = ?,
                    game_source = ?,
                    metadata_stale = ?,
                    metadata_manual = ?,
                    made_for_kids = ?,
                    updated_at = ?
                WHERE sha256 = ?
                """,
                (
                    title,
                    description,
                    json.dumps(hashtags),
                    json.dumps(search_tags),
                    visibility,
                    category_id,
                    clean_creator,
                    creator_source or ("manual" if clean_creator else "unknown"),
                    clean_game,
                    final_game_source,
                    new_stale,
                    new_manual,
                    new_made_for_kids,
                    now_str,
                    sha256,
                ),
            )
            return cursor.rowcount > 0
    finally:
        conn.close()


DEFAULT_KNOWN_GAMES = [
    "Valorant",
    "Minecraft",
    "GTA V",
    "BGMI / PUBG",
    "CS2",
    "Fortnite",
    "Apex Legends",
    "FIFA / EA FC",
    "Free Fire",
    "Call of Duty",
    "Rocket League",
    "Roblox",
    "Chess",
    "IRL / Just Chatting",
    "Reaction",
    "Comedy / Roast",
    "Music / Entertainment",
    "Tech / Tutorial",
    "Vlogs / Lifestyle",
    "Non-Gaming",
]


_RESERVED_CONTEXT_NAMES = {"unknown", "auto", "__auto__", "__mixed__", "__custom__", "auto-detect"}


def validate_context_entry_name(raw_name: str, kind: str = "entry") -> str:
    """Normalizes and validates a custom creator or game name."""
    clean = " ".join(str(raw_name or "").strip().split())
    if not clean:
        raise ValueError(f"{kind.capitalize()} name cannot be empty.")
    if len(clean) > 80:
        raise ValueError(f"{kind.capitalize()} name must be 80 characters or fewer.")
    if any(ord(ch) < 32 for ch in clean):
        raise ValueError(f"{kind.capitalize()} name contains invalid control characters.")
    if clean.lower() in _RESERVED_CONTEXT_NAMES:
        raise ValueError(f"'{clean}' is a reserved name and cannot be added.")
    return clean


def add_known_game(name: str, db_path: Optional[Path] = None) -> Dict[str, Any]:
    """Persists a custom game/category if not already present (case-insensitive)."""
    clean = validate_context_entry_name(name, kind="game")
    for g in DEFAULT_KNOWN_GAMES:
        if g.lower() == clean.lower():
            return {"name": g, "created": False}

    conn = get_connection(db_path)
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS known_games (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT UNIQUE NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            """
        )
        row = conn.execute(
            "SELECT name FROM known_games WHERE LOWER(name) = LOWER(?)",
            (clean,),
        ).fetchone()
        if row:
            return {"name": row[0], "created": False}
        with conn:
            conn.execute("INSERT INTO known_games (name) VALUES (?)", (clean,))
        return {"name": clean, "created": True}
    finally:
        conn.close()


def list_known_games(db_path: Optional[Path] = None) -> List[str]:
    """Returns curated games/content categories merged with distinct games stored in SQLite."""
    seen: Dict[str, str] = {}
    for g in DEFAULT_KNOWN_GAMES:
        seen[g.lower()] = g
    conn = get_connection(db_path)
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS known_games (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT UNIQUE NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            """
        )
        for query in (
            "SELECT name FROM known_games WHERE name IS NOT NULL AND TRIM(name) != ''",
            "SELECT DISTINCT game FROM queue WHERE game IS NOT NULL AND TRIM(game) != ''",
            "SELECT DISTINCT game FROM metadata_cache WHERE game IS NOT NULL AND TRIM(game) != ''",
        ):
            for (val,) in conn.execute(query).fetchall():
                clean = str(val).strip()
                if clean and clean.lower() not in _RESERVED_CONTEXT_NAMES:
                    seen.setdefault(clean.lower(), clean)
    finally:
        conn.close()
    # Keep curated order first, then any custom DB values alphabetically
    curated_keys = {g.lower() for g in DEFAULT_KNOWN_GAMES}
    custom_vals = sorted([v for k, v in seen.items() if k not in curated_keys], key=lambda s: s.lower())
    return list(DEFAULT_KNOWN_GAMES) + custom_vals


def assign_clip_context(
    sha256: str,
    creator: Optional[str] = None,
    update_creator: bool = False,
    creator_source: Optional[str] = None,
    game: Optional[str] = None,
    update_game: bool = False,
    game_source: Optional[str] = None,
    db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Safely updates creator and/or game context for a clip without clobbering manual title/desc/tags."""
    conn = get_connection(db_path)
    now_str = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")
    try:
        with conn:
            cur = conn.execute("SELECT * FROM queue WHERE sha256 = ?", (sha256,))
            row = cur.fetchone()
            if not row:
                return {"updated": False, "reason": "not_found"}
            item = dict(row)
            if item.get("status") == "uploading":
                return {"updated": False, "reason": "uploading", "item": item}

            sets = ["updated_at = ?"]
            params: List[Any] = [now_str]
            changed_context = False

            if update_creator:
                clean_c = creator.strip() if creator and creator.strip().lower() not in ("unknown", "auto", "__auto__") else None
                c_src = creator_source or ("manual" if clean_c else "unknown")
                if clean_c != item.get("creator") or c_src != item.get("creator_source"):
                    changed_context = True
                sets.extend(["creator = ?", "creator_source = ?"])
                params.extend([clean_c, c_src])

            if update_game:
                clean_g = game.strip() if game and game.strip().lower() not in ("unknown", "auto", "__auto__") else None
                g_src = game_source or ("manual" if clean_g else "unknown")
                if clean_g != item.get("game") or g_src != item.get("game_source"):
                    changed_context = True
                sets.extend(["game = ?", "game_source = ?"])
                params.extend([clean_g, g_src])

            has_meta = bool(item.get("title")) and item.get("title") != "(Pending Gemini Analysis)"
            if changed_context and has_meta:
                old_c = (item.get("creator") or "").strip() or None
                old_g = (item.get("game") or "").strip() or None
                base_c = item.get("metadata_base_creator")
                base_g = item.get("metadata_base_game")
                # Capture baseline context on first context edit when not yet stale
                if base_c is None and base_g is None and not int(item.get("metadata_stale") or 0):
                    base_c = old_c
                    base_g = old_g
                    sets.extend(["metadata_base_creator = ?", "metadata_base_game = ?"])
                    params.extend([base_c, base_g])
                eff_c = ((creator.strip() if creator and creator.strip().lower() not in ("unknown", "auto", "__auto__") else None) if update_creator else old_c)
                eff_g = ((game.strip() if game and game.strip().lower() not in ("unknown", "auto", "__auto__") else None) if update_game else old_g)
                if (base_c is not None or base_g is not None) and (eff_c == base_c and eff_g == base_g):
                    sets.append("metadata_stale = 0")
                else:
                    sets.append("metadata_stale = 1")

            params.append(sha256)
            conn.execute(f"UPDATE queue SET {', '.join(sets)} WHERE sha256 = ?", params)
            updated_row = dict(conn.execute("SELECT * FROM queue WHERE sha256 = ?", (sha256,)).fetchone())
            return {
                "updated": True,
                "item": updated_row,
                "had_prepared_metadata": has_meta,
                "was_approved": item.get("status") == "approved",
            }
    finally:
        conn.close()


def batch_assign_context_to_queue(
    sha256_list: List[str],
    creator: Optional[str] = None,
    assign_creator: bool = False,
    game: Optional[str] = None,
    assign_game: bool = False,
    overwrite_manual: bool = False,
    db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Batch-assigns creator and/or game to eligible clips while respecting active uploads & manual selections."""
    if not sha256_list or (not assign_creator and not assign_game):
        return {"updated_count": 0, "skipped_manual_count": 0, "skipped_busy_count": 0, "updated_shas": []}

    clean_c = creator.strip() if creator and creator.strip().lower() not in ("unknown", "auto", "__auto__") else None
    c_src = "manual" if clean_c else "unknown"
    clean_g = game.strip() if game and game.strip().lower() not in ("unknown", "auto", "__auto__") else None
    g_src = "manual" if clean_g else "unknown"
    now_str = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")

    updated_shas: List[str] = []
    skipped_manual = 0
    skipped_busy = 0
    prepared_affected = 0

    conn = get_connection(db_path)
    try:
        with conn:
            placeholders = ",".join(["?"] * len(sha256_list))
            rows = conn.execute(
                f"SELECT sha256, status, creator, creator_source, game, game_source, title FROM queue WHERE sha256 IN ({placeholders})",
                list(sha256_list),
            ).fetchall()
            for r in rows:
                item = dict(r)
                if item.get("status") == "uploading":
                    skipped_busy += 1
                    continue

                sets = []
                params: List[Any] = []
                if assign_creator:
                    if not overwrite_manual and item.get("creator_source") == "manual" and item.get("creator"):
                        skipped_manual += 1
                    else:
                        sets.extend(["creator = ?", "creator_source = ?"])
                        params.extend([clean_c, c_src])
                if assign_game:
                    if not overwrite_manual and item.get("game_source") == "manual" and item.get("game"):
                        if not assign_creator or sets:  # avoid double counting if same item skipped twice unless distinct
                            skipped_manual += 1
                    else:
                        sets.extend(["game = ?", "game_source = ?"])
                        params.extend([clean_g, g_src])

                if not sets:
                    continue
                has_meta = bool(item.get("title")) and item.get("title") != "(Pending Gemini Analysis)"
                if has_meta:
                    sets.append("metadata_stale = 1")
                sets.append("updated_at = ?")
                params.append(now_str)
                params.append(item["sha256"])
                conn.execute(f"UPDATE queue SET {', '.join(sets)} WHERE sha256 = ?", params)
                updated_shas.append(item["sha256"])
                if has_meta:
                    prepared_affected += 1
        return {
            "updated_count": len(updated_shas),
            "skipped_manual_count": skipped_manual,
            "skipped_busy_count": skipped_busy,
            "prepared_affected_count": prepared_affected,
            "updated_shas": updated_shas,
        }
    finally:
        conn.close()


def batch_assign_creator_to_queue(
    sha256_list: List[str],
    creator: Optional[str],
    db_path: Optional[Path] = None,
) -> int:
    """Assigns a creator to multiple queued items in batch mode."""
    if not sha256_list:
        return 0

    clean_creator = creator.strip() if creator and creator.strip().lower() != "unknown" else None
    source = "manual" if clean_creator else "unknown"
    now_str = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")

    conn = get_connection(db_path)
    try:
        with conn:
            placeholders = ",".join(["?"] * len(sha256_list))
            params = [clean_creator, source, now_str] + list(sha256_list)
            cursor = conn.execute(
                f"""
                UPDATE queue
                SET creator = ?,
                    creator_source = ?,
                    updated_at = ?
                WHERE sha256 IN ({placeholders})
                """,
                params,
            )
            return cursor.rowcount
    finally:
        conn.close()


def reschedule_queue_item(
    sha256: str,
    scheduled_time: str,
    publish_at: str,
    db_path: Optional[Path] = None,
) -> bool:
    """Manually updates the scheduled IST and UTC publishAt timestamps."""
    conn = get_connection(db_path)
    now_str = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")
    try:
        with conn:
            cursor = conn.execute(
                """
                UPDATE queue
                SET scheduled_time = ?,
                    publish_at = ?,
                    updated_at = ?
                WHERE sha256 = ?
                """,
                (scheduled_time, publish_at, now_str, sha256),
            )
            return cursor.rowcount > 0
    finally:
        conn.close()


def delete_queue_item(sha256: str, db_path: Optional[Path] = None) -> bool:
    """Removes a clip from the queue."""
    conn = get_connection(db_path)
    try:
        with conn:
            cursor = conn.execute("DELETE FROM queue WHERE sha256 = ?", (sha256,))
            return cursor.rowcount > 0
    finally:
        conn.close()


def reject_queue_item(
    sha256: str,
    rejected_path: str,
    reason: Optional[str] = None,
    db_path: Optional[Path] = None,
) -> Optional[Dict[str, Any]]:
    """
    Atomically moves a queued clip to the rejected_clips table and deletes it from active queue.
    Preserves creator, game, title, description, tags, file history, and rejection reason.
    Returns the rejected clip summary if found, or None.
    """
    conn = get_connection(db_path)
    try:
        with conn:
            cursor = conn.execute("SELECT * FROM queue WHERE sha256 = ?", (sha256,))
            row = cursor.fetchone()
            if not row:
                return None
            item = dict(row)

            # Insert into rejected_clips audit table
            conn.execute(
                """
                INSERT INTO rejected_clips (
                    sha256, file_name, original_path, rejected_path,
                    creator, game, title, description, hashtags,
                    search_tags, rejection_reason
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    item["sha256"],
                    item["file_name"],
                    item["file_path"],
                    rejected_path,
                    item.get("creator"),
                    item.get("game"),
                    item.get("title"),
                    item.get("description"),
                    item.get("hashtags"),
                    item.get("search_tags"),
                    reason or "User rejected from dashboard",
                ),
            )

            # Delete from active queue
            conn.execute("DELETE FROM queue WHERE sha256 = ?", (sha256,))
            item["rejected_path"] = rejected_path
            item["rejection_reason"] = reason
            return item
    finally:
        conn.close()


def list_rejected_clips(limit: int = 50, db_path: Optional[Path] = None) -> List[Dict[str, Any]]:
    """Retrieves audit history of rejected clips."""
    conn = get_connection(db_path)
    try:
        cursor = conn.execute(
            """
            SELECT * FROM rejected_clips
            ORDER BY rejected_at DESC
            LIMIT ?
            """,
            (limit,),
        )
        return [dict(row) for row in cursor.fetchall()]
    finally:
        conn.close()


# =====================================================================
# Stage 11.3D.1 — Batch B: Canonical Timestamps, Schema Migrations & Planner DB
# =====================================================================

PLANNER_SCHEMA_VERSION = "11.3d.1_v1"
DEFAULT_PLANNER_SLOTS_IST = [
    "09:00",
    "10:30",
    "12:00",
    "13:30",
    "15:00",
    "16:30",
    "18:00",
    "19:30",
    "21:00",
    "22:30",
]
AUDIT_LOG_MAX_ROWS = 500


def parse_utc_iso_canonical(ts_str: Optional[str]) -> Optional[datetime]:
    """
    Canonical timezone-aware UTC parser. Accepts ISO 8601 UTC ('Z', '+00:00'),
    explicit offsets ('+05:30'), 'YYYY-MM-DD HH:MM:SS IST', 'YYYY-MM-DD HH:MM IST',
    or naive SQLite 'YYYY-MM-DD HH:MM:SS' strings (assumed UTC unless ending with IST).
    """
    if ts_str is None:
        return None
    s = str(ts_str).strip()
    if not s:
        return None

    # Handle explicit IST suffix formats
    if s.endswith(" IST"):
        core = s[:-4].strip()
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M"):
            try:
                dt = datetime.strptime(core, fmt).replace(tzinfo=IST)
                return dt.astimezone(timezone.utc)
            except ValueError:
                continue

    # Standard ISO formats with Z or numeric offset
    iso_candidate = s[:-1] + "+00:00" if s.endswith("Z") else s
    try:
        dt = datetime.fromisoformat(iso_candidate)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        pass

    for fmt in (
        "%Y-%m-%dT%H:%M:%S.%fZ",
        "%Y-%m-%dT%H:%M:%SZ",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%d %H:%M:%S.%f",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
    ):
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def format_utc_iso_canonical(dt: datetime) -> str:
    """Formats any datetime (naive treated as UTC) as canonical YYYY-MM-DDTHH:MM:SSZ."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def utc_to_ist_dt(dt_or_str: Any) -> Optional[datetime]:
    """Converts a datetime or timestamp string cleanly into timezone-aware IST datetime."""
    if dt_or_str is None:
        return None
    if isinstance(dt_or_str, datetime):
        dt_utc = dt_or_str.replace(tzinfo=timezone.utc) if dt_or_str.tzinfo is None else dt_or_str.astimezone(timezone.utc)
        return dt_utc.astimezone(IST)
    dt_utc = parse_utc_iso_canonical(str(dt_or_str))
    return dt_utc.astimezone(IST) if dt_utc else None


def utc_to_ist_date_str(dt_or_str: Any) -> Optional[str]:
    """Returns YYYY-MM-DD in IST for a UTC/IST timestamp or datetime."""
    dt_ist = utc_to_ist_dt(dt_or_str)
    if dt_ist:
        return dt_ist.strftime("%Y-%m-%d")
    if isinstance(dt_or_str, str):
        s = dt_or_str.strip()
        if len(s) >= 10 and s[4] == "-" and s[7] == "-":
            return s[:10]
    return None


def format_ist_display(dt_or_str: Any) -> str:
    """Formats a timestamp cleanly as 'YYYY-MM-DD HH:MM:SS IST'."""
    dt_ist = utc_to_ist_dt(dt_or_str)
    return dt_ist.strftime("%Y-%m-%d %H:%M:%S IST") if dt_ist else ""


def _get_table_columns(conn: sqlite3.Connection, table_name: str) -> set:
    rows = conn.execute(f"PRAGMA table_info({table_name})").fetchall()
    return {r[1] for r in rows}


def ensure_planner_schema(conn: sqlite3.Connection) -> None:
    """
    Additive, idempotent SQLite schema migration for Stage 11.3D.1 Publishing Planner.
    Safe across fresh databases, legacy Stage 11.3C.3 production DBs, and repeated runs.
    """
    now_utc_iso = format_utc_iso_canonical(datetime.now(timezone.utc))

    # 1. Additive columns on uploads
    upload_cols = _get_table_columns(conn, "uploads")
    upload_additions = [
        ("youtube_publish_at", "TEXT"),
        ("youtube_sync_state", "TEXT DEFAULT 'unverified'"),
        ("youtube_last_synced_at", "TEXT"),
        ("last_schedule_error", "TEXT"),
        ("pending_target_publish_at", "TEXT"),
        ("channel_id", "TEXT"),
        ("duration_seconds", "REAL"),
    ]
    for col_name, col_def in upload_additions:
        if col_name not in upload_cols:
            conn.execute(f"ALTER TABLE uploads ADD COLUMN {col_name} {col_def};")

    # 2. Additive columns on queue
    queue_cols = _get_table_columns(conn, "queue")
    queue_additions = [
        ("schedule_reserved", "INTEGER DEFAULT 0"),
        ("schedule_source", "TEXT DEFAULT 'auto'"),
        ("duration_seconds", "REAL"),
    ]
    for col_name, col_def in queue_additions:
        if col_name not in queue_cols:
            conn.execute(f"ALTER TABLE queue ADD COLUMN {col_name} {col_def};")

    # 3. Planner tables
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS schedule_templates (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            template_name TEXT NOT NULL,
            scope_type TEXT NOT NULL,
            day_of_week INTEGER NOT NULL DEFAULT -1,
            slots_json TEXT NOT NULL,
            daily_cap_override INTEGER,
            is_enabled INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(scope_type, day_of_week)
        );
        """
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS schedule_day_overrides (
            date_ist TEXT PRIMARY KEY,
            mode TEXT NOT NULL DEFAULT 'custom',
            slots_json TEXT,
            daily_cap_override INTEGER,
            reason TEXT,
            updated_at TEXT NOT NULL
        );
        """
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS blocked_slots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            block_scope TEXT NOT NULL,
            date_ist TEXT NOT NULL DEFAULT '',
            day_of_week INTEGER NOT NULL DEFAULT -1,
            slot_time_ist TEXT NOT NULL DEFAULT '',
            reason TEXT,
            created_at TEXT NOT NULL,
            UNIQUE(block_scope, date_ist, day_of_week, slot_time_ist)
        );
        """
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS schedule_audit_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            item_kind TEXT NOT NULL,
            item_id TEXT NOT NULL,
            action TEXT NOT NULL,
            old_slot_utc TEXT,
            new_slot_utc TEXT,
            old_status TEXT,
            new_status TEXT,
            reason TEXT,
            details_json TEXT,
            created_at TEXT NOT NULL
        );
        """
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS planner_sync_meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        """
    )

    # 4. Planner performance indexes
    conn.execute("CREATE INDEX IF NOT EXISTS idx_uploads_publish_at ON uploads(publish_at);")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_uploads_status_publish ON uploads(status, publish_at);")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_uploads_video_id ON uploads(video_id);")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_queue_scheduled_time ON queue(scheduled_time);")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_queue_status_sched ON queue(status, scheduled_time);")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_schedule_audit_created ON schedule_audit_log(created_at DESC);")

    # 5. Seed default template idempotently
    conn.execute(
        """
        INSERT OR IGNORE INTO schedule_templates
            (template_name, scope_type, day_of_week, slots_json, daily_cap_override, is_enabled, created_at, updated_at)
        VALUES (?, 'default', -1, ?, NULL, 1, ?, ?)
        """,
        ("Default Daily (90m IST)", json.dumps(DEFAULT_PLANNER_SLOTS_IST), now_utc_iso, now_utc_iso),
    )

    # 6. Idempotent one-time legacy backfill (never destroys existing data or overwrites user values)
    row_ver = conn.execute(
        "SELECT value FROM planner_sync_meta WHERE key = 'schema_migration_version'"
    ).fetchone()
    if not row_ver or row_ver[0] != PLANNER_SCHEMA_VERSION:
        conn.execute(
            """
            UPDATE uploads
            SET youtube_publish_at = COALESCE(youtube_publish_at, publish_at),
                youtube_sync_state = CASE
                    WHEN status = 'published' THEN 'published'
                    WHEN status = 'scheduled' AND publish_at IS NOT NULL THEN 'unverified'
                    WHEN publish_at IS NULL THEN 'unscheduled'
                    ELSE COALESCE(NULLIF(youtube_sync_state, ''), 'unverified')
                END
            WHERE youtube_sync_state IS NULL OR youtube_sync_state = '' OR youtube_publish_at IS NULL
            """
        )
        conn.execute(
            """
            UPDATE queue
            SET schedule_reserved = CASE
                    WHEN status IN ('approved', 'uploading', 'scheduled', 'uncertain')
                         AND (scheduled_time IS NOT NULL OR publish_at IS NOT NULL)
                    THEN 1
                    ELSE COALESCE(schedule_reserved, 0)
                END,
                schedule_source = CASE
                    WHEN schedule_source IS NULL OR schedule_source = '' OR schedule_source = 'auto'
                    THEN 'migrated'
                    ELSE schedule_source
                END
            """
        )
        conn.execute(
            """
            INSERT INTO planner_sync_meta (key, value, updated_at)
            VALUES ('schema_migration_version', ?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
            """,
            (PLANNER_SCHEMA_VERSION, now_utc_iso),
        )


def ensure_activity_schema(conn: sqlite3.Connection) -> None:
    """
    Additive, idempotent SQLite schema migration for Stage 11.3D.3 Activity Logs.
    Creates activity_sessions and activity_events tables with performance indexes.
    """
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS activity_sessions (
            session_id TEXT PRIMARY KEY,
            session_type TEXT NOT NULL,
            title TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'running',
            started_at TEXT NOT NULL,
            ended_at TEXT,
            duration_ms INTEGER,
            total_items INTEGER DEFAULT 0,
            succeeded_items INTEGER DEFAULT 0,
            failed_items INTEGER DEFAULT 0,
            cancelled_items INTEGER DEFAULT 0,
            uncertain_items INTEGER DEFAULT 0,
            summary TEXT,
            metadata_json TEXT
        );
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_act_sess_started ON activity_sessions(started_at DESC);")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_act_sess_type ON activity_sessions(session_type, started_at DESC);")

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS activity_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_id TEXT UNIQUE NOT NULL,
            created_at TEXT NOT NULL,
            category TEXT NOT NULL,
            severity TEXT NOT NULL DEFAULT 'info',
            title TEXT NOT NULL,
            description TEXT,
            session_id TEXT,
            clip_sha256 TEXT,
            clip_name TEXT,
            video_id TEXT,
            outcome TEXT,
            duration_ms INTEGER,
            details_json TEXT
        );
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_act_evt_created ON activity_events(created_at DESC, id DESC);")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_act_evt_session ON activity_events(session_id, id ASC);")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_act_evt_cat_sev ON activity_events(category, severity, created_at DESC);")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_act_evt_clip ON activity_events(clip_sha256, id DESC);")


def append_schedule_audit_log(
    item_kind: str,
    item_id: str,
    action: str,
    old_slot_utc: Optional[str] = None,
    new_slot_utc: Optional[str] = None,
    old_status: Optional[str] = None,
    new_status: Optional[str] = None,
    reason: Optional[str] = None,
    details: Optional[Dict[str, Any]] = None,
    conn: Optional[sqlite3.Connection] = None,
    db_path: Optional[Path] = None,
) -> None:
    """Appends an immutable scheduling audit entry and caps table growth at 500 rows."""
    now_utc_iso = format_utc_iso_canonical(datetime.now(timezone.utc))
    details_json = json.dumps(details, default=str) if details is not None else None

    def _write(c: sqlite3.Connection) -> None:
        c.execute(
            """
            INSERT INTO schedule_audit_log
                (item_kind, item_id, action, old_slot_utc, new_slot_utc, old_status, new_status, reason, details_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (item_kind, str(item_id), action, old_slot_utc, new_slot_utc, old_status, new_status, reason, details_json, now_utc_iso),
        )
        c.execute(
            """
            DELETE FROM schedule_audit_log
            WHERE id NOT IN (
                SELECT id FROM schedule_audit_log ORDER BY id DESC LIMIT ?
            )
            """,
            (AUDIT_LOG_MAX_ROWS,),
        )

    def _planner_event_title(act: str) -> str:
        mapping = {
            "reschedule": "Rescheduled clip",
            "unschedule": "Unscheduled clip",
            "smart_assign": "Assigned schedule slot",
            "day_override_update": "Updated daily schedule override",
            "day_override_delete": "Removed daily schedule override",
            "template_update": "Updated recurring schedule template",
            "block_add": "Added schedule block",
            "block_remove": "Removed schedule block",
        }
        return mapping.get((act or "").lower(), f"Updated schedule ({act.replace('_', ' ')})")

    if conn is not None:
        _write(conn)
        try:
            import activity_service
            activity_service.record_event_async(
                category="planner",
                severity="info",
                title=_planner_event_title(action),
                description=reason or f"{item_kind} {item_id} -> {new_slot_utc or new_status or action}",
                clip_sha256=(str(item_id) if item_kind == "queue" else None),
                outcome="success",
                details={"item_kind": item_kind, "item_id": str(item_id), "action": action, "old_slot_utc": old_slot_utc, "new_slot_utc": new_slot_utc},
                db_path=db_path,
                _force_async=True,
            )
        except Exception as _dbg_exc:
            logging.getLogger("ShortsUploader").debug("database.py:%d ignored %s", 2471, type(_dbg_exc).__name__)
        return

    local_conn = get_connection(db_path)
    try:
        with local_conn:
            _write(local_conn)
    finally:
        local_conn.close()
    try:
        import activity_service
        activity_service.record_event(
            category="planner",
            severity="info",
            title=_planner_event_title(action),
            description=reason or f"{item_kind} {item_id} -> {new_slot_utc or new_status or action}",
            clip_sha256=(str(item_id) if item_kind == "queue" else None),
            outcome="success",
            details={"item_kind": item_kind, "item_id": str(item_id), "action": action, "old_slot_utc": old_slot_utc, "new_slot_utc": new_slot_utc},
            db_path=db_path,
        )
    except Exception as _dbg_exc:
        logging.getLogger("ShortsUploader").debug("database.py:%d ignored %s", 2493, type(_dbg_exc).__name__)


def list_schedule_audit_log(limit: int = 50, db_path: Optional[Path] = None) -> List[Dict[str, Any]]:
    """Returns recent scheduling audit log entries newest-first."""
    conn = get_connection(db_path)
    try:
        rows = conn.execute(
            "SELECT * FROM schedule_audit_log ORDER BY id DESC LIMIT ?",
            (max(1, min(AUDIT_LOG_MAX_ROWS, int(limit))),),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def get_planner_meta(key: str, default: Optional[str] = None, db_path: Optional[Path] = None) -> Optional[str]:
    conn = get_connection(db_path)
    try:
        row = conn.execute("SELECT value FROM planner_sync_meta WHERE key = ?", (key,)).fetchone()
        return row[0] if row else default
    finally:
        conn.close()


def set_planner_meta(
    key: str,
    value: str,
    conn: Optional[sqlite3.Connection] = None,
    db_path: Optional[Path] = None,
) -> None:
    now_utc_iso = format_utc_iso_canonical(datetime.now(timezone.utc))

    def _write(c: sqlite3.Connection) -> None:
        c.execute(
            """
            INSERT INTO planner_sync_meta (key, value, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
            """,
            (key, str(value), now_utc_iso),
        )

    if conn is not None:
        _write(conn)
        return

    local_conn = get_connection(db_path)
    try:
        with local_conn:
            _write(local_conn)
    finally:
        local_conn.close()


def get_schedule_templates(db_path: Optional[Path] = None) -> List[Dict[str, Any]]:
    conn = get_connection(db_path)
    try:
        rows = conn.execute(
            "SELECT * FROM schedule_templates ORDER BY scope_type, day_of_week, id"
        ).fetchall()
        result: List[Dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            try:
                item["slots"] = json.loads(item["slots_json"])
            except Exception:
                item["slots"] = list(DEFAULT_PLANNER_SLOTS_IST)
            result.append(item)
        return result
    finally:
        conn.close()


def upsert_schedule_template(
    scope_type: str,
    slots_ist: List[str],
    day_of_week: int = -1,
    template_name: Optional[str] = None,
    daily_cap_override: Optional[int] = None,
    is_enabled: bool = True,
    db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    now_utc_iso = format_utc_iso_canonical(datetime.now(timezone.utc))
    name = template_name or f"{scope_type}:{day_of_week}"
    conn = get_connection(db_path)
    try:
        with conn:
            conn.execute(
                """
                INSERT INTO schedule_templates
                    (template_name, scope_type, day_of_week, slots_json, daily_cap_override, is_enabled, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(scope_type, day_of_week) DO UPDATE SET
                    template_name = excluded.template_name,
                    slots_json = excluded.slots_json,
                    daily_cap_override = excluded.daily_cap_override,
                    is_enabled = excluded.is_enabled,
                    updated_at = excluded.updated_at
                """,
                (
                    name,
                    scope_type,
                    int(day_of_week),
                    json.dumps(slots_ist),
                    int(daily_cap_override) if daily_cap_override is not None else None,
                    1 if is_enabled else 0,
                    now_utc_iso,
                    now_utc_iso,
                ),
            )
            append_schedule_audit_log(
                item_kind="template",
                item_id=f"{scope_type}:{day_of_week}",
                action="template_update",
                reason="Updated recurring schedule template",
                details={"slots": slots_ist, "daily_cap_override": daily_cap_override, "is_enabled": bool(is_enabled)},
                conn=conn,
            )
            row = conn.execute(
                "SELECT * FROM schedule_templates WHERE scope_type = ? AND day_of_week = ?",
                (scope_type, int(day_of_week)),
            ).fetchone()
            res = dict(row)
            res["slots"] = json.loads(res["slots_json"])
            return res
    finally:
        conn.close()


def get_schedule_day_overrides(
    start_date_ist: Optional[str] = None,
    end_date_ist: Optional[str] = None,
    db_path: Optional[Path] = None,
) -> Dict[str, Dict[str, Any]]:
    conn = get_connection(db_path)
    try:
        sql = "SELECT * FROM schedule_day_overrides"
        params: List[Any] = []
        if start_date_ist and end_date_ist:
            sql += " WHERE date_ist >= ? AND date_ist <= ?"
            params.extend([start_date_ist, end_date_ist])
        sql += " ORDER BY date_ist ASC"
        rows = conn.execute(sql, params).fetchall()
        out: Dict[str, Dict[str, Any]] = {}
        for r in rows:
            item = dict(r)
            try:
                item["slots"] = json.loads(item["slots_json"]) if item.get("slots_json") else []
            except Exception:
                item["slots"] = []
            out[item["date_ist"]] = item
        return out
    finally:
        conn.close()


def upsert_schedule_day_override(
    date_ist: str,
    mode: str = "custom",
    slots_ist: Optional[List[str]] = None,
    daily_cap_override: Optional[int] = None,
    reason: Optional[str] = None,
    db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    now_utc_iso = format_utc_iso_canonical(datetime.now(timezone.utc))
    slots_json = json.dumps(slots_ist or [])
    conn = get_connection(db_path)
    try:
        with conn:
            conn.execute(
                """
                INSERT INTO schedule_day_overrides
                    (date_ist, mode, slots_json, daily_cap_override, reason, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(date_ist) DO UPDATE SET
                    mode = excluded.mode,
                    slots_json = excluded.slots_json,
                    daily_cap_override = excluded.daily_cap_override,
                    reason = excluded.reason,
                    updated_at = excluded.updated_at
                """,
                (
                    date_ist,
                    mode,
                    slots_json,
                    int(daily_cap_override) if daily_cap_override is not None else None,
                    reason,
                    now_utc_iso,
                ),
            )
            append_schedule_audit_log(
                item_kind="template",
                item_id=date_ist,
                action="day_override_update",
                reason=reason or f"Day override mode={mode}",
                details={"mode": mode, "slots": slots_ist or [], "daily_cap_override": daily_cap_override},
                conn=conn,
            )
            row = conn.execute("SELECT * FROM schedule_day_overrides WHERE date_ist = ?", (date_ist,)).fetchone()
            res = dict(row)
            res["slots"] = json.loads(res["slots_json"]) if res.get("slots_json") else []
            return res
    finally:
        conn.close()


def delete_schedule_day_override(date_ist: str, db_path: Optional[Path] = None) -> bool:
    conn = get_connection(db_path)
    try:
        with conn:
            cur = conn.execute("DELETE FROM schedule_day_overrides WHERE date_ist = ?", (date_ist,))
            if cur.rowcount > 0:
                append_schedule_audit_log(
                    item_kind="template",
                    item_id=date_ist,
                    action="day_override_delete",
                    reason="Removed per-day override",
                    conn=conn,
                )
            return cur.rowcount > 0
    finally:
        conn.close()


def list_blocked_slots(db_path: Optional[Path] = None) -> List[Dict[str, Any]]:
    conn = get_connection(db_path)
    try:
        rows = conn.execute(
            "SELECT * FROM blocked_slots ORDER BY date_ist ASC, day_of_week ASC, slot_time_ist ASC, id ASC"
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def add_blocked_slot(
    block_scope: str,
    date_ist: str = "",
    slot_time_ist: str = "",
    day_of_week: int = -1,
    reason: Optional[str] = None,
    db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    now_utc_iso = format_utc_iso_canonical(datetime.now(timezone.utc))
    conn = get_connection(db_path)
    try:
        with conn:
            conn.execute(
                """
                INSERT INTO blocked_slots (block_scope, date_ist, day_of_week, slot_time_ist, reason, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(block_scope, date_ist, day_of_week, slot_time_ist) DO UPDATE SET
                    reason = excluded.reason
                """,
                (block_scope, date_ist or "", int(day_of_week), slot_time_ist or "", reason, now_utc_iso),
            )
            append_schedule_audit_log(
                item_kind="block",
                item_id=f"{block_scope}:{date_ist}:{day_of_week}:{slot_time_ist}",
                action="block_add",
                reason=reason or "Blocked slot/day added",
                conn=conn,
            )
            row = conn.execute(
                """
                SELECT * FROM blocked_slots
                WHERE block_scope = ? AND date_ist = ? AND day_of_week = ? AND slot_time_ist = ?
                """,
                (block_scope, date_ist or "", int(day_of_week), slot_time_ist or ""),
            ).fetchone()
            return dict(row)
    finally:
        conn.close()


def remove_blocked_slot(
    block_id: Optional[int] = None,
    block_scope: Optional[str] = None,
    date_ist: str = "",
    slot_time_ist: str = "",
    day_of_week: int = -1,
    db_path: Optional[Path] = None,
) -> bool:
    conn = get_connection(db_path)
    try:
        with conn:
            if block_id is not None:
                cur = conn.execute("DELETE FROM blocked_slots WHERE id = ?", (int(block_id),))
            elif block_scope is not None:
                cur = conn.execute(
                    """
                    DELETE FROM blocked_slots
                    WHERE block_scope = ? AND date_ist = ? AND day_of_week = ? AND slot_time_ist = ?
                    """,
                    (block_scope, date_ist or "", int(day_of_week), slot_time_ist or ""),
                )
            else:
                return False
            if cur.rowcount > 0:
                append_schedule_audit_log(
                    item_kind="block",
                    item_id=str(block_id if block_id is not None else f"{block_scope}:{date_ist}:{slot_time_ist}"),
                    action="block_remove",
                    reason="Removed slot/day block",
                    conn=conn,
                )
            return cur.rowcount > 0
    finally:
        conn.close()


def get_upload_record(identifier: str, db_path: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    """Fetches an uploads row by numeric id, video_id, or sha256."""
    conn = get_connection(db_path)
    try:
        ident = str(identifier).strip()
        if ident.isdigit():
            row = conn.execute("SELECT * FROM uploads WHERE id = ?", (int(ident),)).fetchone()
            if row:
                return dict(row)
        row = conn.execute(
            "SELECT * FROM uploads WHERE video_id = ? OR sha256 = ? ORDER BY id DESC LIMIT 1",
            (ident, ident),
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def update_upload_schedule_state(
    upload_id: int,
    status: Optional[str] = None,
    publish_at: Any = ...,
    youtube_publish_at: Any = ...,
    youtube_sync_state: Optional[str] = None,
    youtube_last_synced_at: Optional[str] = None,
    last_schedule_error: Any = ...,
    pending_target_publish_at: Any = ...,
    channel_id: Optional[str] = None,
    privacy_status: Optional[str] = None,
    db_path: Optional[Path] = None,
) -> bool:
    """Safely updates scheduling, visibility, & YouTube reconciliation columns on an uploads row."""
    conn = get_connection(db_path)
    try:
        with conn:
            sets: List[str] = []
            params: List[Any] = []
            if status is not None:
                sets.append("status = ?")
                params.append(status)
            if privacy_status is not None:
                sets.append("privacy_status = ?")
                params.append(str(privacy_status).strip().lower())
            if publish_at is not ...:
                sets.append("publish_at = ?")
                params.append(publish_at)
            if youtube_publish_at is not ...:
                sets.append("youtube_publish_at = ?")
                params.append(youtube_publish_at)
            if youtube_sync_state is not None:
                sets.append("youtube_sync_state = ?")
                params.append(youtube_sync_state)
            if youtube_last_synced_at is not None:
                sets.append("youtube_last_synced_at = ?")
                params.append(youtube_last_synced_at)
            if last_schedule_error is not ...:
                sets.append("last_schedule_error = ?")
                params.append(last_schedule_error)
            if pending_target_publish_at is not ...:
                sets.append("pending_target_publish_at = ?")
                params.append(pending_target_publish_at)
            if channel_id is not None:
                sets.append("channel_id = ?")
                params.append(channel_id)
            if not sets:
                return False
            params.append(int(upload_id))
            cur = conn.execute(
                f"UPDATE uploads SET {', '.join(sets)} WHERE id = ?",
                params,
            )
            return cur.rowcount > 0
    finally:
        conn.close()
