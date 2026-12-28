"""
youtube_upload.py - YouTube Shorts Uploader with Gemini Video Analysis, Resumable Uploads & Native Scheduled Publishing

Analyses an MP4 clip with Gemini (gemini-3.5-flash-lite), generates YouTube Shorts
metadata, and uploads the video to YouTube using resumable uploads.

Supports YouTube's native server-side scheduled publishing via status.publishAt (UTC ISO 8601).
When status.publishAt is set:
- Video is uploaded as private.
- YouTube's cloud infrastructure automatically publishes the video to the public at the exact scheduled timestamp, even with your computer turned off.
- Verifies the actual scheduled publication timestamp returned by YouTube before marking the clip as scheduled.
"""

import logging
import argparse
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from dotenv import load_dotenv
from googleapiclient.errors import HttpError


def MediaFileUpload(*args, **kwargs):
    """Lazy wrapper deferring googleapiclient.http import until upload while keeping mock patchability."""
    from googleapiclient.http import MediaFileUpload as _RealMediaFileUpload
    return _RealMediaFileUpload(*args, **kwargs)


def _get_httplib2_error_cls():
    import httplib2
    return httplib2.HttpLib2Error

from creators import parse_creator_from_filename
from database import check_duplicate, compute_sha256, record_upload
from scheduler import ist_to_utc_iso, parse_utc_iso, utc_to_ist_str
from gemini_models import DEFAULT_FALLBACK_MODELS, DEFAULT_PRIMARY_MODEL
from test_gemini import (
    analyze_video_with_fallbacks,
    clean_title,
)
from youtube_auth import (
    TOKEN_FILE,
    display_channel_info,
    get_authorized_channel,
    get_youtube_client,
)

PROJECT_DIR = Path(__file__).resolve().parent
DEFAULT_VIDEO_PATH = Path(r"D:\YouTube\clip_01.mp4")
RESUMABLE_CHUNK_SIZE = 1024 * 1024 * 4  # 4 MB chunk size
DEFAULT_CATEGORY_ID = "20"  # 20 = Gaming on YouTube Data API v3


def deduplicate_hashtags(hashtags: List[str], description_text: str = "") -> List[str]:
    """Deduplicates hashtags case-insensitively, normalizes formatting to start with '#'."""
    seen: Set[str] = set()
    cleaned_list: List[str] = []

    existing_in_desc = set(
        tag.lower() for tag in re.findall(r"#[A-Za-z0-9_]+", description_text)
    )

    candidate_tags = ["#Shorts"]
    for raw_t in hashtags:
        if raw_t:
            candidate_tags.extend(str(raw_t).split())

    for tag in candidate_tags:
        t = tag.strip()
        if not t:
            continue
        if not t.startswith("#"):
            t = f"#{t}"

        if t.lower() == "#shorts":
            t = "#Shorts"

        tag_lower = t.lower()
        if tag_lower in seen:
            continue

        seen.add(tag_lower)
        if tag_lower in existing_in_desc and tag_lower != "#shorts":
            continue

        cleaned_list.append(t)

    return cleaned_list


def deduplicate_search_tags(search_tags: List[str]) -> List[str]:
    """Deduplicates search tags case-insensitively and respects YouTube 500-char tag limit."""
    seen: Set[str] = set()
    valid_tags: List[str] = []
    total_len = 0

    for tag in search_tags:
        cleaned = tag.replace(",", "").strip()
        if not cleaned:
            continue
        tag_lower = cleaned.lower()
        if tag_lower in seen:
            continue
        seen.add(tag_lower)

        if total_len + len(cleaned) + 1 <= 480:
            valid_tags.append(cleaned)
            total_len += len(cleaned) + 1
        else:
            break

    return valid_tags


def build_shorts_metadata(
    analysis: Dict[str, Any],
    creator: Optional[str] = None,
    game: Optional[str] = None,
) -> Dict[str, Any]:
    """Formats Gemini analysis into YouTube Data API snippet and status structures."""
    if not isinstance(analysis, dict):
        return {"title": "", "description": "", "tags": [], "hashtags": [], "game": game, "creator": creator}
    raw_in_title = analysis.get("title")
    raw_title = clean_title(raw_in_title.strip()) if isinstance(raw_in_title, str) and raw_in_title.strip() else ""

    description_body = analysis.get("description", "").strip()
    raw_hashtags = analysis.get("hashtags", [])
    raw_search_tags = analysis.get("search_tags", [])

    hashtags = deduplicate_hashtags(raw_hashtags, description_text=description_body)
    existing_in_desc = set(t.lower() for t in re.findall(r"#[A-Za-z0-9_]+", description_body))
    hashtags_for_desc = [h for h in hashtags if h.lower() not in existing_in_desc]
    hashtag_str = " ".join(hashtags_for_desc)
    full_description = f"{description_body}\n\n{hashtag_str}".strip()[:5000]
    tags = deduplicate_search_tags(raw_search_tags)

    detected_game = analysis.get("game") or game
    detected_creator = creator or analysis.get("creator_detected")

    return {
        "title": raw_title,
        "description": full_description,
        "tags": tags,
        "hashtags": hashtags,
        "game": detected_game,
        "creator": detected_creator,
    }


class UploadCancelledError(Exception):
    """Raised when an upload is cooperatively cancelled between chunks or during retry backoff."""


def perform_resumable_upload(
    youtube: Any,
    video_path: Path,
    title: str,
    description: str,
    tags: List[str],
    privacy_status: str = "private",
    publish_at: Optional[str] = None,
    category_id: str = DEFAULT_CATEGORY_ID,
    progress_callback: Optional[Callable[[int, int, str], None]] = None,
    cancel_checker: Optional[Callable[[], bool]] = None,
    cancel_event: Optional[Any] = None,
    made_for_kids: Optional[bool] = None,
    has_paid_product_placement: Optional[bool] = None,
) -> Dict[str, Any]:
    """
    Uploads a video to YouTube using resumable upload with progress reporting,
    cooperative chunk/backoff cancellation, and automatic retries on recoverable errors.
    If publish_at is provided, sets privacyStatus to 'private' and publishAt to future UTC timestamp.
    """
    def _is_cancelled() -> bool:
        if cancel_event is not None and getattr(cancel_event, "is_set", lambda: False)():
            return True
        if cancel_checker is not None:
            try:
                return bool(cancel_checker())
            except Exception:
                return False
        return False

    def _interruptible_sleep(seconds: float) -> None:
        deadline = time.monotonic() + max(0.0, float(seconds))
        while True:
            if _is_cancelled():
                raise UploadCancelledError("Upload cancelled by user during retry backoff.")
            rem = deadline - time.monotonic()
            if rem <= 0:
                return
            slice_s = min(0.1, rem)
            if cancel_event is not None and hasattr(cancel_event, "wait"):
                if cancel_event.wait(timeout=slice_s):
                    raise UploadCancelledError("Upload cancelled by user during retry backoff.")
            else:
                time.sleep(slice_s)
    # YouTube requires privacyStatus to be 'private' when publishAt is specified
    actual_privacy = "private" if publish_at else privacy_status

    body = {
        "snippet": {
            "title": title,
            "description": description,
            "tags": tags,
            "categoryId": category_id,
        },
        "status": {
            "privacyStatus": actual_privacy,
        },
        "paidProductPlacementDetails": {
            "hasPaidProductPlacement": bool(has_paid_product_placement) if has_paid_product_placement is not None else False,
        },
    }
    if made_for_kids is not None:
        body["status"]["selfDeclaredMadeForKids"] = bool(made_for_kids)

    if publish_at:
        body["status"]["publishAt"] = publish_at

    media = MediaFileUpload(
        str(video_path),
        mimetype="video/mp4",
        chunksize=RESUMABLE_CHUNK_SIZE,
        resumable=True,
    )

    request = youtube.videos().insert(
        part="snippet,status,paidProductPlacementDetails",
        body=body,
        media_body=media,
    )

    print(f"\n[Upload] Initiating resumable upload for '{video_path.name}'...")
    print(f"         File size:  {video_path.stat().st_size / (1024 * 1024):.2f} MB")
    print(f"         Chunk size: {RESUMABLE_CHUNK_SIZE / (1024 * 1024):.1f} MB")
    print(f"         Visibility: {actual_privacy.upper()}")
    if publish_at:
        print(f"         PublishAt:  {publish_at} ({utc_to_ist_str(publish_at)}) [Server-Side Scheduled]")
    print(f"         Category:   {category_id}")

    response = None
    retry_count = 0
    max_chunk_retries = 5
    file_total_bytes = int(video_path.stat().st_size) if video_path.is_file() else 0
    max_confirmed_bytes = 0

    def _emit_progress(confirmed: int, total: int, phase: str) -> None:
        if progress_callback is None:
            return
        try:
            progress_callback(int(confirmed), int(total), phase)
        except Exception as _dbg_exc:
            logging.getLogger("ShortsUploader").debug("youtube_upload.py:%d ignored %s", 257, type(_dbg_exc).__name__)

    _emit_progress(0, file_total_bytes, "transferring")

    while response is None:
        if _is_cancelled():
            raise UploadCancelledError("Upload cancelled by user before next chunk.")
        try:
            status, response = request.next_chunk()
            if status:
                tot = int(getattr(status, "total_size", 0) or file_total_bytes)
                raw_confirmed = getattr(status, "resumable_progress", None)
                if raw_confirmed is None:
                    raw_confirmed = int(float(status.progress()) * tot) if tot > 0 else 0
                confirmed = max(0, int(raw_confirmed))
                if tot > 0:
                    confirmed = min(confirmed, tot)
                # Monotonic confirmed offset: retries/retransmissions never double-count or regress
                max_confirmed_bytes = max(max_confirmed_bytes, confirmed)
                progress = int((max_confirmed_bytes / tot) * 100) if tot > 0 else int(status.progress() * 100)
                print(f"  -> Upload progress: {progress}%")
                _emit_progress(max_confirmed_bytes, tot, "confirming" if response is not None else "transferring")
            elif response is not None:
                _emit_progress(file_total_bytes, file_total_bytes, "confirming")
            retry_count = 0
        except HttpError as err:
            if err.resp.status in (500, 502, 503, 504) and retry_count < max_chunk_retries:
                retry_count += 1
                sleep_time = 2 ** retry_count
                print(f"     [Warning] Transient HTTP {err.resp.status}. Retrying chunk in {sleep_time}s...")
                _interruptible_sleep(sleep_time)
            else:
                raise
        except (_get_httplib2_error_cls(), IOError) as err:
            if retry_count < max_chunk_retries:
                retry_count += 1
                sleep_time = 2 ** retry_count
                print(f"     [Warning] Network glitch: {err}. Retrying chunk in {sleep_time}s...")
                _interruptible_sleep(sleep_time)
            else:
                raise

    return response


class ReconciliationResult:
    CONFIRMED_MATCH = "CONFIRMED_MATCH"
    UNCERTAIN = "UNCERTAIN"
    NOT_FOUND_IN_RECENT = "NOT_FOUND_IN_RECENT"
    DEFINITIVELY_NOT_FOUND = "NOT_FOUND_IN_RECENT"  # Backwards-compatible alias


def check_channel_upload_reconciliation(
    youtube: Any,
    title: str,
    description: Optional[str] = None,
    publish_at: Optional[str] = None,
    known_video_id: Optional[str] = None,
    max_check: int = 15,
) -> Tuple[str, Optional[str], str]:
    """
    Strengthened duplicate and crash reconciliation against YouTube Data API.
    - Strong evidence (e.g. verified known_video_id on channel) returns CONFIRMED_MATCH.
    - Matching title+description or title+publishAt alone is NOT treated as definitive
      proof of identical video binary and returns UNCERTAIN.
    - Absence from a bounded playlist scan is NOT treated as proof that an upload never
      occurred, returning NOT_FOUND_IN_RECENT.
    - Preserves ambiguous outcomes as UNCERTAIN requiring explicit review.
    """
    if not youtube:
        return (ReconciliationResult.UNCERTAIN, None, "YouTube client not available for verification.")

    # 1. Strong evidence check: Verified known video ID
    if known_video_id:
        try:
            vid_res = youtube.videos().list(id=known_video_id, part="snippet,status").execute()
            items = vid_res.get("items", [])
            if items:
                v_title = items[0].get("snippet", {}).get("title", "")
                reason = f"Verified known YouTube Video ID '{known_video_id}' exists on channel (Title: '{v_title}')."
                return (ReconciliationResult.CONFIRMED_MATCH, known_video_id, reason)
        except Exception as err:
            return (
                ReconciliationResult.UNCERTAIN,
                known_video_id,
                f"Could not verify known video ID '{known_video_id}': {err}. Manual review required.",
            )

    # 2. Bounded scan of user's uploads playlist
    bounded_max = max(1, min(max_check, 25))
    try:
        ch_res = youtube.channels().list(mine=True, part="contentDetails").execute()
        items = ch_res.get("items", [])
        if not items:
            return (ReconciliationResult.UNCERTAIN, None, "Could not determine authorized channel uploads playlist.")

        uploads_id = items[0]["contentDetails"]["relatedPlaylists"]["uploads"]
        playlist_res = youtube.playlistItems().list(
            playlistId=uploads_id,
            part="snippet,contentDetails",
            maxResults=bounded_max,
        ).execute()

        clean_target_title = title.strip().lower()
        clean_target_desc = (description or "").strip()

        matching_items = []
        for it in playlist_res.get("items", []):
            item_snippet = it.get("snippet", {})
            item_title = item_snippet.get("title", "").strip().lower()
            if item_title == clean_target_title:
                matching_items.append(it)

        if not matching_items:
            # Absence from bounded scan is NOT proof of absolute non-existence
            return (
                ReconciliationResult.NOT_FOUND_IN_RECENT,
                None,
                f"No upload with matching title observed in the last {bounded_max} uploads. "
                "Absence from bounded scan does not guarantee upload never occurred across channel history.",
            )

        if len(matching_items) > 1:
            # Ambiguous: multiple uploads share the same title
            return (
                ReconciliationResult.UNCERTAIN,
                None,
                f"Ambiguous: Found {len(matching_items)} recent uploads sharing title '{title}'. Manual review required.",
            )

        # Single candidate found with matching title
        candidate = matching_items[0]
        candidate_snippet = candidate.get("snippet", {})
        candidate_vid = (
            candidate_snippet.get("resourceId", {}).get("videoId")
            or candidate.get("contentDetails", {}).get("videoId")
        )
        candidate_desc = candidate_snippet.get("description", "").strip()

        # Check secondary metadata for potential similarity
        has_desc_match = bool(clean_target_desc and candidate_desc and (
            clean_target_desc == candidate_desc or (len(clean_target_desc) > 30 and clean_target_desc[:50] in candidate_desc)
        ))

        # Check publishAt
        has_publish_match = False
        if publish_at and candidate_vid:
            try:
                vid_res = youtube.videos().list(id=candidate_vid, part="status").execute()
                v_items = vid_res.get("items", [])
                if v_items:
                    remote_pub_at = v_items[0].get("status", {}).get("publishAt")
                    if remote_pub_at and remote_pub_at == publish_at:
                        has_publish_match = True
            except Exception as _dbg_exc:
                logging.getLogger("ShortsUploader").debug("youtube_upload.py:%d ignored %s", 412, type(_dbg_exc).__name__)

        # Per Stage 3 requirement: Title+description or title+publishAt alone is NOT
        # definitive proof of identical video content. Must be preserved as UNCERTAIN.
        similarity_details = []
        if has_desc_match:
            similarity_details.append("matching description text")
        if has_publish_match:
            similarity_details.append(f"matching publishAt ({publish_at})")

        sim_str = " (" + ", ".join(similarity_details) + ")" if similarity_details else ""
        reason = (
            f"Potential match found on YouTube (Video ID: {candidate_vid}){sim_str}. "
            "Outcome uncertain: title/metadata similarity does not guarantee identical video binary. "
            "Manual review and explicit confirmation required before retry."
        )
        return (ReconciliationResult.UNCERTAIN, candidate_vid, reason)

    except Exception as err:
        return (
            ReconciliationResult.UNCERTAIN,
            None,
            f"Error during YouTube reconciliation check: {err}. Manual review required.",
        )


def check_channel_recent_video_by_title(
    youtube: Any,
    title: str,
    description: Optional[str] = None,
    publish_at: Optional[str] = None,
    max_check: int = 25,
) -> Optional[str]:
    """Compatibility wrapper around check_channel_upload_reconciliation."""
    status, video_id, _ = check_channel_upload_reconciliation(
        youtube=youtube,
        title=title,
        description=description,
        publish_at=publish_at,
        max_check=max_check,
    )
    return video_id if status == ReconciliationResult.CONFIRMED_MATCH else None


from datetime import datetime, timezone


def _extract_preserved_status_fields(remote_status: Dict[str, Any]) -> Dict[str, Any]:
    """Preserves safe non-schedule status attributes during YouTube Studio metadata updates."""
    out: Dict[str, Any] = {}
    for key in (
        "embeddable",
        "license",
        "publicStatsViewable",
        "madeForKids",
        "selfDeclaredMadeForKids",
        "containsSyntheticMedia",
    ):
        if key in remote_status and remote_status[key] is not None:
            out[key] = remote_status[key]
    return out


def _classify_youtube_api_error(exc: Exception, video_id: Optional[str] = None) -> Dict[str, Any]:
    """Maps Google API / transport exceptions into structured Batch B error codes."""
    import planner_service

    msg = str(exc)
    low = msg.lower()
    if isinstance(exc, HttpError):
        code = int(getattr(exc.resp, "status", 0) or 0)
        if code in (401, 403) and any(k in low for k in ("insufficient", "permission", "scope", "unauthorized", "forbidden", "auth")):
            return planner_service.build_planner_error(
                "OAUTH_SCOPE_UPGRADE_REQUIRED",
                "YouTube API rejected modification due to missing or revoked permissions (youtube.force-ssl required).",
                target_id=video_id,
                auth_required=True,
                retry_safe=True,
            )
        if "quotaexceeded" in low or ("quota" in low and code == 403):
            return planner_service.build_planner_error(
                "YOUTUBE_QUOTA_EXCEEDED",
                "YouTube API quota exceeded. Local schedule was not modified.",
                target_id=video_id,
                retry_safe=True,
            )
        if code == 404:
            return planner_service.build_planner_error(
                "VIDEO_NOT_FOUND",
                f"YouTube video '{video_id}' was not found.",
                target_id=video_id,
                reconciliation_required=True,
                retry_safe=False,
            )
    if any(k in low for k in ("timeout", "timed out", "connectionreset", "broken pipe", "eof", "ssl")):
        return planner_service.build_planner_error(
            "REMOTE_UPDATE_UNCERTAIN",
            f"YouTube request timed out or lost connection for video '{video_id}'. Reconciliation required before retrying.",
            target_id=video_id,
            reconciliation_required=True,
            retry_safe=False,
        )
    return planner_service.build_planner_error(
        "YOUTUBE_API_ERROR",
        f"YouTube API error for video '{video_id}': {msg}",
        target_id=video_id,
        retry_safe=True,
    )


def reschedule_uploaded_video(
    youtube,
    upload_record: Dict[str, Any],
    new_publish_at_utc: str,
    *,
    expected_channel_id: Optional[str] = None,
    db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Safely reschedules an already-uploaded private/scheduled YouTube video via videos.update.
    Never holds a SQLite transaction lock across YouTube HTTP requests.
    """
    import database
    import planner_service

    upload_id = int(upload_record["id"])
    video_id = (upload_record.get("video_id") or "").strip()
    if not video_id:
        return planner_service.build_planner_error(
            "MISSING_VIDEO_ID",
            "Upload record does not have a YouTube video_id.",
            target_id=str(upload_id),
            retry_safe=False,
        )

    dt_target = database.parse_utc_iso_canonical(new_publish_at_utc)
    if not dt_target:
        return planner_service.build_planner_error(
            "INVALID_TIMESTAMP",
            f"Invalid target UTC timestamp '{new_publish_at_utc}'.",
            target_id=video_id,
        )
    target_utc_iso = database.format_utc_iso_canonical(dt_target)
    old_utc = upload_record.get("publish_at")

    try:
        list_resp = youtube.videos().list(part="status,snippet", id=video_id).execute()
    except Exception as exc:
        err = _classify_youtube_api_error(exc, video_id=video_id)
        database.update_upload_schedule_state(
            upload_id, last_schedule_error=err["message"], youtube_sync_state="error", db_path=db_path
        )
        return err

    items = list_resp.get("items") or []
    if not items:
        database.update_upload_schedule_state(
            upload_id,
            youtube_sync_state="missing",
            last_schedule_error="Video missing on YouTube during reschedule pre-check.",
            youtube_last_synced_at=database.format_utc_iso_canonical(datetime.now(timezone.utc)),
            db_path=db_path,
        )
        return planner_service.build_planner_error(
            "VIDEO_NOT_FOUND",
            f"Video '{video_id}' does not exist on the authorized channel.",
            target_id=video_id,
            reconciliation_required=True,
            retry_safe=False,
        )

    remote = items[0]
    remote_snippet = remote.get("snippet") or {}
    remote_status = remote.get("status") or {}
    remote_channel = remote_snippet.get("channelId")
    if expected_channel_id and remote_channel and remote_channel != expected_channel_id:
        return planner_service.build_planner_error(
            "CHANNEL_MISMATCH",
            f"Video belongs to channel {remote_channel}, expected {expected_channel_id}.",
            target_id=video_id,
            retry_safe=False,
        )

    remote_privacy = (remote_status.get("privacyStatus") or "").lower()
    remote_pub = remote_status.get("publishAt")
    if remote_privacy == "public" and not remote_pub:
        now_utc_iso = database.format_utc_iso_canonical(datetime.now(timezone.utc))
        database.update_upload_schedule_state(
            upload_id,
            status="published",
            youtube_sync_state="published",
            youtube_last_synced_at=now_utc_iso,
            pending_target_publish_at=None,
            db_path=db_path,
        )
        return planner_service.build_planner_error(
            "ALREADY_PUBLISHED",
            f"Video '{video_id}' is already live public on YouTube and cannot be rescheduled.",
            target_id=video_id,
            retry_safe=False,
        )

    # Record intended target before HTTP mutation so timeouts reconcile safely after restart
    database.update_upload_schedule_state(
        upload_id,
        pending_target_publish_at=target_utc_iso,
        channel_id=remote_channel,
        db_path=db_path,
    )

    body_status = _extract_preserved_status_fields(remote_status)
    body_status["privacyStatus"] = "private"
    body_status["publishAt"] = target_utc_iso

    try:
        update_resp = youtube.videos().update(
            part="status",
            body={"id": video_id, "status": body_status},
        ).execute()
    except Exception as exc:
        err = _classify_youtube_api_error(exc, video_id=video_id)
        is_uncertain = err["error_code"] == "REMOTE_UPDATE_UNCERTAIN"
        database.update_upload_schedule_state(
            upload_id,
            youtube_sync_state="uncertain" if is_uncertain else "error",
            last_schedule_error=err["message"],
            pending_target_publish_at=target_utc_iso if is_uncertain else None,
            db_path=db_path,
        )
        return err

    returned_status = (update_resp or {}).get("status") or {}
    actual_pub_raw = returned_status.get("publishAt") or target_utc_iso
    actual_pub_dt = database.parse_utc_iso_canonical(actual_pub_raw)
    actual_pub_iso = database.format_utc_iso_canonical(actual_pub_dt) if actual_pub_dt else target_utc_iso
    now_utc_iso = database.format_utc_iso_canonical(datetime.now(timezone.utc))

    database.update_upload_schedule_state(
        upload_id,
        status="scheduled",
        publish_at=actual_pub_iso,
        youtube_publish_at=actual_pub_iso,
        youtube_sync_state="synced",
        youtube_last_synced_at=now_utc_iso,
        last_schedule_error=None,
        pending_target_publish_at=None,
        channel_id=remote_channel,
        db_path=db_path,
    )
    database.append_schedule_audit_log(
        item_kind="upload",
        item_id=str(upload_id),
        action="reschedule_remote",
        old_slot_utc=old_utc,
        new_slot_utc=actual_pub_iso,
        old_status=upload_record.get("status"),
        new_status="scheduled",
        reason=f"YouTube videos.update confirmed publishAt={actual_pub_iso}",
        details={"video_id": video_id},
        db_path=db_path,
    )
    return {
        "ok": True,
        "kind": "upload",
        "id": str(upload_id),
        "video_id": video_id,
        "status": "scheduled",
        "privacy_status": "private",
        "publish_at": actual_pub_iso,
        "scheduled_time": database.format_ist_display(actual_pub_iso),
        "youtube_sync_state": "synced",
    }


def unschedule_uploaded_video(
    youtube,
    upload_record: Dict[str, Any],
    *,
    expected_channel_id: Optional[str] = None,
    db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Removes scheduled publication from an uploaded video while keeping it PRIVATE on YouTube.
    Never calls videos.delete and never changes privacy to public.
    """
    import database
    import planner_service

    upload_id = int(upload_record["id"])
    video_id = (upload_record.get("video_id") or "").strip()
    if not video_id:
        return planner_service.build_planner_error(
            "MISSING_VIDEO_ID",
            "Upload record does not have a YouTube video_id.",
            target_id=str(upload_id),
            retry_safe=False,
        )
    old_utc = upload_record.get("publish_at")

    try:
        list_resp = youtube.videos().list(part="status,snippet", id=video_id).execute()
    except Exception as exc:
        return _classify_youtube_api_error(exc, video_id=video_id)

    items = list_resp.get("items") or []
    if not items:
        database.update_upload_schedule_state(
            upload_id,
            youtube_sync_state="missing",
            last_schedule_error="Video missing on YouTube during unschedule check.",
            db_path=db_path,
        )
        return planner_service.build_planner_error(
            "VIDEO_NOT_FOUND",
            f"Video '{video_id}' was not found on YouTube.",
            target_id=video_id,
            reconciliation_required=True,
            retry_safe=False,
        )

    remote = items[0]
    remote_snippet = remote.get("snippet") or {}
    remote_status = remote.get("status") or {}
    remote_channel = remote_snippet.get("channelId")
    if expected_channel_id and remote_channel and remote_channel != expected_channel_id:
        return planner_service.build_planner_error(
            "CHANNEL_MISMATCH",
            f"Video belongs to channel {remote_channel}, expected {expected_channel_id}.",
            target_id=video_id,
            retry_safe=False,
        )

    if (remote_status.get("privacyStatus") or "").lower() == "public" and not remote_status.get("publishAt"):
        return planner_service.build_planner_error(
            "ALREADY_PUBLISHED",
            f"Video '{video_id}' is already live public on YouTube and cannot be unscheduled.",
            target_id=video_id,
            retry_safe=False,
        )

    body_status = _extract_preserved_status_fields(remote_status)
    body_status["privacyStatus"] = "private"
    # Explicitly omit publishAt so YouTube clears the scheduled release while keeping video private.

    try:
        update_resp = youtube.videos().update(
            part="status",
            body={"id": video_id, "status": body_status},
        ).execute()
    except Exception as exc:
        err = _classify_youtube_api_error(exc, video_id=video_id)
        database.update_upload_schedule_state(
            upload_id,
            youtube_sync_state="uncertain" if err["error_code"] == "REMOTE_UPDATE_UNCERTAIN" else "error",
            last_schedule_error=err["message"],
            db_path=db_path,
        )
        return err

    returned_status = (update_resp or {}).get("status") or {}
    if returned_status.get("publishAt"):
        return planner_service.build_planner_error(
            "UNSCHEDULE_NOT_CONFIRMED",
            f"YouTube still returned publishAt={returned_status.get('publishAt')} after unschedule.",
            target_id=video_id,
            reconciliation_required=True,
        )

    now_utc_iso = database.format_utc_iso_canonical(datetime.now(timezone.utc))
    database.update_upload_schedule_state(
        upload_id,
        status="uploaded",
        publish_at=None,
        youtube_publish_at=None,
        youtube_sync_state="unscheduled",
        youtube_last_synced_at=now_utc_iso,
        last_schedule_error=None,
        pending_target_publish_at=None,
        channel_id=remote_channel,
        db_path=db_path,
    )
    database.append_schedule_audit_log(
        item_kind="upload",
        item_id=str(upload_id),
        action="unschedule_remote",
        old_slot_utc=old_utc,
        new_slot_utc=None,
        old_status=upload_record.get("status"),
        new_status="uploaded",
        reason="Unscheduled video on YouTube (kept private, video retained)",
        details={"video_id": video_id},
        db_path=db_path,
    )
    return {
        "ok": True,
        "kind": "upload",
        "id": str(upload_id),
        "video_id": video_id,
        "status": "uploaded",
        "privacy_status": "private",
        "publish_at": None,
        "youtube_sync_state": "unscheduled",
    }


def reconcile_videos_with_youtube(
    youtube,
    *,
    video_ids: Optional[List[str]] = None,
    max_batch_size: int = 50,
    include_historical: bool = False,
    max_historical: int = 100,
    db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Authoritatively reconciles local upload records against YouTube Studio using
    batched videos.list(part="status,snippet") calls (<= 50 IDs per request).
    Includes scheduled/unverified records AND never-synchronized immediate uploads
    (status='uploaded' with youtube_last_synced_at IS NULL). When include_historical=True,
    also checks up to max_historical previously published rows to reconcile visibility drift.
    """
    import database
    import settings_service

    t0 = time.monotonic()
    conn = database.get_connection(db_path)
    try:
        if video_ids:
            placeholders = ",".join("?" for _ in video_ids)
            rows = conn.execute(
                f"SELECT * FROM uploads WHERE video_id IN ({placeholders})",
                video_ids,
            ).fetchall()
            targets = [dict(r) for r in rows]
        else:
            rows = conn.execute(
                """
                SELECT * FROM uploads
                WHERE video_id IS NOT NULL AND TRIM(video_id) != ''
                  AND (status = 'scheduled'
                       OR youtube_sync_state IN ('unverified', 'stale_unverified', 'uncertain', 'drifted', 'error')
                       OR pending_target_publish_at IS NOT NULL
                       OR (status = 'uploaded' AND (youtube_last_synced_at IS NULL OR TRIM(youtube_last_synced_at) = '')))
                ORDER BY id DESC
                """
            ).fetchall()
            targets = [dict(r) for r in rows]
            if include_historical and int(max_historical or 0) > 0:
                seen_ids = {int(t["id"]) for t in targets}
                hist_rows = conn.execute(
                    """
                    SELECT * FROM uploads
                    WHERE video_id IS NOT NULL AND TRIM(video_id) != ''
                      AND status = 'published'
                    ORDER BY COALESCE(youtube_last_synced_at, '') ASC, id DESC
                    LIMIT ?
                    """,
                    (max(1, min(200, int(max_historical))),),
                ).fetchall()
                for hr in hist_rows:
                    if int(hr["id"]) not in seen_ids:
                        targets.append(dict(hr))
                        seen_ids.add(int(hr["id"]))
    finally:
        conn.close()

    if not targets:
        now_iso = database.format_utc_iso_canonical(datetime.now(timezone.utc))
        database.set_planner_meta("last_youtube_sync_at", now_iso, db_path=db_path)
        return {
            "ok": True,
            "checked": 0,
            "published": [],
            "drifted": [],
            "unscheduled": [],
            "visibility_updated": [],
            "missing": [],
            "synced": [],
            "sync_duration_ms": round((time.monotonic() - t0) * 1000.0, 2),
        }

    batch_size = max(1, min(50, int(max_batch_size)))
    remote_map: Dict[str, Dict[str, Any]] = {}
    vid_list = []
    seen_v = set()
    for t in targets:
        vid = (t.get("video_id") or "").strip()
        if vid and vid not in seen_v:
            seen_v.add(vid)
            vid_list.append(vid)

    usage_src = "dry_run" if os.environ.get("SHORTSUPLOADER_DRY_RUN") == "1" else "locally_observed"
    try:
        for i in range(0, len(vid_list), batch_size):
            chunk = vid_list[i : i + batch_size]
            resp = youtube.videos().list(part="status,snippet", id=",".join(chunk)).execute()
            try:
                settings_service.record_api_usage(
                    provider="youtube",
                    operation="videos.list",
                    observed_requests=1,
                    estimated_units=0,
                    status="ok",
                    source_type=usage_src,
                    db_path=db_path,
                )
            except Exception as _dbg_exc:
                logging.getLogger("ShortsUploader").debug("youtube_upload.py:%d ignored %s", 919, type(_dbg_exc).__name__)
            for item in resp.get("items") or []:
                if item.get("id"):
                    remote_map[item["id"]] = item
    except Exception as exc:
        try:
            settings_service.record_api_usage(
                provider="youtube",
                operation="videos.list",
                observed_requests=1,
                estimated_units=0,
                status="error",
                source_type=usage_src,
                db_path=db_path,
            )
        except Exception as _dbg_exc:
            logging.getLogger("ShortsUploader").debug("youtube_upload.py:%d ignored %s", 935, type(_dbg_exc).__name__)
        err = _classify_youtube_api_error(exc)
        err["checked"] = 0
        err["sync_duration_ms"] = round((time.monotonic() - t0) * 1000.0, 2)
        return err

    now_iso = database.format_utc_iso_canonical(datetime.now(timezone.utc))
    published_list: List[Dict[str, Any]] = []
    drifted_list: List[Dict[str, Any]] = []
    unscheduled_list: List[Dict[str, Any]] = []
    visibility_updated_list: List[Dict[str, Any]] = []
    missing_list: List[Dict[str, Any]] = []
    synced_list: List[Dict[str, Any]] = []

    for rec in targets:
        uid = int(rec["id"])
        vid = (rec.get("video_id") or "").strip()
        old_status = (rec.get("status") or "").lower()
        old_privacy = (rec.get("privacy_status") or "private").lower()
        old_pub = rec.get("publish_at")
        remote = remote_map.get(vid)

        if not remote:
            database.update_upload_schedule_state(
                uid,
                youtube_sync_state="missing",
                youtube_last_synced_at=now_iso,
                last_schedule_error="Video missing from YouTube Studio (deleted or inaccessible).",
                db_path=db_path,
            )
            missing_list.append({"upload_id": uid, "video_id": vid, "title": rec.get("title")})
            continue

        r_status = remote.get("status") or {}
        r_snippet = remote.get("snippet") or {}
        r_privacy = (r_status.get("privacyStatus") or "private").lower()
        r_upload_status = (r_status.get("uploadStatus") or "").lower()
        r_pub_raw = r_status.get("publishAt")
        r_pub_dt = database.parse_utc_iso_canonical(r_pub_raw) if r_pub_raw else None
        r_pub_iso = database.format_utc_iso_canonical(r_pub_dt) if r_pub_dt else None
        r_channel = r_snippet.get("channelId")

        if r_upload_status in ("failed", "rejected"):
            database.update_upload_schedule_state(
                uid,
                privacy_status=r_privacy,
                youtube_sync_state="error",
                youtube_last_synced_at=now_iso,
                last_schedule_error=f"YouTube reported uploadStatus='{r_upload_status}'.",
                channel_id=r_channel,
                db_path=db_path,
            )
            synced_list.append({"upload_id": uid, "video_id": vid, "upload_status": r_upload_status})
            continue

        if r_privacy != old_privacy:
            visibility_updated_list.append({
                "upload_id": uid,
                "video_id": vid,
                "old_privacy": old_privacy,
                "new_privacy": r_privacy,
            })

        if r_privacy == "public" and not r_pub_iso:
            database.update_upload_schedule_state(
                uid,
                status="published",
                privacy_status=r_privacy,
                youtube_sync_state="published",
                youtube_last_synced_at=now_iso,
                pending_target_publish_at=None,
                last_schedule_error=None,
                channel_id=r_channel,
                db_path=db_path,
            )
            if old_status != "published" or old_privacy != r_privacy:
                database.append_schedule_audit_log(
                    item_kind="upload",
                    item_id=str(uid),
                    action="sync_published" if old_status != "published" else "sync_visibility_changed",
                    old_slot_utc=old_pub,
                    new_slot_utc=old_pub,
                    old_status=old_status,
                    new_status="published",
                    reason="Confirmed live public on YouTube" if old_status != "published" else f"Visibility updated {old_privacy} -> {r_privacy}",
                    details={"video_id": vid, "old_privacy": old_privacy, "new_privacy": r_privacy},
                    db_path=db_path,
                )
            if old_status != "published":
                published_list.append({"upload_id": uid, "video_id": vid, "title": rec.get("title")})
            else:
                synced_list.append({"upload_id": uid, "video_id": vid, "privacy_status": r_privacy})
        elif r_pub_iso:
            old_dt = database.parse_utc_iso_canonical(old_pub) if old_pub else None
            old_iso_norm = database.format_utc_iso_canonical(old_dt) if old_dt else None
            pending_dt = database.parse_utc_iso_canonical(rec.get("pending_target_publish_at")) if rec.get("pending_target_publish_at") else None
            pending_iso_norm = database.format_utc_iso_canonical(pending_dt) if pending_dt else None

            if old_iso_norm != r_pub_iso and pending_iso_norm != r_pub_iso:
                database.update_upload_schedule_state(
                    uid,
                    status="scheduled",
                    privacy_status=r_privacy,
                    publish_at=r_pub_iso,
                    youtube_publish_at=r_pub_iso,
                    youtube_sync_state="synced",
                    youtube_last_synced_at=now_iso,
                    pending_target_publish_at=None,
                    last_schedule_error=None,
                    channel_id=r_channel,
                    db_path=db_path,
                )
                database.append_schedule_audit_log(
                    item_kind="upload",
                    item_id=str(uid),
                    action="sync_reconcile_drift",
                    old_slot_utc=old_pub,
                    new_slot_utc=r_pub_iso,
                    old_status=old_status,
                    new_status="scheduled",
                    reason="Adopted updated schedule from YouTube Studio",
                    details={"video_id": vid},
                    db_path=db_path,
                )
                drifted_list.append({
                    "upload_id": uid,
                    "video_id": vid,
                    "old_publish_at": old_pub,
                    "new_publish_at": r_pub_iso,
                })
            else:
                database.update_upload_schedule_state(
                    uid,
                    status="scheduled",
                    privacy_status=r_privacy,
                    publish_at=r_pub_iso,
                    youtube_publish_at=r_pub_iso,
                    youtube_sync_state="synced",
                    youtube_last_synced_at=now_iso,
                    pending_target_publish_at=None,
                    last_schedule_error=None,
                    channel_id=r_channel,
                    db_path=db_path,
                )
                synced_list.append({"upload_id": uid, "video_id": vid, "publish_at": r_pub_iso})
        else:
            # Remote is private/unlisted with NO publishAt
            if old_status == "scheduled" or old_pub:
                database.update_upload_schedule_state(
                    uid,
                    status="uploaded",
                    privacy_status=r_privacy,
                    publish_at=None,
                    youtube_publish_at=None,
                    youtube_sync_state="unscheduled",
                    youtube_last_synced_at=now_iso,
                    pending_target_publish_at=None,
                    last_schedule_error=None,
                    channel_id=r_channel,
                    db_path=db_path,
                )
                database.append_schedule_audit_log(
                    item_kind="upload",
                    item_id=str(uid),
                    action="sync_reconcile_unscheduled",
                    old_slot_utc=old_pub,
                    new_slot_utc=None,
                    old_status=old_status,
                    new_status="uploaded",
                    reason="Video unscheduled externally on YouTube Studio",
                    details={"video_id": vid, "new_privacy": r_privacy},
                    db_path=db_path,
                )
                unscheduled_list.append({"upload_id": uid, "video_id": vid})
            elif old_status == "published":
                # Previously public video was changed to private/unlisted in YouTube Studio
                database.update_upload_schedule_state(
                    uid,
                    status="uploaded",
                    privacy_status=r_privacy,
                    youtube_sync_state="synced",
                    youtube_last_synced_at=now_iso,
                    pending_target_publish_at=None,
                    last_schedule_error=None,
                    channel_id=r_channel,
                    db_path=db_path,
                )
                database.append_schedule_audit_log(
                    item_kind="upload",
                    item_id=str(uid),
                    action="sync_visibility_changed",
                    old_slot_utc=old_pub,
                    new_slot_utc=old_pub,
                    old_status=old_status,
                    new_status="uploaded",
                    reason=f"Visibility changed on YouTube Studio: {old_privacy} -> {r_privacy}",
                    details={"video_id": vid, "old_privacy": old_privacy, "new_privacy": r_privacy},
                    db_path=db_path,
                )
                synced_list.append({"upload_id": uid, "video_id": vid, "privacy_status": r_privacy})
            else:
                # Immediate private/unlisted upload confirmed on YouTube (never scheduled)
                database.update_upload_schedule_state(
                    uid,
                    status="uploaded",
                    privacy_status=r_privacy,
                    youtube_sync_state="synced",
                    youtube_last_synced_at=now_iso,
                    pending_target_publish_at=None,
                    last_schedule_error=None,
                    channel_id=r_channel,
                    db_path=db_path,
                )
                synced_list.append({"upload_id": uid, "video_id": vid, "publish_at": None, "privacy_status": r_privacy})

    database.set_planner_meta("last_youtube_sync_at", now_iso, db_path=db_path)
    return {
        "ok": True,
        "checked": len(targets),
        "published": published_list,
        "drifted": drifted_list,
        "unscheduled": unscheduled_list,
        "visibility_updated": visibility_updated_list,
        "missing": missing_list,
        "synced": synced_list,
        "last_youtube_sync_at": now_iso,
        "sync_duration_ms": round((time.monotonic() - t0) * 1000.0, 2),
    }


def main() -> int:
    env_path = PROJECT_DIR / ".env"
    load_dotenv(dotenv_path=env_path)

    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        print("\n[ERROR] GEMINI_API_KEY is not set.")
        print(f"Please check your .env file at '{env_path}'.")
        return 1

    parser = argparse.ArgumentParser(
        description="YouTube Shorts Uploader with Gemini Video Analysis, Resumable Uploads & Native Scheduling"
    )
    parser.add_argument(
        "--video",
        "-v",
        type=str,
        default=str(DEFAULT_VIDEO_PATH),
        help=f"Path to the video file (default: {DEFAULT_VIDEO_PATH})",
    )
    parser.add_argument(
        "--upload",
        action="store_true",
        help="Perform real upload to YouTube (default is dry-run mode)",
    )
    parser.add_argument(
        "--visibility",
        "--privacy",
        dest="visibility",
        type=str,
        default=os.environ.get("YOUTUBE_VISIBILITY", "private").lower(),
        choices=["private", "unlisted", "public"],
        help="YouTube video visibility (default: private; accepts 'private', 'unlisted', 'public')",
    )
    parser.add_argument(
        "--publish-at",
        type=str,
        default=None,
        help="Future UTC ISO 8601 timestamp for YouTube native scheduled publishing (e.g. 2026-11-22T03:30:00.000Z)",
    )
    parser.add_argument(
        "--category",
        type=str,
        default=os.environ.get("YOUTUBE_CATEGORY_ID", DEFAULT_CATEGORY_ID),
        help=f"YouTube video category ID (default: {DEFAULT_CATEGORY_ID} - Gaming)",
    )
    parser.add_argument(
        "--model",
        "-m",
        type=str,
        default=os.environ.get("GEMINI_MODEL", DEFAULT_PRIMARY_MODEL),
        help=f"Primary Gemini model (default: {DEFAULT_PRIMARY_MODEL})",
    )
    parser.add_argument(
        "--fallback-models",
        type=str,
        default=os.environ.get("GEMINI_FALLBACK_MODELS", ",".join(DEFAULT_FALLBACK_MODELS)),
        help="Comma-separated fallback models in priority order",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Bypass SHA-256 duplicate detection check",
    )
    parser.add_argument(
        "--register",
        type=str,
        metavar="VIDEO_ID",
        default=None,
        help="Register the specified video file as already uploaded with this YouTube video ID and exit",
    )
    args = parser.parse_args()

    video_path = Path(args.video).resolve()
    if not video_path.is_file():
        print(f"\n[ERROR] Video file not found: {video_path}")
        return 1

    # Optional Quick Registration Mode
    if args.register:
        from register_clip import register_video
        try:
            record = register_video(
                video_path=video_path,
                video_id=args.register,
                privacy_status=args.visibility,
                category_id=args.category,
            )
            print(f"\n[SUCCESS] Registered '{record['file_name']}' with Video ID '{record['video_id']}' in database.")
            return 0
        except Exception as err:
            print(f"\n[ERROR] Failed to register: {err}")
            return 1

    # 1. SHA-256 Duplicate Check
    file_hash = compute_sha256(video_path)
    duplicate_record = check_duplicate(video_path)

    if duplicate_record and not args.force:
        print("\n" + "=" * 65)
        print("  [DUPLICATE DETECTED] Video Already Uploaded!")
        print("=" * 65)
        print(f"  File Name:   {video_path.name}")
        print(f"  SHA-256:     {duplicate_record['sha256']}")
        print(f"  Video ID:    {duplicate_record['video_id']}")
        print(f"  Title:       {duplicate_record.get('title', 'N/A')}")
        print(f"  Status:      {duplicate_record.get('status', 'uploaded').upper()}")
        print(f"  Visibility:  {duplicate_record.get('privacy_status', 'N/A').upper()}")
        if duplicate_record.get("publish_at"):
            print(f"  PublishAt:   {duplicate_record['publish_at']} ({utc_to_ist_str(duplicate_record['publish_at'])})")
        print(f"  Watch URL:   https://youtu.be/{duplicate_record['video_id']}")
        print(f"  Uploaded At: {duplicate_record['uploaded_at']} (via {duplicate_record['source']})")
        print("=" * 65)
        print("\nUpload aborted to prevent duplicate uploads to your YouTube channel.")
        print("To bypass this check and upload anyway, add the --force flag.")
        return 0

    is_dry_run = not args.upload

    # 2. YouTube Authentication and Channel Verification
    print("\n" + "=" * 65)
    print("  Step 1: Verifying YouTube Channel Authorization")
    print("=" * 65)

    try:
        youtube = get_youtube_client()
        channel_info = get_authorized_channel(youtube)
        display_channel_info(channel_info)
    except FileNotFoundError as fnf_err:
        print(f"\n[AUTH ERROR] {fnf_err}")
        return 1
    except Exception as auth_err:
        print(f"\n[AUTH ERROR] Failed to authenticate with YouTube: {auth_err}")
        print("Run `python youtube_auth.py` to complete the initial OAuth sign-in.")
        return 1

    # 3. Gemini Video Understanding Analysis
    print("\n" + "=" * 65)
    print("  Step 2: Gemini Video Understanding & Metadata Generation")
    print("=" * 65)

    primary_model = args.model.strip()
    raw_fallbacks = [m.strip() for m in args.fallback_models.split(",") if m.strip()]
    model_chain: List[str] = [primary_model]
    for fb in raw_fallbacks:
        if fb not in model_chain:
            model_chain.append(fb)

    print(f"Target Video:    {video_path.name} (SHA-256: {file_hash[:16]}...)")
    print(f"Primary Model:   {primary_model}")
    print(f"Fallback Models: {', '.join(model_chain[1:]) if len(model_chain) > 1 else 'None'}")

    try:
        parsed_creator, _ = parse_creator_from_filename(video_path.name)
        if parsed_creator:
            print(f"Creator Context: {parsed_creator} (detected from filename)")
        gemini_result = analyze_video_with_fallbacks(
            video_path=video_path,
            api_key=api_key,
            models_to_try=model_chain,
            max_retries_per_model=3,
            creator=parsed_creator,
        )
    except Exception as gemini_err:
        print(f"\n[GEMINI ERROR] Video analysis failed: {gemini_err}")
        return 1

    shorts_meta = build_shorts_metadata(gemini_result, creator=parsed_creator)

    # 4. Display Prepared Metadata
    print("\n" + "=" * 65)
    print("  Step 3: Prepared YouTube Shorts Metadata")
    print("=" * 65)
    print(f"Title:       {shorts_meta['title']}")
    if args.publish_at:
        print(f"Mode:        SERVER-SIDE SCHEDULED PUBLISHING")
        print(f"PublishAt:   {args.publish_at} ({utc_to_ist_str(args.publish_at)})")
        print(f"Initial:     PRIVATE (Auto-releases to PUBLIC at scheduled time)")
    else:
        print(f"Visibility:  {args.visibility.upper()}")
    print(f"Category ID: {args.category} (Gaming)")
    print(f"\nDescription:\n{shorts_meta['description']}")
    print(f"\nUnique Hashtags ({len(shorts_meta['hashtags'])}):")
    print(f"  {' '.join(shorts_meta['hashtags'])}")
    print(f"\nUnique Search Tags ({len(shorts_meta['tags'])}):")
    print(f"  {', '.join(shorts_meta['tags'])}")
    print("=" * 65)

    # 5. Dry-Run Handling
    if is_dry_run:
        print("\n" + "*" * 65)
        print("  [DRY-RUN MODE] (Default)")
        print("  Metadata generated, duplicate check passed, and payload verified.")
        print("  NO video was uploaded to YouTube.")
        print("*" * 65)
        sched_flag = f' --publish-at "{args.publish_at}"' if args.publish_at else f' --visibility {args.visibility}'
        print("\nTo perform an actual upload to your authorized channel:")
        print(f"  .venv\\Scripts\\python.exe youtube_upload.py --upload{sched_flag} --video \"{video_path}\"")
        return 0

    # 6. Explicit User Approval Guard
    print("\n" + "!" * 65)
    print("  EXPLICIT APPROVAL REQUIRED BEFORE REAL UPLOADING")
    print("!" * 65)
    print(f"  Channel:     {channel_info['channel_title']} ({channel_info['channel_id']})")
    print(f"  File:        {video_path.name}")
    print(f"  SHA-256:     {file_hash}")
    if args.publish_at:
        print(f"  Schedule:    {args.publish_at} ({utc_to_ist_str(args.publish_at)})")
        print(f"  Target:      PUBLIC (Server-side scheduled release)")
    else:
        print(f"  Visibility:  {args.visibility.upper()}")
    print(f"  Category:    {args.category} (Gaming)")
    print(f"  Title:       {shorts_meta['title']}")
    print("!" * 65)

    try:
        prompt_text = "\nDo you explicitly approve uploading this video? [yes/no]: "
        confirm = input(prompt_text).strip().lower()
    except (EOFError, KeyboardInterrupt):
        print("\n[CANCELLED] Operation cancelled by user.")
        return 1

    if confirm not in ("yes", "y"):
        print("\n[CANCELLED] Explicit approval not granted. Upload aborted.")
        return 0

    # 7. Execute Resumable Upload
    print("\n" + "=" * 65)
    print("  Step 4: Uploading Video to YouTube")
    print("=" * 65)

    try:
        # Pre-upload reconciliation: Check for existing upload without title-only guessing
        rec_status, rec_vid, rec_reason = check_channel_upload_reconciliation(
            youtube=youtube,
            title=shorts_meta["title"],
            description=shorts_meta["description"],
            publish_at=args.publish_at,
        )
        if rec_status == ReconciliationResult.CONFIRMED_MATCH:
            print(f"\n[CRASH RECOVERY] {rec_reason}")
            print(f"Video already uploaded to YouTube: https://youtu.be/{rec_vid}")
            record_upload(
                file_path=video_path,
                video_id=rec_vid,
                title=shorts_meta["title"],
                privacy_status=args.visibility,
                category_id=args.category,
                publish_at=args.publish_at,
                status="scheduled" if args.publish_at else "uploaded",
                source="reconciliation",
            )
            return 0
        elif rec_status == ReconciliationResult.UNCERTAIN:
            print(f"\n[UNCERTAIN OUTCOME] {rec_reason}")
            print("Upload aborted to avoid potential duplicate. Manual review required.")
            return 1

        upload_response = perform_resumable_upload(
            youtube=youtube,
            video_path=video_path,
            title=shorts_meta["title"],
            description=shorts_meta["description"],
            tags=shorts_meta["tags"],
            privacy_status=args.visibility,
            publish_at=args.publish_at,
            category_id=args.category,
        )

        video_id = upload_response.get("id")
        status_dict = upload_response.get("status", {})
        actual_privacy = status_dict.get("privacyStatus", "unknown").lower()
        actual_publish_at = status_dict.get("publishAt")

        print("\n" + "=" * 65)
        print("  [SUCCESS] Video Upload Complete!")
        print("=" * 65)
        print(f"  Video ID:            {video_id}")
        print(f"  Watch URL:           https://youtu.be/{video_id}")
        print(f"  Studio URL:          https://studio.youtube.com/video/{video_id}/edit")

        # 8. Verify the actual publication status & publishAt returned by YouTube
        if args.publish_at:
            print(f"  Requested PublishAt: {args.publish_at} ({utc_to_ist_str(args.publish_at)})")
            print(f"  Actual PublishAt:    {actual_publish_at} ({utc_to_ist_str(actual_publish_at) if actual_publish_at else 'None'})")
            if actual_publish_at:
                print("  Schedule Status:     VERIFIED (YouTube server confirmed scheduled release)")
                final_status = "scheduled"
            else:
                print("  Schedule Status:     [WARNING] YouTube did not return a publishAt timestamp!")
                final_status = "uploaded"
        else:
            print(f"  Actual Visibility:   {actual_privacy.upper()}")
            final_status = "uploaded"

        # 9. Record in SQLite Database for duplicate prevention and status tracking
        record_upload(
            file_path=video_path,
            video_id=video_id,
            title=shorts_meta["title"],
            privacy_status=actual_privacy,
            category_id=args.category,
            publish_at=actual_publish_at,
            status=final_status,
            source="automated",
        )
        print(f"  Database Status:     Recorded in SQLite as '{final_status.upper()}'.")
        print("=" * 65)
        return 0

    except HttpError as http_err:
        print(f"\n[YOUTUBE API ERROR] Upload failed: HTTP {http_err.resp.status}: {http_err}")
        return 1
    except Exception as upload_err:
        print(f"\n[UPLOAD ERROR] An error occurred during upload: {upload_err}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
