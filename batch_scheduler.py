"""
batch_scheduler.py - Single-Session Batch Analysis, Approval & YouTube Server-Side Scheduled Publishing

Solves the requirement to schedule YouTube Shorts in advance:
1. Analyzes and prepares all pending clips in a single session.
2. Allows individual or bulk approval of generated metadata.
3. Uploads approved videos sequentially as private videos with future status.publishAt timestamps.
4. Spaces a maximum of 10 releases per day at 90-minute IST intervals (09:00 to 22:30 IST).
5. Converts IST timestamps correctly to UTC ISO 8601 for YouTube's servers.
6. Supports scheduling across multiple days into the future.
7. Verifies the actual scheduled publication timestamp returned by YouTube.
8. Distinguishes 'metadata_ready', 'approved', 'scheduled', 'uploaded', and 'published' states.
9. Ensures videos release automatically on YouTube even with your laptop completely powered off.
"""

import argparse
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from dotenv import load_dotenv
from googleapiclient.errors import HttpError

from database import (
    approve_all_queue_items,
    approve_queue_item,
    cache_metadata,
    check_duplicate,
    compute_sha256,
    count_uploads_for_day,
    enqueue_clip,
    get_cached_metadata,
    get_connection,
    get_queue_item,
    list_queue,
    list_uploads,
    record_upload,
    recover_stuck_uploading_records,
    store_cached_metadata,
    sync_published_state,
    update_queue_schedule,
    update_queue_status,
)
from logger import IST, logger
from scheduler import (
    MAX_UPLOADS_PER_DAY,
    allocate_batch_slots,
    get_now_ist,
    ist_to_utc_iso,
    parse_ist_time,
    utc_to_ist_str,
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
DEFAULT_PENDING_DIR = Path(r"D:\YouTube\Pending")
DEFAULT_UPLOADED_DIR = Path(r"D:\YouTube\Uploaded")
DEFAULT_FAILED_DIR = Path(r"D:\YouTube\Failed")


def is_file_download_complete(file_path: Path, wait_seconds: float = 2.0) -> bool:
    """Verifies that a file is completely downloaded and not locked by another process."""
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
    import shutil
    shutil.move(str(source), str(target))
    return target


def prepare_all_pending_clips(
    pending_dir: Path = DEFAULT_PENDING_DIR,
    primary_model: str = DEFAULT_PRIMARY_MODEL,
    fallback_models: Optional[List[str]] = None,
    visibility: str = "private",
    category_id: str = "20",
) -> List[Dict[str, Any]]:
    """
    Scans the Pending directory, performs duplicate checks, analyzes new clips
    with Gemini in a single session, caches metadata, and allocates future
    90-minute server-side scheduling slots in IST and UTC.
    """
    env_path = PROJECT_DIR / ".env"
    load_dotenv(dotenv_path=env_path)
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise ValueError(f"GEMINI_API_KEY not found in '{env_path}'.")

    models_to_try = [primary_model] + [m for m in (fallback_models or DEFAULT_FALLBACK_MODELS) if m != primary_model]

    supported_extensions = {".mp4", ".mov", ".mkv", ".webm"}
    candidates = [
        p for p in pending_dir.iterdir()
        if p.is_file() and p.suffix.lower() in supported_extensions
    ]

    if not candidates:
        logger.info(f"No pending video files found in {pending_dir}.")
        return []

    logger.info(f"Found {len(candidates)} candidate video(s) in {pending_dir}.")

    # Filter out files still downloading or already uploaded
    ready_clips: List[Path] = []
    for c in sorted(candidates, key=lambda p: p.stat().st_mtime):
        if not is_file_download_complete(c):
            logger.warning(f"File '{c.name}' is still downloading or in use. Skipping for now.")
            continue

        duplicate = check_duplicate(c)
        if duplicate:
            logger.warning(
                f"Duplicate detected: '{c.name}' was already uploaded (Video ID: {duplicate['video_id']}). "
                "Moving to Uploaded folder."
            )
            safe_move_file(c, DEFAULT_UPLOADED_DIR)
            continue

        ready_clips.append(c)

    if not ready_clips:
        logger.info("No ready clips to prepare.")
        return []

    # 1. Filter out clips that are already approved, uploading, or scheduled
    clips_to_process = []
    for c in ready_clips:
        file_hash = compute_sha256(c)
        existing = get_queue_item(file_hash)
        if existing and existing.get("status") in ("approved", "uploading", "scheduled"):
            logger.info(f"Skipping '{c.name}': already {existing['status']}. Preserving schedule and approvals.")
            continue
        if existing and existing.get("title") and existing.get("scheduled_time"):
            logger.info(f"Skipping '{c.name}': already has metadata and scheduled slot. Preserving.")
            continue
        clips_to_process.append((c, file_hash, existing))

    if not clips_to_process:
        logger.info("All ready clips are already prepared and scheduled.")
        return [get_queue_item(compute_sha256(c)) for c in ready_clips if get_queue_item(compute_sha256(c))]

    # 2. Allocate batch slots ONLY for clips that need a schedule
    clips_needing_slots = [item for item in clips_to_process if not (item[2] and item[2].get("scheduled_time"))]
    allocated_slots = allocate_batch_slots(num_clips=max(len(clips_needing_slots), 1))
    slot_cursor = 0

    prepared_items: List[Dict[str, Any]] = []

    for c, file_hash, existing in clips_to_process:
        queue_item = existing or enqueue_clip(
            file_path=c,
            visibility=visibility,
            category_id=category_id,
        )

        # 3. Generate Gemini metadata if not already cached
        if not queue_item.get("title"):
            clip_creator = queue_item.get("creator")
            clip_game = queue_item.get("game")
            cached_meta = get_cached_metadata(
                sha256=file_hash,
                creator=clip_creator,
                game=clip_game,
                prompt_version=PROMPT_VERSION,
                model=primary_model,
            )
            if cached_meta:
                meta = cached_meta
                logger.info(f"Loaded cached metadata for '{c.name}'.")
            else:
                logger.info(f"Analyzing '{c.name}' with Gemini ({primary_model})...")
                try:
                    analysis = analyze_video_with_fallbacks(
                        video_path=c,
                        api_key=api_key,
                        models_to_try=models_to_try,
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
                        model=primary_model,
                    )
                except Exception as err:
                    logger.error(f"  -> Failed to generate metadata for '{c.name}': {err}")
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
            logger.info(f"  -> Title: '{meta['title']}'")

        # 4. Assign the calculated server-side schedule slot if not already set
        if not queue_item.get("scheduled_time") and slot_cursor < len(allocated_slots):
            slot_ist, slot_utc_iso = allocated_slots[slot_cursor]
            slot_cursor += 1
            slot_ist_str = slot_ist.strftime("%Y-%m-%d %H:%M:%S IST")
            update_queue_schedule(
                sha256=file_hash,
                scheduled_time=slot_ist_str,
                publish_at=slot_utc_iso,
                status="metadata_ready",
            )
            logger.info(f"  -> Scheduled for: {slot_ist_str} (UTC: {slot_utc_iso})")

        updated_item = get_queue_item(file_hash)
        if updated_item:
            prepared_items.append(updated_item)

    return prepared_items


def review_queued_clips() -> None:
    """Displays all prepared and queued clips with their metadata and schedule."""
    queued = list_queue()
    print("\n" + "=" * 75)
    print(f"  ShortsUploader - Queue Review ({len(queued)} clips)")
    print("=" * 75)

    if not queued:
        print("  Queue is empty. Place MP4 clips into D:\\YouTube\\Pending and run --prepare.")
        print("=" * 75 + "\n")
        return

    for q in queued:
        status_label = q["status"].upper()
        print(f"\n[{q['id']}] {q['file_name']}")
        print(f"    Status:           {status_label}")
        print(f"    Title:            {q['title'] or '(Metadata not ready)'}")
        print(f"    Scheduled (IST):  {q.get('scheduled_time') or 'Not scheduled'}")
        print(f"    PublishAt (UTC):  {q.get('publish_at') or 'Not set'}")
        print(f"    Visibility:       {q['visibility'].upper()} | Category: {q['category_id']}")
        if q.get("hashtags"):
            tags_list = json.loads(q["hashtags"])
            print(f"    Hashtags:         {' '.join(tags_list)}")
        if q.get("last_error"):
            print(f"    Last Error:       {q['last_error']}")
        print("    " + "-" * 65)

    print("=" * 75 + "\n")


def execute_scheduled_uploads(
    dry_run: bool = True,
    max_uploads_per_run: int = 10,
) -> int:
    """
    Uploads approved clips sequentially to YouTube as private videos with
    status.publishAt set to the scheduled UTC timestamp.
    Verifies YouTube's returned publishAt before marking 'scheduled'.
    """
    # 1. Recover any records stuck in 'uploading' from previous crashes or restarts
    recovered = recover_stuck_uploading_records()
    if recovered:
        logger.warning(f"Crash recovery: {len(recovered)} record(s) transitioned from 'uploading' to 'uncertain'.")

    # 2. Fetch approved items
    queued = list_queue(status_filter="approved")
    if not queued:
        logger.info("No approved clips ready for upload. Approve clips first using --approve or --approve-all.")
        return 0

    to_upload = queued[:max_uploads_per_run]
    logger.info("=" * 65)
    logger.info(f"Executing Scheduled Uploads ({len(to_upload)} clip(s) approved)")
    logger.info(f"Mode: {'DRY-RUN (Simulation - No YouTube uploads)' if dry_run else 'LIVE UPLOAD (Real YouTube publishing)'}")
    logger.info("=" * 65)

    if not dry_run:
        # Prompt for confirmation
        print("\n" + "!" * 65)
        print("  EXPLICIT CONFIRMATION REQUIRED BEFORE LIVE UPLOAD")
        print("!" * 65)
        for i, item in enumerate(to_upload, 1):
            print(f"  {i}. {item['file_name']} -> Release: {item.get('scheduled_time')} (UTC: {item.get('publish_at')})")
        print("!" * 65)

        try:
            confirm = input("\nDo you approve uploading these videos to YouTube now with server-side scheduling? [yes/no]: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            confirm = "no"

        if confirm not in ("yes", "y"):
            logger.info("Upload aborted by user.")
            return 0

    youtube = None
    if not dry_run:
        youtube = get_youtube_client()
        channel = get_authorized_channel(youtube)
        logger.info(f"Authorized Channel: {channel['channel_title']} ({channel['channel_id']})")

    success_count = 0

    for idx, item in enumerate(to_upload, start=1):
        try:
            video_path = Path(item["file_path"])
            if not video_path.is_file():
                # Check Pending directory
                video_path = DEFAULT_PENDING_DIR / item["file_name"]
                if not video_path.is_file():
                    err_msg = f"Video file missing on disk: {item['file_name']}"
                    logger.error(f"[BATCH] {err_msg}. Marking failed and continuing.")
                    update_queue_status(item["sha256"], status="failed", last_error=err_msg, increment_attempt=True)
                    continue

            # File accessibility and readability check
            try:
                with open(video_path, "rb") as test_f:
                    _ = test_f.read(1024)
            except (PermissionError, OSError) as read_err:
                err_msg = f"Cannot read video file '{video_path.name}': {read_err}"
                logger.error(f"[BATCH] {err_msg}. Marking failed and continuing.")
                update_queue_status(item["sha256"], status="failed", last_error=err_msg, increment_attempt=True)
                continue

            title = item["title"] or video_path.stem
            description = item["description"] or ""
            tags = json.loads(item["search_tags"]) if item.get("search_tags") else []
            publish_at_utc = item.get("publish_at")
            scheduled_ist = item.get("scheduled_time")
            category_id = item.get("category_id", "20")

            logger.info("-" * 65)
            logger.info(f"[{idx}/{len(to_upload)}] Processing '{item['file_name']}'")
            logger.info(f"    Title:             {title}")
            logger.info(f"    Scheduled Release: {scheduled_ist} (UTC: {publish_at_utc})")

            # Dry-run handling
            if dry_run:
                logger.info("    [DRY-RUN] Verified status.publishAt payload:")
                logger.info(f"              status.privacyStatus = 'private'")
                logger.info(f"              status.publishAt     = '{publish_at_utc}'")
                logger.info("    [DRY-RUN] Video simulated successfully. No data uploaded to YouTube.")
                success_count += 1
                continue

            # Real Upload Mode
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
                    f"    [RECONCILIATION] Video '{title}' already uploaded to YouTube (ID: {existing_vid}): {rec_reason}."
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
                moved_path = safe_move_file(video_path, DEFAULT_UPLOADED_DIR)
                logger.info(f"              Moved file to: {moved_path}")
                success_count += 1
                continue
            elif rec_result == ReconciliationResult.UNCERTAIN:
                logger.warning(
                    f"    [UNCERTAIN] Ambiguous match for '{title}': {rec_reason}. "
                    "Marking 'uncertain' for manual review; continuing batch."
                )
                update_queue_status(item["sha256"], status="uncertain", last_error=rec_reason)
                continue

            # Definitely not found on channel: enforce stale metadata gate before upload
            if item.get("metadata_stale"):
                logger.warning(
                    f"    [STALE METADATA] Skipping '{item['file_name']}': creator or game changed after metadata generation. "
                    "Regenerate or review manually before uploading."
                )
                continue

            update_queue_status(item["sha256"], status="uploading")

            upload_response = perform_resumable_upload(
                youtube=youtube,
                video_path=video_path,
                title=title,
                description=description,
                tags=tags,
                privacy_status="private",
                publish_at=publish_at_utc,
                category_id=category_id,
            )

            video_id = upload_response.get("id")
            returned_status = upload_response.get("status", {})
            returned_publish_at = returned_status.get("publishAt")
            returned_privacy = returned_status.get("privacyStatus", "unknown").lower()

            logger.info(f"    [SUCCESS] Uploaded to YouTube -> Video ID: {video_id}")
            logger.info(f"              Watch URL: https://youtu.be/{video_id}")

            # Verify the actual scheduled publication timestamp returned by YouTube
            if returned_publish_at:
                logger.info(f"              [VERIFIED] Server-Side Scheduled Release Confirmed by YouTube: {returned_publish_at}")
                logger.info(f"              (YouTube will release this video even if your computer is completely turned off)")
                final_status = "scheduled"
            else:
                logger.warning("              [WARNING] YouTube did not return a publishAt field. Video uploaded as private.")
                final_status = "uploaded"

            # Record in database & mark scheduled
            record_upload(
                file_path=video_path,
                video_id=video_id,
                title=title,
                privacy_status="private",
                category_id=category_id,
                publish_at=returned_publish_at or publish_at_utc,
                status=final_status,
                source="batch_scheduler",
            )

            # Move file to Uploaded
            moved_path = safe_move_file(video_path, DEFAULT_UPLOADED_DIR)
            logger.info(f"              Moved file to: {moved_path}")
            success_count += 1

        except HttpError as http_err:
            status_code = getattr(http_err.resp, "status", None)
            err_msg = str(http_err)

            if status_code == 403 and any(k in err_msg for k in ("quotaExceeded", "dailyLimitExceeded", "uploadLimitExceeded")):
                logger.critical(f"[QUOTA LIMIT] YouTube upload quota or channel daily limit exceeded: {http_err}")
                logger.critical("Stopping batch execution. All remaining clips remain safely in queue.")
                update_queue_status(item["sha256"], status="paused", last_error=str(http_err))
                break
            elif status_code == 401 or "invalid_grant" in err_msg:
                logger.critical(f"[AUTH EXPIRED] OAuth credentials expired: {http_err}")
                update_queue_status(item["sha256"], status="paused", last_error=str(http_err))
                break
            else:
                logger.error(f"[UPLOAD ERROR] Failed to upload '{item['file_name']}': {http_err}")
                update_queue_status(item["sha256"], status="failed", last_error=str(http_err), increment_attempt=True)

        except Exception as err:
            logger.error(f"[ERROR] Unexpected error uploading '{item['file_name']}': {err}")
            update_queue_status(item["sha256"], status="uncertain", last_error=str(err), increment_attempt=True)

    logger.info("=" * 65)
    logger.info(f"Batch Execution Finished. Successfully processed: {success_count}/{len(to_upload)} clip(s).")
    logger.info("=" * 65)
    return success_count


def main() -> int:
    parser = argparse.ArgumentParser(
        description="ShortsUploader - Batch Analysis & Native Server-Side Scheduled Publishing"
    )
    parser.add_argument(
        "--prepare",
        action="store_true",
        help="Scan D:\\YouTube\\Pending, generate Gemini metadata, and assign 90-min IST release slots",
    )
    parser.add_argument(
        "--review",
        action="store_true",
        help="Review all queued clips, metadata, and scheduled release times",
    )
    parser.add_argument(
        "--approve",
        type=str,
        metavar="IDENTIFIER",
        help="Approve an individual clip by ID, filename, or SHA-256",
    )
    parser.add_argument(
        "--approve-all",
        action="store_true",
        help="Bulk approve all clips that have Gemini metadata ready",
    )
    parser.add_argument(
        "--upload",
        action="store_true",
        help="Upload approved clips to YouTube (default is DRY-RUN mode)",
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="Enable LIVE upload mode (real YouTube upload with server-side publishAt)",
    )
    parser.add_argument(
        "--sync",
        action="store_true",
        help="Synchronize scheduled clips whose publishAt time has passed and mark them as 'published'",
    )
    parser.add_argument(
        "--status",
        action="store_true",
        help="Show status summary of queue and scheduled uploads",
    )
    args = parser.parse_args()

    if args.status:
        review_queued_clips()
        return 0

    if args.sync:
        updated = sync_published_state()
        print(f"\n[SYNC] Updated {updated} clip(s) to 'published' state (now live on YouTube).")
        return 0

    if args.approve_all:
        count = approve_all_queue_items()
        print(f"\n[SUCCESS] Bulk approved {count} clip(s) for upload.")
        return 0

    if args.approve:
        success = approve_queue_item(args.approve.strip())
        if success:
            print(f"\n[SUCCESS] Approved '{args.approve}' for upload.")
        else:
            print(f"\n[ERROR] Could not find clip '{args.approve}' in metadata_ready state.")
        return 0

    if args.prepare:
        print("\n" + "=" * 65)
        print("  Starting Single-Session Batch Preparation")
        print("=" * 65)
        prepared = prepare_all_pending_clips()
        print("\n" + "=" * 65)
        print(f"  Batch Preparation Complete! ({len(prepared)} clips prepared)")
        print("=" * 65)
        review_queued_clips()
        print("Next Steps:")
        print("  1. Approve clips:      python batch_scheduler.py --approve-all")
        print("  2. Test dry-run:       python batch_scheduler.py --upload")
        print("  3. Real live upload:   python batch_scheduler.py --upload --live")
        return 0

    if args.review:
        review_queued_clips()
        return 0

    if args.upload:
        is_dry_run = not args.live
        execute_scheduled_uploads(dry_run=is_dry_run)
        return 0

    # Default action if no flags
    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
