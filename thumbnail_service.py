"""
thumbnail_service.py - Video thumbnail retrieval, local disk caching, and fallback management.
Stores cached thumbnails in %LOCALAPPDATA%\\ShortsUploader\\thumbnails\\.
Ensures thread-safe downloads, bounded timeouts, local MP4 frame extraction, and zero credential exposure.

Fallback hierarchy:
1. Actual YouTube thumbnail (from cache or fetched via YouTube CDN).
2. Corresponding local MP4 frame extraction via Windows Shell / PySide6 when available.
3. Dark Stage 10 SVG placeholder (never permanently cached on disk to allow future retries).
"""

from collections import OrderedDict
from contextlib import contextmanager
import ctypes
from ctypes import wintypes
import logging
import os
from pathlib import Path
import re
import tempfile
import threading
import time
from typing import Dict, Optional, Tuple
import urllib.request

logger = logging.getLogger("ShortsUploader")

# Video ID validation: 10..16 base64/url-safe characters
VIDEO_ID_PATTERN = re.compile(r"^[a-zA-Z0-9_-]{10,16}$")

_MAX_TRACKED_IDS = 512

# Bounded LRU tracking maps storing [lock, refcount] so active/waiting locks are never evicted
_DOWNLOAD_LOCKS: "OrderedDict[str, list]" = OrderedDict()
_EXTRACT_LOCKS: "OrderedDict[str, list]" = OrderedDict()
_META_LOCK = threading.Lock()

# Provenance tracking: records timestamp of last YouTube CDN check per video_id
_LAST_REMOTE_ATTEMPT: "OrderedDict[str, float]" = OrderedDict()
_REMOTE_RETRY_INTERVAL = 300.0  # 5 minutes bounded refresh interval


class _DynamicConcurrencyGate:
    """Bounded concurrency gate that safely adapts when performance_mode changes."""

    def __init__(self, initial_limit: int = 2):
        self._cond = threading.Condition()
        self._active = 0
        self._limit = max(1, min(4, int(initial_limit)))

    def acquire_with_limit(self, limit: int) -> None:
        clamped = max(1, min(4, int(limit)))
        with self._cond:
            self._limit = clamped
            while self._active >= self._limit:
                self._cond.wait()
            self._active += 1

    def release(self) -> None:
        with self._cond:
            self._active = max(0, self._active - 1)
            self._cond.notify_all()


_EXTRACT_GATE = _DynamicConcurrencyGate(2)

# Verified cache dir memoization keyed by (LOCALAPPDATA, HOME)
_CACHE_DIR_LOCK = threading.Lock()
_VERIFIED_CACHE_DIR: Optional[Tuple[str, str, Path]] = None


@contextmanager
def _acquire_key_lock(store: "OrderedDict[str, list]", key: str):
    """Acquires a per-key lock while pinning its refcount so active/waiting locks are never evicted."""
    with _META_LOCK:
        entry = store.get(key)
        if entry is None:
            entry = [threading.Lock(), 0]
            store[key] = entry
        else:
            store.move_to_end(key)
        entry[1] += 1
        if len(store) > _MAX_TRACKED_IDS:
            for ev_key in list(store.keys()):
                if len(store) <= _MAX_TRACKED_IDS:
                    break
                ev_lock, ev_refs = store[ev_key]
                if ev_refs == 0 and not ev_lock.locked():
                    del store[ev_key]
        lock = entry[0]
    try:
        with lock:
            yield
    finally:
        with _META_LOCK:
            cur = store.get(key)
            if cur is entry:
                cur[1] = max(0, cur[1] - 1)


def _record_remote_attempt(video_id: str, ts: float) -> None:
    with _META_LOCK:
        _LAST_REMOTE_ATTEMPT[video_id] = ts
        _LAST_REMOTE_ATTEMPT.move_to_end(video_id)
        while len(_LAST_REMOTE_ATTEMPT) > _MAX_TRACKED_IDS:
            _LAST_REMOTE_ATTEMPT.popitem(last=False)


def _get_remote_attempt(video_id: str) -> float:
    with _META_LOCK:
        return float(_LAST_REMOTE_ATTEMPT.get(video_id, 0.0))


def _get_extract_limit() -> int:
    try:
        import settings_service
        prof = settings_service.get_performance_profile()
        return max(1, min(4, int(prof.get("thumb_concurrency", 2))))
    except Exception:
        return 2

# Windows COM / Shell definitions for native frame extraction
class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_byte * 8),
    ]

class _SIZE(ctypes.Structure):
    _fields_ = [("cx", wintypes.LONG), ("cy", wintypes.LONG)]

class _IShellItemImageFactoryVtbl(ctypes.Structure):
    pass

class _IShellItemImageFactory(ctypes.Structure):
    _fields_ = [("lpVtbl", ctypes.POINTER(_IShellItemImageFactoryVtbl))]

_GetImageProto = ctypes.WINFUNCTYPE(
    ctypes.c_long,
    ctypes.POINTER(_IShellItemImageFactory),
    _SIZE,
    wintypes.DWORD,
    ctypes.POINTER(wintypes.HBITMAP),
)

_IShellItemImageFactoryVtbl._fields_ = [
    ("QueryInterface", ctypes.c_void_p),
    ("AddRef", ctypes.c_void_p),
    ("Release", ctypes.WINFUNCTYPE(wintypes.ULONG, ctypes.POINTER(_IShellItemImageFactory))),
    ("GetImage", _GetImageProto),
]

_IID_IShellItemImageFactory = _GUID(
    0xBCC18B79,
    0xBA16,
    0x442F,
    (ctypes.c_byte * 8)(0x80, 0xC4, 0x8A, 0x59, 0xC3, 0x0C, 0x46, 0x3B),
)


def get_thumbnail_cache_dir() -> Path:
    """Returns the persistent thumbnail cache directory, falling back to tempdir if inaccessible."""
    global _VERIFIED_CACHE_DIR
    base_dir = os.environ.get("LOCALAPPDATA") or ""
    home_str = str(Path.home())
    with _CACHE_DIR_LOCK:
        if _VERIFIED_CACHE_DIR is not None:
            k_local, k_home, cached_path = _VERIFIED_CACHE_DIR
            if k_local == base_dir and k_home == home_str and cached_path.is_dir():
                return cached_path

    if base_dir:
        cache_dir = Path(base_dir) / "ShortsUploader" / "thumbnails"
    else:
        cache_dir = Path.home() / ".ShortsUploader" / "thumbnails"

    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        test_file = cache_dir / ".write_test"
        test_file.touch()
        test_file.unlink(missing_ok=True)
        with _CACHE_DIR_LOCK:
            _VERIFIED_CACHE_DIR = (base_dir, home_str, cache_dir)
        return cache_dir
    except (OSError, PermissionError):
        fallback_dir = Path(tempfile.gettempdir()) / "ShortsUploader" / "thumbnails"
        fallback_dir.mkdir(parents=True, exist_ok=True)
        with _CACHE_DIR_LOCK:
            _VERIFIED_CACHE_DIR = (base_dir, home_str, fallback_dir)
        return fallback_dir


def is_valid_image(data: bytes) -> Optional[str]:
    """Validates image magic bytes. Returns mimetype or None."""
    if len(data) < 16:
        return None
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"RIFF") and b"WEBP" in data[8:16]:
        return "image/webp"
    return None


def get_placeholder_svg(title: str = "Video") -> bytes:
    """Returns a clean dark Stage 10 placeholder thumbnail SVG."""
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" width="120" height="68" viewBox="0 0 120 68" fill="none">'
        '<rect width="120" height="68" rx="8" fill="#141417"/>'
        '<rect x="0.5" y="0.5" width="119" height="67" rx="7.5" stroke="#222228"/>'
        '<circle cx="60" cy="34" r="16" fill="#1a1a1f" stroke="#222228"/>'
        '<polygon points="56,26 68,34 56,42" fill="#e50914"/>'
        '</svg>'
    )
    return svg.encode("utf-8")


def get_cached_thumbnail(video_id: str) -> Optional[Tuple[bytes, str]]:
    """Checks the local disk cache for an existing genuine YouTube thumbnail."""
    cache_dir = get_thumbnail_cache_dir()
    for ext, mime in [(".jpg", "image/jpeg"), (".png", "image/png"), (".webp", "image/webp")]:
        candidate = cache_dir / f"{video_id}{ext}"
        if candidate.is_file():
            try:
                data = candidate.read_bytes()
                validated_mime = is_valid_image(data)
                # Genuine thumbnail check: exclude tiny placeholders (< 1500 bytes)
                if validated_mime and len(data) > 1500:
                    try:
                        os.utime(candidate, None)
                    except OSError:
                        pass
                    return data, validated_mime
            except OSError:
                pass
    return None


def get_cached_local_frame(video_id: str) -> Optional[Tuple[bytes, str]]:
    """Checks disk cache for previously extracted local video frame."""
    cache_dir = get_thumbnail_cache_dir()
    frame_file = cache_dir / f"{video_id}_frame.jpg"
    if frame_file.is_file():
        try:
            data = frame_file.read_bytes()
            mime = is_valid_image(data)
            if mime and len(data) > 1000:
                try:
                    os.utime(frame_file, None)
                except OSError:
                    pass
                return data, mime
        except OSError:
            pass
    return None


_CACHE_LIMIT_LOCK = threading.Lock()
_TRACKED_CACHE_BYTES: Optional[int] = None
_LAST_CACHE_AUDIT_TS: float = 0.0
_THUMB_CACHE_SUFFIXES = (".jpg", ".jpeg", ".png", ".webp")


def _is_app_owned_cache_file(entry: Path) -> bool:
    if not entry.is_file():
        return False
    return entry.suffix.lower() in _THUMB_CACHE_SUFFIXES


def _get_active_lock_keys() -> set[str]:
    active: set[str] = set()
    for registry in (_EXTRACT_LOCKS, _DOWNLOAD_LOCKS):
        with _META_LOCK:
            for k, (_lk, refs) in registry.items():
                if refs > 0 or _lk.locked():
                    active.add(k)
    return active


def _cache_entry_key(entry: Path) -> str:
    stem = entry.stem
    if stem.endswith("_frame"):
        return stem[:-6]
    return stem


def _get_configured_cache_limit_mb(db_path: Optional[Path] = None) -> Tuple[int, bool]:
    """Returns (max_mb, is_low_resource) without circular imports."""
    try:
        import database
        raw_lim = database.get_setting("thumbnail_cache_max_mb", default="250", db_path=db_path)
        lim = max(50, min(2048, int(raw_lim)))
    except Exception:
        lim = 250
    try:
        import database
        perf = str(database.get_setting("performance_mode", default="balanced", db_path=db_path) or "balanced").strip().lower()
        is_low = perf == "low_resource"
    except Exception:
        is_low = False
    return lim, is_low


def enforce_thumbnail_cache_limit(
    max_mb: Optional[int] = None,
    *,
    cache_dir: Optional[Path] = None,
    active_keys: Optional[set[str]] = None,
    force_scan: bool = False,
    db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Enforces `thumbnail_cache_max_mb` using LRU eviction on app-owned thumbnail cache files.
    - Avoids scanning the entire cache directory on every request via tracked size & 60s audit interval.
    - Never deletes thumbnails currently being read/written (active lock keys or `active_keys`).
    - Never touches files outside `cache_dir` or non-thumbnail files.
    """
    global _TRACKED_CACHE_BYTES, _LAST_CACHE_AUDIT_TS
    target_dir = cache_dir or get_thumbnail_cache_dir()
    cfg_mb, is_low = _get_configured_cache_limit_mb(db_path=db_path)
    limit_mb = max(1, int(max_mb)) if max_mb is not None else cfg_mb
    limit_bytes = limit_mb * 1024 * 1024
    now = time.monotonic()
    audit_interval = 120.0 if is_low else 60.0

    with _CACHE_LIMIT_LOCK:
        if (
            not force_scan
            and _TRACKED_CACHE_BYTES is not None
            and _TRACKED_CACHE_BYTES <= limit_bytes
            and (now - _LAST_CACHE_AUDIT_TS) < audit_interval
        ):
            return {
                "scanned": False,
                "total_bytes": _TRACKED_CACHE_BYTES,
                "limit_bytes": limit_bytes,
                "evicted_files": 0,
                "evicted_bytes": 0,
            }

        if not target_dir.exists() or not target_dir.is_dir():
            _TRACKED_CACHE_BYTES = 0
            _LAST_CACHE_AUDIT_TS = now
            return {
                "scanned": True,
                "total_bytes": 0,
                "limit_bytes": limit_bytes,
                "evicted_files": 0,
                "evicted_bytes": 0,
            }

        entries: list[tuple[float, int, Path]] = []
        total_bytes = 0
        for entry in target_dir.iterdir():
            if not _is_app_owned_cache_file(entry):
                continue
            try:
                st = entry.stat()
                total_bytes += st.st_size
                entries.append((min(st.st_atime, st.st_mtime), st.st_size, entry))
            except OSError:
                continue

        evicted_files = 0
        evicted_bytes = 0
        if total_bytes > limit_bytes:
            protected = _get_active_lock_keys()
            if active_keys:
                protected.update(active_keys)
            entries.sort(key=lambda item: item[0])  # oldest LRU first
            for _ts, sz, entry in entries:
                if total_bytes <= limit_bytes:
                    break
                if _cache_entry_key(entry) in protected:
                    continue
                try:
                    entry.unlink()
                    total_bytes = max(0, total_bytes - sz)
                    evicted_files += 1
                    evicted_bytes += sz
                except OSError:
                    continue

        _TRACKED_CACHE_BYTES = total_bytes
        _LAST_CACHE_AUDIT_TS = now
        return {
            "scanned": True,
            "total_bytes": total_bytes,
            "limit_bytes": limit_bytes,
            "evicted_files": evicted_files,
            "evicted_bytes": evicted_bytes,
        }


def fetch_remote_thumbnail(video_id: str, timeout: float = 4.0) -> Optional[Tuple[bytes, str]]:
    """
    Fetches thumbnail from YouTube CDN endpoints with strict timeout and validation.
    Guarantees that 404s, errors, or YouTube's 120x90 empty placeholders are NOT returned.
    """
    if os.environ.get("SHORTSUPLOADER_STRICT_ISOLATION") == "1" or os.environ.get("SHORTSUPLOADER_ISOLATED_TEST") == "1":
        return None
    headers = {"User-Agent": "DexPort/12.7B (Windows NT 10.0; Win64; x64)"}
    urls = [
        f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg",
        f"https://i.ytimg.com/vi/{video_id}/mqdefault.jpg",
        f"https://i.ytimg.com/vi/{video_id}/default.jpg",
    ]

    for url in urls:
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                if resp.status == 200:
                    data = resp.read()
                    mime = is_valid_image(data)
                    # YouTube's empty slate/no-thumb placeholder is typically ~1097 bytes
                    if mime and len(data) > 1600:
                        return data, mime
        except Exception:
            continue

    return None


def extract_local_mp4_frame(mp4_path: Path, width: int = 320, height: int = 180) -> Optional[bytes]:
    """
    Lightweight video frame extraction using Windows Shell IShellItemImageFactory and PySide6 QImage.
    Guarantees balanced COM CoInitialize/CoUninitialize, deterministic COM Release & GDI DeleteObject
    cleanup on all paths, and bounded concurrency via performance profile semaphore.
    """
    if not mp4_path.is_file():
        return None

    limit = _get_extract_limit()
    com_initialized = False
    ole32 = None
    psiif = ctypes.POINTER(_IShellItemImageFactory)()
    hbitmap = wintypes.HBITMAP()
    qimg = None
    buf = None

    _EXTRACT_GATE.acquire_with_limit(limit)
    try:
        try:
            from PySide6.QtCore import QBuffer, QIODevice
            from PySide6.QtGui import QImage

            shell32 = ctypes.windll.shell32
            ole32 = ctypes.windll.ole32
            hr_com = ole32.CoInitialize(None)
            # Only S_OK (0) or S_FALSE (1) own a COM init reference; RPC_E_CHANGED_MODE must not CoUninitialize
            com_initialized = hr_com in (0, 1)

            hr = shell32.SHCreateItemFromParsingName(
                str(mp4_path),
                None,
                ctypes.byref(_IID_IShellItemImageFactory),
                ctypes.byref(psiif),
            )

            if hr != 0 or not psiif:
                return None

            sz = _SIZE(width, height)
            # SIIGBF_RESIZETOFIT = 0x00
            hr_img = psiif.contents.lpVtbl.contents.GetImage(psiif, sz, 0, ctypes.byref(hbitmap))
            if hr_img != 0 or not hbitmap.value:
                return None

            qimg = QImage.fromHBITMAP(hbitmap.value)
            if qimg.isNull():
                return None

            buf = QBuffer()
            buf.open(QIODevice.WriteOnly)
            qimg.save(buf, "JPEG", 85)
            jpeg_bytes = bytes(buf.data())
            return jpeg_bytes if len(jpeg_bytes) > 500 else None

        except Exception as e:
            logger.debug(f"[THUMBNAIL] Frame extraction failed for '{mp4_path.name}': {e}")
            return None
        finally:
            if buf is not None:
                try:
                    buf.close()
                except Exception:
                    pass
                buf = None
            qimg = None
            if hbitmap.value:
                try:
                    ctypes.windll.gdi32.DeleteObject(hbitmap)
                except Exception:
                    pass
                hbitmap = wintypes.HBITMAP()
            if psiif:
                try:
                    psiif.contents.lpVtbl.contents.Release(psiif)
                except Exception:
                    pass
                psiif = ctypes.POINTER(_IShellItemImageFactory)()
            if com_initialized and ole32 is not None:
                try:
                    ole32.CoUninitialize()
                except Exception:
                    pass
    finally:
        _EXTRACT_GATE.release()


def extract_and_cache_local_frame(
    cache_key: str,
    mp4_path: Path,
    width: int = 320,
    height: int = 180,
) -> Optional[bytes]:
    """Single-flight deduplicated local frame extraction + disk cache write."""
    with _acquire_key_lock(_EXTRACT_LOCKS, cache_key):
        cached = get_cached_local_frame(cache_key)
        if cached:
            return cached[0]
        frame_bytes = extract_local_mp4_frame(mp4_path, width=width, height=height)
        if frame_bytes:
            cache_dir = get_thumbnail_cache_dir()
            frame_file = cache_dir / f"{cache_key}_frame.jpg"
            try:
                frame_file.write_bytes(frame_bytes)
                global _TRACKED_CACHE_BYTES
                with _CACHE_LIMIT_LOCK:
                    if _TRACKED_CACHE_BYTES is not None:
                        _TRACKED_CACHE_BYTES += len(frame_bytes)
                enforce_thumbnail_cache_limit(cache_dir=cache_dir, active_keys={cache_key})
            except OSError:
                pass
        return frame_bytes


def find_local_clip_path(video_id: str, db_path: Optional[Path] = None) -> Optional[Path]:
    """Finds the local MP4 file corresponding to video_id in the database or storage directories."""
    import database
    target_db = db_path or database.get_default_db_path()
    file_path_str: Optional[str] = None

    search_dirs = []
    if target_db.is_file():
        conn = None
        try:
            conn = database.get_connection(target_db, readonly=True)
            cur = conn.cursor()
            cur.execute("SELECT file_path FROM uploads WHERE video_id = ? LIMIT 1", (video_id,))
            row = cur.fetchone()
            if not row:
                cur.execute("SELECT file_path FROM queue WHERE video_id = ? LIMIT 1", (video_id,))
                row = cur.fetchone()
            if row and row[0]:
                file_path_str = row[0]
                if not Path(file_path_str).is_file():
                    cur.execute(
                        "SELECT key, value FROM settings WHERE key IN ('pending_folder', 'uploaded_folder', 'failed_folder', 'rejected_folder')"
                    )
                    for _k, val in cur.fetchall():
                        if val and str(val).strip():
                            search_dirs.append(Path(str(val).strip()))
        except Exception:
            pass
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    if file_path_str:
        p = Path(file_path_str)
        if p.is_file():
            return p
        # Check configured or standard locations by basename
        search_dirs.extend([
            Path(os.environ.get("SHORTSUPLOADER_PENDING_DIR", r"D:\YouTube\Pending")),
            Path(os.environ.get("SHORTSUPLOADER_UPLOADED_DIR", r"D:\YouTube\Uploaded")),
        ])
        if os.environ.get("SHORTSUPLOADER_ISOLATED_TEST") != "1":
            search_dirs.append(Path(r"D:\YouTube"))
        for folder in search_dirs:
            alt = folder / p.name
            if alt.is_file():
                return alt

    return None


def get_thumbnail_for_video(
    video_id: str,
    local_file_path: Optional[Path] = None,
    db_path: Optional[Path] = None,
) -> Tuple[bytes, str]:
    """
    Main entry point for thumbnail retrieval adhering strictly to the agreed fallback hierarchy:
    1. Actual YouTube thumbnail (from cache or remote YouTube CDN).
    2. Local MP4 frame extraction (if YouTube thumbnail unavailable and local file exists).
    3. Clean dark SVG placeholder (never cached to disk; allows subsequent retry).
    """
    if not video_id or not VIDEO_ID_PATTERN.match(video_id):
        return get_placeholder_svg(), "image/svg+xml"

    # Step 1: Check existing genuine YouTube thumbnail cache (permanent, verified)
    cached = get_cached_thumbnail(video_id)
    if cached:
        return cached

    # Step 2: Check if local MP4 frame was already cached
    cached_frame = get_cached_local_frame(video_id)

    # Check remote attempt throttle so missing remote thumbnails are not re-queried on every render
    now_ts = time.time()
    last_check = _get_remote_attempt(video_id)
    should_check_remote = (now_ts - last_check) > _REMOTE_RETRY_INTERVAL

    if should_check_remote:
        with _acquire_key_lock(_DOWNLOAD_LOCKS, video_id):
            # Re-check cache inside lock
            cached = get_cached_thumbnail(video_id)
            if cached:
                return cached

            _record_remote_attempt(video_id, time.time())
            remote_result = fetch_remote_thumbnail(video_id)
            if remote_result:
                data, mime = remote_result
                ext = ".jpg" if mime == "image/jpeg" else (".png" if mime == "image/png" else ".webp")
                cache_file = get_thumbnail_cache_dir() / f"{video_id}{ext}"
                try:
                    cache_file.write_bytes(data)
                    enforce_thumbnail_cache_limit()
                except OSError:
                    pass
                return data, mime

    # Step 3: Return cached local frame if available
    if cached_frame:
        return cached_frame

    # Locate and extract frame from local MP4 file (single-flight deduplicated)
    mp4_target = local_file_path or find_local_clip_path(video_id, db_path=db_path)
    if mp4_target and mp4_target.is_file():
        frame_bytes = extract_and_cache_local_frame(video_id, mp4_target)
        if frame_bytes:
            return frame_bytes, "image/jpeg"

    # Step 4: Graceful dark placeholder fallback (never saved to disk so future retries can succeed)
    return get_placeholder_svg(video_id), "image/svg+xml"
