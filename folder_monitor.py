"""
folder_monitor.py - Background thread-safe folder monitoring service for ShortsUploader.
Monitors configured Pending directory (D:\\YouTube\\Pending) every 5 seconds.
Auto-registers complete new MP4 clips into Upload Queue with duplicate detection.
Never auto-prepares, never auto-approves, and never uploads clips.
"""

import logging
import os
import threading
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Set, Tuple

# Indian Standard Time (UTC+5:30)
IST = timezone(timedelta(hours=5, minutes=30))
logger = logging.getLogger("ShortsUploader")

# Shared re-entrant scan lock to prevent concurrent manual scans and background monitor scans
SCAN_LOCK = threading.RLock()


class FolderMonitoringService:
    """
    Lightweight, thread-safe background folder monitor for the Pending clips directory.
    - Scans every 5 seconds while active.
    - Immediate scan upon activation.
    - File stability check: requires size & mtime stability across intervals.
    - Zero repeat hashing of unchanged files.
    - Safe stop on shutdown.
    """

    def __init__(
        self,
        pending_dir: Optional[Any] = None,
        db_path: Optional[Path] = None,
        scan_interval: float = 5.0,
        scan_func: Optional[Callable[..., Dict[str, Any]]] = None,
    ):
        self._pending_dir_val = pending_dir
        self.db_path = db_path
        self.scan_interval = max(0.1, float(scan_interval))
        self._scan_func = scan_func

        self._thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._wakeup_event = threading.Event()
        self._state_lock = threading.Lock()
        self._is_running = False

        # Caching of processed file signatures to prevent repeated hashing
        # path_str -> (size, mtime)
        self._known_signatures: Dict[str, Tuple[int, float]] = {}

        # Observation tracking for stability detection of in-progress copies
        # path_str -> (size, mtime, first_seen_timestamp)
        self._unstable_observations: Dict[str, Tuple[int, float, float]] = {}

        # Metrics
        self._last_scan_time: Optional[str] = None
        self._scanned_total = 0
        self._imported_total = 0

    @property
    def pending_dir(self) -> Path:
        """Resolves the active target pending directory dynamically."""
        if callable(self._pending_dir_val):
            res = self._pending_dir_val()
            return Path(res) if res else Path(r"D:\YouTube\Pending")
        if self._pending_dir_val:
            return Path(self._pending_dir_val)
        return Path(r"D:\YouTube\Pending")

    def is_active(self) -> bool:
        """Returns True if the background monitoring thread is active and running."""
        with self._state_lock:
            return self._is_running and self._thread is not None and self._thread.is_alive()

    def set_scan_interval(self, scan_interval: float) -> float:
        """Updates the periodic scan interval (seconds) and wakes the wait loop if active."""
        new_val = max(0.1, float(scan_interval))
        with self._state_lock:
            self.scan_interval = new_val
            if self._is_running:
                self._wakeup_event.set()
        return new_val

    def start(self, immediate_scan: bool = True) -> bool:
        """
        Starts the background monitoring service.
        Thread-safe and idempotent.
        """
        with self._state_lock:
            if self._is_running and self._thread is not None and self._thread.is_alive():
                return True

            self._stop_event.clear()
            self._wakeup_event.clear()
            self._is_running = True

            self._thread = threading.Thread(
                target=self._run_loop,
                name="FolderMonitorWorker",
                daemon=True,
            )
            self._thread.start()
            logger.info(f"[MONITOR] Background folder monitoring STARTED for: {self.pending_dir}")

        # Perform immediate initial scan outside _state_lock so stop()/is_active() never block
        if immediate_scan:
            try:
                self._execute_scan_cycle(initial=True)
            except Exception as e:
                logger.warning(f"[MONITOR] Initial scan error: {e}")
        return True

    def stop(self, timeout: float = 3.0) -> bool:
        """
        Stops the background monitoring service safely.
        Thread-safe and idempotent.
        """
        with self._state_lock:
            if not self._is_running:
                return True

            self._stop_event.set()
            self._wakeup_event.set()
            thread = self._thread
            self._is_running = False

        if thread and thread.is_alive():
            thread.join(timeout=timeout)

        logger.info("[MONITOR] Background folder monitoring STOPPED.")
        return True

    def _run_loop(self):
        """Worker thread main loop."""
        while not self._stop_event.is_set():
            # Wait for scan_interval or until stop_event / interval update is signaled
            woke = self._wakeup_event.wait(timeout=self.scan_interval)
            if self._stop_event.is_set():
                break
            if woke:
                self._wakeup_event.clear()
                continue

            try:
                self._execute_scan_cycle()
            except Exception as e:
                logger.error(f"[MONITOR] Unexpected error in folder monitoring cycle: {e}")

    def _execute_scan_cycle(self, initial: bool = False):
        """Executes a single thread-safe scan cycle over the pending directory."""
        if not self.pending_dir.exists():
            try:
                self.pending_dir.mkdir(parents=True, exist_ok=True)
            except OSError:
                return

        # Acquire shared scan lock (non-blocking: skip cycle if manual scan is currently running)
        acquired = SCAN_LOCK.acquire(blocking=False)
        if not acquired:
            return

        try:
            now_dt = datetime.now(IST)
            self._last_scan_time = now_dt.strftime("%Y-%m-%d %H:%M:%S IST")

            # If custom scan function is provided (e.g. from app.py), delegate
            if self._scan_func:
                res = self._scan_func(pending_dir=self.pending_dir, db_path=self.db_path)
                imported_count = res.get("imported_count", 0)
                scanned_count = res.get("scanned_total", 0)
                self._scanned_total += scanned_count
                self._imported_total += imported_count
                if imported_count > 0:
                    logger.info(f"[MONITOR] Auto-registered {imported_count} new clip(s) from {self.pending_dir}")
                return

            # Default native folder scan
            candidates = [
                p for p in self.pending_dir.iterdir()
                if p.is_file() and p.suffix.lower() in (".mp4", ".mov", ".mkv", ".webm")
            ]
            self._scanned_total += len(candidates)

            # Lazy import database methods to avoid circular dependencies
            import database
            new_imports = 0

            for p in candidates:
                p_str = str(p.resolve())

                # Check if file is completely written and stable
                try:
                    stat = p.stat()
                    size = stat.st_size
                    mtime = stat.st_mtime
                except OSError:
                    continue

                if size == 0:
                    continue

                # Check if file has already been verified unchanged
                known = self._known_signatures.get(p_str)
                if known and known[0] == size and known[1] == mtime:
                    continue

                # Stability check: verify age and check if file is actively being copied
                age = time.time() - mtime
                if age < 2.0:
                    obs = self._unstable_observations.get(p_str)
                    if not obs or obs[0] != size or obs[1] != mtime:
                        self._unstable_observations[p_str] = (size, mtime, time.time())
                        continue

                # Attempt non-exclusive read test
                try:
                    with open(p, "rb") as f:
                        _ = f.read(1024)
                except (IOError, OSError, PermissionError):
                    # Locked or still being written; retry next cycle
                    continue

                # File is stable: check duplicate & enqueue
                try:
                    file_hash = database.compute_sha256(p)
                    dup = database.check_duplicate(p, db_path=self.db_path, file_hash=file_hash)
                    if dup:
                        self._known_signatures[p_str] = (size, mtime)
                        continue

                    # Register into queue (starts in 'pending' status; never auto-prepares or auto-approves)
                    item = database.enqueue_clip(p, db_path=self.db_path, file_hash=file_hash)
                    if item:
                        new_imports += 1
                        self._known_signatures[p_str] = (size, mtime)
                        self._unstable_observations.pop(p_str, None)
                        try:
                            import activity_service
                            activity_service.record_event(
                                category="folder_monitor",
                                severity="info",
                                title=f"Detected clip: {p.name}",
                                description="New video clip imported into Upload Queue.",
                                clip_sha256=item.get("sha256"),
                                clip_name=p.name,
                                outcome="info",
                                details={"size_bytes": size},
                                db_path=self.db_path,
                            )
                        except Exception:
                            pass

                except Exception as ex:
                    logger.warning(f"[MONITOR] Error enqueuing '{p.name}': {ex}")

            self._imported_total += new_imports
            if new_imports > 0:
                logger.info(f"[MONITOR] Auto-registered {new_imports} new clip(s) into queue.")

            # Prune removed files and cap cache sizes to bound long-running memory usage
            active_paths = {str(p.resolve()) for p in candidates}
            for stale_k in [k for k in self._known_signatures if k not in active_paths]:
                self._known_signatures.pop(stale_k, None)
            for stale_u in [k for k in self._unstable_observations if k not in active_paths]:
                self._unstable_observations.pop(stale_u, None)
            while len(self._known_signatures) > 5000:
                self._known_signatures.pop(next(iter(self._known_signatures)))
            while len(self._unstable_observations) > 5000:
                self._unstable_observations.pop(next(iter(self._unstable_observations)))

        finally:
            SCAN_LOCK.release()

    def get_status(self) -> Dict[str, Any]:
        """Returns the current status dictionary of the monitoring service."""
        return {
            "active": self.is_active(),
            "pending_dir": str(self.pending_dir),
            "scan_interval": self.scan_interval,
            "last_scan": self._last_scan_time,
            "scanned_total": self._scanned_total,
            "imported_total": self._imported_total,
        }
