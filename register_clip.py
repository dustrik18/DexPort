"""
register_clip.py - Register Previously Uploaded Clips in ShortsUploader

Allows registering manually or previously uploaded video clips (single or bulk)
into the SQLite database to prevent duplicate uploads to YouTube.
"""

import argparse
import csv
import json
import sys
from pathlib import Path
from typing import Dict, List, Optional

from database import check_duplicate, compute_sha256, list_uploads, record_upload


def try_fetch_youtube_details(video_id: str) -> dict:
    """Attempts to fetch title and privacy from YouTube API if authenticated."""
    try:
        from youtube_auth import get_youtube_client
        youtube = get_youtube_client()
        response = youtube.videos().list(id=video_id, part="snippet,status").execute()
        items = response.get("items", [])
        if items:
            item = items[0]
            snippet = item.get("snippet", {})
            status = item.get("status", {})
            return {
                "title": snippet.get("title", ""),
                "privacy_status": status.get("privacyStatus", "public"),
                "category_id": snippet.get("categoryId", "20"),
            }
    except Exception:
        pass
    return {}


def register_video(
    video_path: Path,
    video_id: str,
    title: Optional[str] = None,
    privacy_status: Optional[str] = None,
    category_id: str = "20",
) -> dict:
    """Registers a video in the database with its SHA-256 hash."""
    if not video_path.is_file():
        raise FileNotFoundError(f"Video file not found: {video_path}")

    # Fetch details from YouTube if not explicitly provided
    fetched = {}
    if not title or not privacy_status:
        fetched = try_fetch_youtube_details(video_id)

    final_title = title or fetched.get("title") or video_path.stem
    final_privacy = privacy_status or fetched.get("privacy_status") or "public"
    final_category = category_id or fetched.get("category_id") or "20"

    record = record_upload(
        file_path=video_path,
        video_id=video_id,
        title=final_title,
        privacy_status=final_privacy,
        category_id=final_category,
        source="manual_registration",
    )
    return record


def bulk_register_from_file(file_path: Path) -> List[dict]:
    """Bulk registers clips from a CSV or JSON file."""
    if not file_path.is_file():
        raise FileNotFoundError(f"Mapping file not found: {file_path}")

    results = []

    if file_path.suffix.lower() == ".json":
        data = json.loads(file_path.read_text(encoding="utf-8"))
        for entry in data:
            v_path = Path(entry.get("video") or entry.get("file_path") or entry.get("path", "")).resolve()
            v_id = entry.get("video_id") or entry.get("id", "")
            title = entry.get("title")
            privacy = entry.get("privacy") or entry.get("privacy_status")
            if v_path.is_file() and v_id:
                rec = register_video(v_path, v_id, title=title, privacy_status=privacy)
                results.append(rec)
    else:
        # Assume CSV
        with open(file_path, "r", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            for row in reader:
                # Support various column names
                path_str = row.get("video_path") or row.get("file_path") or row.get("video") or row.get("path")
                vid_str = row.get("video_id") or row.get("id") or row.get("url")
                if not path_str or not vid_str:
                    continue
                v_path = Path(path_str.strip()).resolve()
                v_id = vid_str.strip()
                if "youtu.be/" in v_id:
                    v_id = v_id.split("youtu.be/")[1].split("?")[0].split("&")[0]
                elif "v=" in v_id:
                    v_id = v_id.split("v=")[1].split("&")[0]

                title = row.get("title")
                privacy = row.get("privacy") or row.get("privacy_status")
                if v_path.is_file() and v_id:
                    rec = register_video(v_path, v_id, title=title, privacy_status=privacy)
                    results.append(rec)

    return results


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Register previously uploaded video clips (single or bulk) to prevent duplicate uploads."
    )
    parser.add_argument(
        "--video",
        "-v",
        type=str,
        help="Path to the video file (e.g. D:\\YouTube\\clip_10.mp4)",
    )
    parser.add_argument(
        "--video-id",
        "-id",
        type=str,
        help="YouTube Video ID (e.g. 8-HFXEz_b9c or full URL https://youtu.be/8-HFXEz_b9c)",
    )
    parser.add_argument(
        "--bulk-file",
        "-b",
        type=str,
        help="Path to a CSV or JSON mapping file for bulk registration (e.g. mapping.csv)",
    )
    parser.add_argument(
        "--title",
        "-t",
        type=str,
        default=None,
        help="Video title (optional, fetched from YouTube if omitted)",
    )
    parser.add_argument(
        "--privacy",
        "-p",
        type=str,
        default=None,
        choices=["private", "unlisted", "public"],
        help="Video privacy status on YouTube (optional, fetched if omitted)",
    )
    parser.add_argument(
        "--category",
        "-c",
        type=str,
        default="20",
        help="Category ID (default: 20 - Gaming)",
    )
    parser.add_argument(
        "--list",
        "-l",
        action="store_true",
        help="List all registered uploads in the database",
    )
    args = parser.parse_args()

    if args.list:
        uploads = list_uploads()
        print("=" * 75)
        print(f"  Registered Uploads Database ({len(uploads)} records)")
        print("=" * 75)
        if not uploads:
            print("  (No uploads registered yet)")
        for u in uploads:
            print(f"  [{u['id']}] {u['file_name']}")
            print(f"      Video ID:   {u['video_id']} (https://youtu.be/{u['video_id']})")
            print(f"      Visibility: {u['privacy_status'].upper()} | Category: {u['category_id']} | Source: {u['source']}")
            print(f"      Uploaded:   {u['uploaded_at']}")
            print(f"      SHA-256:    {u['sha256'][:16]}...")
            print("-" * 75)
        return 0

    if args.bulk_file:
        bulk_path = Path(args.bulk_file).resolve()
        try:
            records = bulk_register_from_file(bulk_path)
            print(f"\n[SUCCESS] Bulk registration complete! {len(records)} videos registered.")
            for r in records:
                print(f"  - {r['file_name']} -> {r['video_id']} ({r['title']})")
            return 0
        except Exception as err:
            print(f"\n[ERROR] Bulk registration failed: {err}")
            return 1

    if not args.video or not args.video_id:
        print("[ERROR] Both --video and --video-id (or --bulk-file) are required.")
        print("Usage examples:")
        print("  python register_clip.py --video \"D:\\YouTube\\clip_10.mp4\" --video-id \"8-HFXEz_b9c\"")
        print("  python register_clip.py --bulk-file \"D:\\YouTube\\uploaded_clips.csv\"")
        print("  python register_clip.py --list")
        return 1

    # Extract clean video ID if full URL was pasted
    vid = args.video_id.strip()
    if "youtu.be/" in vid:
        vid = vid.split("youtu.be/")[1].split("?")[0].split("&")[0]
    elif "v=" in vid:
        vid = vid.split("v=")[1].split("&")[0]

    video_path = Path(args.video).resolve()

    try:
        record = register_video(
            video_path=video_path,
            video_id=vid,
            title=args.title,
            privacy_status=args.privacy,
            category_id=args.category,
        )

        print("\n" + "=" * 65)
        print("  [SUCCESS] Clip Registered Successfully!")
        print("=" * 65)
        print(f"  File Name:   {record['file_name']}")
        print(f"  Video ID:    {record['video_id']}")
        print(f"  Title:       {record['title']}")
        print(f"  Visibility:  {record['privacy_status'].upper()}")
        print(f"  Watch URL:   https://youtu.be/{record['video_id']}")
        print(f"  SHA-256:     {record['sha256']}")
        print(f"  Source:      {record['source']}")
        print("=" * 65)
        return 0

    except FileNotFoundError as fnf:
        print(f"\n[ERROR] {fnf}")
        return 1
    except Exception as err:
        print(f"\n[ERROR] Failed to register clip: {err}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
