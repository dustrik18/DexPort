"""
automation.py - Automated Folder Monitoring, Scheduling & Upload Pipeline

Features:
- Monitors D:\\YouTube\\Pending automatically for completed MP4 clips.
- Waits for file downloads/copies to finish before processing.
- Uses SHA-256 and SQLite to detect duplicates and prevent re-uploads.
- Generates Gemini metadata only once per clip and caches it persistently.
- Maintains a persistent queue that survives application restarts.
- Enforces a maximum of 10 uploads per day, spaced evenly in Indian Standard Time (IST).
- Defaults to DRY-RUN mode and MANUAL APPROVAL mode (auto-upload disabled by default).
- Moves successfully uploaded files to D:\\YouTube\\Uploaded.
- Moves permanently failed files to D:\\YouTube\\Failed with safe retry limits.
- Detects if a video was already published to YouTube before retrying to prevent duplicates on crashes.
- Pauses on YouTube API quota exhaustion or authorization expiration instead of looping.
- Prevents multiple uploader instances from running simultaneously via Windows file locking.
- Lightweight, low CPU/RAM footprint with cloud Gemini inference only.
"""

import logging
import argparse
import json
import msvcrt
import os
import shutil
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from dotenv import load_dotenv
from googleapiclient.errors import HttpError

from database import (
    cache_metadata,
    check_duplicate,
    compute_sha256,
    enqueue_clip,
    get_cached_metadata,
    get_connection,
    get_queue_item,
    list_queue,
    record_upload,
    recover_stuck_uploading_records,
    store_cached_metadata,
    update_queue_schedule,
    update_queue_status,
)
from logger import IST, logger
from scheduler import (
    MAX_UPLOADS_PER_DAY,
    find_next_available_slot,
    get_now_ist,
    is_slot_due,
    parse_ist_time,
)
from test_gemini import (
    DEFAULT_FALLBACK_MODELS,
    DEFAULT_PRIMARY_MODEL,
    PROMPT_VERSION,
    analyze_video_with_fallbacks,
)
from youtube_auth import get_authorized_channel, get_youtube_client
from youtube_upload import (
    ReconciliationResult,
    build_shorts_metadata,
    check_channel_upload_reconciliation,
    perform_resumable_upload,
)

PROJECT_DIR = Path(__file__).resolve().parent
LOCK_FILE = PROJECT_DIR / "uploader.lock"

# Default directories
DEFAULT_PENDING_DIR = Path(r"D:\YouTube\Pending")
DEFAULT_UPLOADED_DIR = Path(r"D:\YouTube\Uploaded")
DEFAULT_FAILED_DIR = Path(r"D:\YouTube\Failed")


class SingleInstanceLock:
    """Ensures only one instance of the automation service runs at a time on Windows."""

    def __init__(self, lock_path: Path = LOCK_FILE):
        self.lock_path = lock_path
        self.file_handle = None

    def acquire(self) -> bool:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self.file_handle = open(self.lock_path, "a+")
            msvcrt.locking(self.file_handle.fileno(), msvcrt.LK_NBLCK, 1)
            self.file_handle.seek(0)
            self.file_handle.truncate()
            self.file_handle.write(f"PID={os.getpid()}\nSTART={datetime.now(IST).strftime('%Y-%m-%d %H:%M:%S IST')}\n")
            self.file_handle.flush()
            return True
        except (IOError, OSError):
            return False

    def release(self) -> None:
        if self.file_handle:
            try:
                msvcrt.locking(self.file_handle.fileno(), msvcrt.LK_UNLCK, 1)
                self.file_handle.close()
            except Exception as _dbg_exc:
                logging.getLogger("ShortsUploader").debug("automation.py:%d ignored %s", 105, type(_dbg_exc).__name__)
            try:
                self.lock_path.unlink(missing_ok=True)
            except Exception as _dbg_exc:
                logging.getLogger("ShortsUploader").debug("automation.py:%d ignored %s", 109, type(_dbg_exc).__name__)


def is_file_download_complete(file_path: Path, wait_seconds: float = 3.0) -> bool:
    """
    Checks if a file in the Pending folder has completely finished writing.
    - Excludes temporary download extension artifacts (.tmp, .crdownload, .part).
    - Verifies file size stabilization across wait_seconds.
    - Verifies that the file is not locked by another process.
    """
    temp_extensions = {".crdownload", ".part", ".tmp", ".downloading"}
    if any(file_path.name.lower().endswith(ext) for ext in temp_extensions):
        return False

    if not file_path.exists():
        return False

    try:
        size1 = file_path.stat().st_size
        if size1 == 0:
            return False

        time.sleep(wait_seconds)

        if not file_path.exists():
            return False

        size2 = file_path.stat().st_size
        if size1 != size2:
            return False

        # Attempt to open with read-write access to ensure writer closed the handle
        with open(file_path, "rb+") as f:
            pass

        return True
    except (IOError, OSError, PermissionError):
        return False


def safe_move_file(source: Path, destination_dir: Path) -> Path:
    """Moves a file safely to destination directory, resolving any name collisions."""
    destination_dir.mkdir(parents=True, exist_ok=True)
    target = destination_dir / source.name
    if target.exists():
        timestamp = datetime.now(IST).strftime("%Y%m%d_%H%M%S")
        target = destination_dir / f"{source.stem}_{timestamp}{source.suffix}"
    shutil.move(str(source), str(target))
    return target


def check_youtube_recent_video_by_title(youtube: Any, title: str) -> Optional[str]:
    """
    Deprecated title-only check wrapper for backwards compatibility.
    Uses bounded reconciliation on the uploads playlist instead of expensive search.list.
    """
    result, vid, _ = check_channel_upload_reconciliation(youtube, title=title, max_check=15)
    return vid if result == ReconciliationResult.CONFIRMED_MATCH else None


class AutomationPipeline:
    """Coordinates folder monitoring, Gemini metadata generation, scheduling, and uploading."""

    def __init__(
        self,
        pending_dir: Path = DEFAULT_PENDING_DIR,
        uploaded_dir: Path = DEFAULT_UPLOADED_DIR,
        failed_dir: Path = DEFAULT_FAILED_DIR,
        visibility: str = "private",
        category_id: str = "20",
        dry_run: bool = True,
        auto_upload: bool = False,
        primary_model: str = DEFAULT_PRIMARY_MODEL,
        fallback_models: Optional[List[str]] = None,
    ):
        self.pending_dir = pending_dir
        self.uploaded_dir = uploaded_dir
        self.failed_dir = failed_dir
        self.visibility = visibility
        self.category_id = category_id
        self.dry_run = dry_run
        self.auto_upload = auto_upload
        self.primary_model = primary_model
        self.fallback_models = fallback_models or DEFAULT_FALLBACK_MODELS
        self.is_paused = False
        self.pause_reason: Optional[str] = None
        self.youtube_client = None

        # Ensure folders exist
        self.pending_dir.mkdir(parents=True, exist_ok=True)
        self.uploaded_dir.mkdir(parents=True, exist_ok=True)
        self.failed_dir.mkdir(parents=True, exist_ok=True)

        # Recover records left in uploading state from a previous crash/restart
        try:
            stuck = recover_stuck_uploading_records()
            if stuck:
                logger.warning(
                    f"Startup crash recovery: {len(stuck)} record(s) transitioned from 'uploading' to 'uncertain'."
                )
        except Exception as _rec_err:
            logger.error(f"Error checking stuck uploading records: {_rec_err}")

    def get_youtube(self):
        """Lazy-loads and returns authenticated YouTube client."""
        if not self.youtube_client:
            self.youtube_client = get_youtube_client()
        return self.youtube_client

    def scan_pending_folder(self, api_key: str) -> None:
        """
        Scans Pending directory for new completed MP4 files:
        1. Waits for file download to finish.
        2. Performs SHA-256 duplicate prevention.
        3. Generates and caches Gemini metadata once.
        4. Schedules an available upload slot in IST.
        """
        if self.is_paused:
            logger.warning(f"Automation is paused ({self.pause_reason}). Skipping folder scan.")
            return

        supported_extensions = {".mp4", ".mov", ".mkv", ".webm"}
        candidates = [
            p for p in self.pending_dir.iterdir()
            if p.is_file() and p.suffix.lower() in supported_extensions
        ]

        for video_path in sorted(candidates, key=lambda p: p.stat().st_mtime):
            # 1. Wait until download / copy is complete
            if not is_file_download_complete(video_path):
                logger.info(f"File '{video_path.name}' is still downloading or in use. Will re-check next cycle.")
                continue

            # 2. Check duplicate in uploads table
            try:
                file_hash = compute_sha256(video_path)
            except Exception as e:
                logger.error(f"Failed to compute SHA-256 for '{video_path.name}': {e}")
                continue

            duplicate = check_duplicate(video_path)
            if duplicate:
                logger.warning(
                    f"Duplicate detected: '{video_path.name}' was already uploaded "
                    f"(Video ID: {duplicate['video_id']}). Moving to Uploaded folder."
                )
                safe_move_file(video_path, self.uploaded_dir)
                continue

            # 3. Add to persistent queue
            queue_item = enqueue_clip(
                file_path=video_path,
                visibility=self.visibility,
                category_id=self.category_id,
            )

            # 4. Generate & Cache Gemini Metadata (Only Once)
            if not queue_item.get("title"):
                clip_creator = queue_item.get("creator")
                clip_game = queue_item.get("game")
                cached_meta = get_cached_metadata(
                    sha256=file_hash,
                    creator=clip_creator,
                    game=clip_game,
                    prompt_version=PROMPT_VERSION,
                    model=self.primary_model,
                )
                if cached_meta:
                    meta = cached_meta
                    logger.info(f"[Gemini] Loaded cached metadata for '{video_path.name}'.")
                else:
                    logger.info(f"[Gemini] Generating metadata for '{video_path.name}' using '{self.primary_model}'...")
                    model_chain = [self.primary_model] + [m for m in self.fallback_models if m != self.primary_model]
                    try:
                        analysis = analyze_video_with_fallbacks(
                            video_path=video_path,
                            api_key=api_key,
                            models_to_try=model_chain,
                            max_retries_per_model=3,
                            creator=clip_creator,
                            game=clip_game,
                        )
                        meta = build_shorts_metadata(analysis, creator=clip_creator, game=clip_game)
                        store_cached_metadata(
                            sha256=file_hash,
                            metadata=meta,
                            creator=clip_creator,
                            game=clip_game,
                            prompt_version=PROMPT_VERSION,
                            model=self.primary_model,
                        )
                    except Exception as err:
                        logger.error(f"[Gemini] Metadata generation failed for '{video_path.name}': {err}")
                        update_queue_status(file_hash, status="pending", last_error=str(err))
                        continue

                cache_metadata(
                    sha256=file_hash,
                    title=meta["title"],
                    description=meta["description"],
                    hashtags=meta["hashtags"],
                    search_tags=meta["tags"],
                    creator=meta.get("creator") or clip_creator,
                    creator_source=queue_item.get("creator_source"),
                    game=meta.get("game") or clip_game,
                )
                logger.info(f"[Gemini] Metadata cached for '{video_path.name}': '{meta['title']}'")

            # 5. Schedule upload slot in IST (Max 10/day)
            queue_item = get_queue_item(file_hash)
            if queue_item and not queue_item.get("scheduled_time"):
                slot_dt = find_next_available_slot()
                slot_str = slot_dt.strftime("%Y-%m-%d %H:%M:%S IST")
                update_queue_schedule(file_hash, scheduled_time=slot_str, status="scheduled")
                logger.info(f"[Scheduler] Assigned upload slot for '{video_path.name}' -> {slot_str}")

    def process_scheduled_queue(self, interactive_mode: bool = True) -> None:
        """
        Inspects persistent queue and processes clips whose scheduled slot is due.
        Respects manual approval vs automatic mode and dry-run settings.
        """
        if self.is_paused:
            logger.warning(f"Automation is currently paused ({self.pause_reason}).")
            return

        queued_items = list_queue()
        due_items = [
            item for item in queued_items
            if item["status"] in ("scheduled", "approved", "metadata_ready")
            and is_slot_due(item.get("scheduled_time", ""))
        ]

        if not due_items:
            return

        for item in due_items:
            video_path = Path(item["file_path"])
            if not video_path.is_file():
                # Check if file is still in pending
                video_path = self.pending_dir / item["file_name"]
                if not video_path.is_file():
                    logger.error(f"Cannot find video file for '{item['file_name']}' at {item['file_path']}. Marking failed.")
                    update_queue_status(item["sha256"], status="failed", last_error="Video file missing on disk", increment_attempt=True)
                    continue

            # Verify file readability
            try:
                with open(video_path, "rb") as test_f:
                    _ = test_f.read(1024)
            except (PermissionError, OSError) as read_err:
                err_msg = f"Cannot read video file '{video_path.name}': {read_err}"
                logger.error(f"[AUTOMATION] {err_msg}. Marking failed and skipping.")
                update_queue_status(item["sha256"], status="failed", last_error=err_msg, increment_attempt=True)
                continue

            title = item["title"] or video_path.stem
            description = item["description"] or ""
            tags = json.loads(item["search_tags"]) if item.get("search_tags") else []
            visibility = item.get("visibility", self.visibility)
            category_id = item.get("category_id", self.category_id)

            logger.info("=" * 65)
            logger.info(f"Processing Queued Clip: '{item['file_name']}'")
            logger.info(f"  Title:          {title}")
            logger.info(f"  Visibility:     {visibility.upper()}")
            logger.info(f"  Scheduled Slot: {item.get('scheduled_time')}")
            logger.info("=" * 65)

            # Stale Metadata Gate: never auto-upload if creator/game changed after metadata generation
            if item.get("metadata_stale"):
                logger.warning(
                    f"[Stale Metadata] Skipping '{item['file_name']}': creator or game changed after metadata generation. "
                    "Regenerate or manually review before uploading."
                )
                continue

            # Manual Approval Gate
            if not self.auto_upload and item["status"] != "approved":
                if self.dry_run:
                    logger.info("[Manual Mode] Clip is due for upload. (Dry-run mode is active).")
                else:
                    if interactive_mode:
                        print("\n" + "!" * 65)
                        print(f"  APPROVAL REQUIRED FOR: '{item['file_name']}'")
                        print(f"  Target Visibility:    {visibility.upper()}")
                        print(f"  Video Title:          {title}")
                        print("!" * 65)
                        try:
                            choice = input("Approve upload of this video to YouTube now? [yes/no/skip]: ").strip().lower()
                        except (EOFError, KeyboardInterrupt):
                            choice = "no"

                        if choice not in ("yes", "y"):
                            logger.info(f"User did not approve '{item['file_name']}'. Leaving in queue.")
                            continue
                        else:
                            update_queue_status(item["sha256"], status="approved")
                    else:
                        logger.info(f"Clip '{item['file_name']}' requires manual approval. Run with --approve or enable --auto.")
                        continue

            # Dry-Run Mode (Default)
            if self.dry_run:
                logger.info(f"[DRY-RUN] Simulating upload for '{item['file_name']}' -> Visibility: {visibility.upper()}")
                logger.info(f"[DRY-RUN] Metadata preview verified. No video was sent to YouTube.")
                continue

            # Real Upload Mode
            try:
                youtube = self.get_youtube()

                # Safety: Check if video was already published in a previous crash/drop using standardized reconciliation
                rec_result, existing_vid, rec_reason = check_channel_upload_reconciliation(
                    youtube=youtube,
                    title=title,
                    description=description,
                    publish_at=None,
                    max_check=15,
                )
                if rec_result == ReconciliationResult.CONFIRMED_MATCH:
                    logger.warning(
                        f"Post-crash recovery: Video '{title}' confirmed already uploaded to YouTube (ID: {existing_vid}) via reconciliation: {rec_reason}!"
                    )
                    record_upload(
                        file_path=video_path,
                        video_id=existing_vid,
                        title=title,
                        privacy_status=visibility,
                        category_id=category_id,
                        source="post_crash_recovery",
                    )
                    safe_move_file(video_path, self.uploaded_dir)
                    continue
                elif rec_result == ReconciliationResult.UNCERTAIN:
                    logger.warning(
                        f"Post-crash recovery uncertain for '{title}': {rec_reason}. "
                        "Marking 'uncertain' for manual review; skipping clip."
                    )
                    update_queue_status(item["sha256"], status="uncertain", last_error=rec_reason)
                    continue

                # Definitely not found on channel: proceed with upload
                update_queue_status(item["sha256"], status="uploading")

                # Execute Resumable Upload
                response = perform_resumable_upload(
                    youtube=youtube,
                    video_path=video_path,
                    title=title,
                    description=description,
                    tags=tags,
                    privacy_status=visibility,
                    category_id=category_id,
                )

                video_id = response.get("id")
                actual_privacy = response.get("status", {}).get("privacyStatus", visibility).lower()

                logger.info(f"[SUCCESS] Uploaded '{item['file_name']}' -> ID: {video_id} (https://youtu.be/{video_id})")
                logger.info(f"          Visibility verified: {actual_privacy.upper()}")

                # Record in database & clean queue
                record_upload(
                    file_path=video_path,
                    video_id=video_id,
                    title=title,
                    privacy_status=actual_privacy,
                    category_id=category_id,
                    source="automation",
                )

                # Move to Uploaded directory
                moved_path = safe_move_file(video_path, self.uploaded_dir)
                logger.info(f"          Moved file to: {moved_path}")

            except HttpError as http_err:
                err_str = str(http_err)
                status_code = getattr(http_err.resp, "status", None)

                # Quota Exhaustion Detection (Pause immediately)
                if status_code == 403 and any(k in err_str for k in ("quotaExceeded", "dailyLimitExceeded", "rateLimitExceeded")):
                    self.is_paused = True
                    self.pause_reason = "YouTube API Quota Exceeded (HTTP 403)"
                    logger.critical(f"[PAUSED] {self.pause_reason}. Automation will not retry until quota resets.")
                    update_queue_status(item["sha256"], status="paused", last_error=self.pause_reason)
                    break

                # Authorization Expiry Detection (Pause immediately)
                elif status_code == 401 or "invalid_grant" in err_str:
                    self.is_paused = True
                    self.pause_reason = "YouTube Authorization Expired (HTTP 401 / invalid_grant)"
                    logger.critical(f"[PAUSED] {self.pause_reason}. Please run youtube_auth.py to re-authenticate.")
                    update_queue_status(item["sha256"], status="paused", last_error=self.pause_reason)
                    break

                # Transient or Retriable Error
                else:
                    self.handle_upload_failure(item, video_path, str(http_err))

            except Exception as upload_err:
                err_str = f"Unexpected upload error: {upload_err}"
                logger.error(f"[ERROR] Failed uploading '{item['file_name']}': {err_str}")
                update_queue_status(item["sha256"], status="uncertain", last_error=err_str, increment_attempt=True)

    def handle_upload_failure(self, item: Dict[str, Any], video_path: Path, error_msg: str) -> None:
        """Handles upload failures, incrementing retry count or moving to Failed folder."""
        attempts = item.get("attempts", 0) + 1
        max_attempts = item.get("max_attempts", 3)

        if attempts >= max_attempts:
            logger.error(
                f"[FAILED] Video '{item['file_name']}' exceeded maximum retry attempts ({attempts}/{max_attempts}). "
                f"Moving to Failed folder. Error: {error_msg}"
            )
            update_queue_status(
                sha256=item["sha256"],
                status="failed",
                last_error=error_msg,
                increment_attempt=True,
            )
            safe_move_file(video_path, self.failed_dir)
        else:
            logger.warning(
                f"[RETRY] Upload attempt {attempts}/{max_attempts} failed for '{item['file_name']}': {error_msg}. "
                "Will retry on next cycle."
            )
            update_queue_status(
                sha256=item["sha256"],
                status="scheduled",
                last_error=error_msg,
                increment_attempt=True,
            )


def print_status_overview():
    """Prints a clear overview of the queue, today's uploads, and folder states."""
    queued = list_queue()
    now_ist = get_now_ist()
    today_str = now_ist.strftime("%Y-%m-%d")

    print("\n" + "=" * 70)
    print("  DexPort Automation Status Overview")
    print(f"  Current Time (IST): {now_ist.strftime('%Y-%m-%d %H:%M:%S IST')}")
    print("=" * 70)

    # Folders
    pending_count = len(list(DEFAULT_PENDING_DIR.glob("*.mp4")))
    uploaded_count = len(list(DEFAULT_UPLOADED_DIR.glob("*.mp4")))
    failed_count = len(list(DEFAULT_FAILED_DIR.glob("*.mp4")))

    print("  Folders:")
    print(f"    Pending:  {DEFAULT_PENDING_DIR} ({pending_count} files)")
    print(f"    Uploaded: {DEFAULT_UPLOADED_DIR} ({uploaded_count} files)")
    print(f"    Failed:   {DEFAULT_FAILED_DIR} ({failed_count} files)")
    print("-" * 70)

    print(f"  Upload Queue ({len(queued)} items):")
    if not queued:
        print("    (Queue is empty)")
    for q in queued:
        title = q["title"] or "(Metadata pending)"
        print(f"    [{q['id']}] {q['file_name']}")
        print(f"        Title:       {title}")
        print(f"        Status:      {q['status'].upper()} (Attempts: {q['attempts']}/{q['max_attempts']})")
        print(f"        Scheduled:   {q.get('scheduled_time') or 'Not scheduled'}")
        print(f"        Visibility:  {q['visibility'].upper()} | Category: {q['category_id']}")
        if q.get("last_error"):
            print(f"        Last Error:  {q['last_error']}")
        print("    " + "-" * 50)
    print("=" * 70 + "\n")


def main() -> int:
    env_path = PROJECT_DIR / ".env"
    load_dotenv(dotenv_path=env_path)

    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        logger.error(f"GEMINI_API_KEY is not set. Please check '{env_path}'.")
        return 1

    parser = argparse.ArgumentParser(
        description="DexPort Automation Engine - Folder Monitoring, Scheduling & Queue Management"
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="Enable real uploads to YouTube (default is DRY-RUN mode)",
    )
    parser.add_argument(
        "--auto",
        action="store_true",
        default=os.environ.get("AUTO_UPLOAD", "false").lower() == "true",
        help="Enable fully automated upload mode without manual prompts (disabled by default)",
    )
    parser.add_argument(
        "--visibility",
        type=str,
        default=os.environ.get("YOUTUBE_VISIBILITY", "private").lower(),
        choices=["private", "unlisted", "public"],
        help="Target YouTube visibility (default: private)",
    )
    parser.add_argument(
        "--category",
        type=str,
        default=os.environ.get("YOUTUBE_CATEGORY_ID", "20"),
        help="Category ID (default: 20 - Gaming)",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single pass of monitoring and queue processing, then exit",
    )
    parser.add_argument(
        "--interval",
        type=int,
        default=int(os.environ.get("MONITOR_INTERVAL_SECONDS", "15")),
        help="Monitoring polling interval in seconds (default: 15)",
    )
    parser.add_argument(
        "--status",
        action="store_true",
        help="Display queue status, scheduled slots, and folder stats, then exit",
    )
    parser.add_argument(
        "--approve",
        type=str,
        metavar="SHA256_OR_FILENAME",
        help="Approve a specific queued video for upload in manual mode",
    )
    args = parser.parse_args()

    # Status check mode
    if args.status:
        print_status_overview()
        return 0

    # Specific item approval
    if args.approve:
        target = args.approve.strip()
        conn = get_connection()
        with conn:
            cursor = conn.execute(
                "SELECT * FROM queue WHERE sha256 = ? OR file_name = ?", (target, target)
            )
            item = cursor.fetchone()
            if not item:
                print(f"[ERROR] No queued clip found matching '{target}'.")
                return 1
            conn.execute(
                "UPDATE queue SET status = 'approved' WHERE id = ?", (item["id"],)
            )
            print(f"[SUCCESS] Approved '{item['file_name']}' for upload.")
            return 0

    # 1. Enforce Single-Instance Lock
    lock = SingleInstanceLock()
    if not lock.acquire():
        logger.error("Another DexPort automation instance is already running! Exiting to prevent duplicate actions.")
        return 1

    is_dry_run = not args.live

    logger.info("=" * 65)
    logger.info("  DexPort Automation Engine Starting")
    logger.info("=" * 65)
    logger.info(f"  Mode:            {'DRY-RUN (Simulation)' if is_dry_run else 'LIVE UPLOAD'}")
    logger.info(f"  Approval Mode:   {'FULLY AUTOMATIC' if args.auto else 'MANUAL APPROVAL REQUIRED (Default)'}")
    logger.info(f"  Visibility:      {args.visibility.upper()}")
    logger.info(f"  Category:        {args.category} (Gaming)")
    logger.info(f"  Pending Folder:  {DEFAULT_PENDING_DIR}")
    logger.info(f"  Uploaded Folder: {DEFAULT_UPLOADED_DIR}")
    logger.info(f"  Failed Folder:   {DEFAULT_FAILED_DIR}")
    logger.info(f"  Polling:         Every {args.interval}s")
    logger.info(f"  Max Uploads:     {MAX_UPLOADS_PER_DAY} per day (Indian Standard Time)")
    logger.info("=" * 65)

    pipeline = AutomationPipeline(
        pending_dir=DEFAULT_PENDING_DIR,
        uploaded_dir=DEFAULT_UPLOADED_DIR,
        failed_dir=DEFAULT_FAILED_DIR,
        visibility=args.visibility,
        category_id=args.category,
        dry_run=is_dry_run,
        auto_upload=args.auto,
    )

    try:
        while True:
            # Step A: Scan Pending folder for new completed files
            pipeline.scan_pending_folder(api_key=api_key)

            # Step B: Process queued items whose scheduled slot is due
            pipeline.process_scheduled_queue(interactive_mode=not args.once)

            if args.once:
                logger.info("Single pass complete (--once). Stopping engine.")
                break

            time.sleep(args.interval)

    except KeyboardInterrupt:
        logger.info("Automation engine stopped by user.")
    finally:
        lock.release()
        logger.info("Automation lock released. Engine shutdown complete.")

    return 0


if __name__ == "__main__":
    sys.exit(main())
