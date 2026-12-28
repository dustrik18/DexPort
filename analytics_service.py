"""
analytics_service.py - Publishing analytics data service for ShortsUploader Stage 10.
Aggregates actual verified published records from uploads.db by IST calendar days.
Excludes scheduled, uploading, failed, or uncertain videos.
Never silently treats scheduled_publish_time as actual publication timestamps.
Explicitly tracks unknown historical publication dates.
"""

from datetime import datetime, date, timedelta, timezone
import logging
from pathlib import Path
import sqlite3
from typing import Any, Dict, List, Optional

logger = logging.getLogger("ShortsUploader")

# Indian Standard Time (UTC+5:30)
IST = timezone(timedelta(hours=5, minutes=30))


def parse_publish_ist_date(timestamp_str: Optional[str]) -> Optional[date]:
    """
    Parses a UTC ISO publication string (e.g. '2026-11-23T17:00:00Z') or SQLite timestamp
    and returns the corresponding IST calendar date.
    Returns None if missing or malformed. Never guesses or substitutes unrelated timestamps.
    """
    if not timestamp_str or not isinstance(timestamp_str, str):
        return None

    clean_str = timestamp_str.strip()
    try:
        # Handle trailing Z
        if clean_str.endswith("Z"):
            clean_str = clean_str[:-1] + "+00:00"

        # Handle SQLite 'YYYY-MM-DD HH:MM:SS'
        if " " in clean_str and "T" not in clean_str:
            clean_str = clean_str.replace(" ", "T") + "+00:00"

        dt = datetime.fromisoformat(clean_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        ist_dt = dt.astimezone(IST)
        return ist_dt.date()
    except (ValueError, TypeError):
        return None


def get_publishing_analytics(
    days: int = 7,
    db_path: Optional[Path] = None,
    now_dt: Optional[datetime] = None,
) -> Dict[str, Any]:
    """
    Computes publishing activity counts by IST calendar day for the requested period.
    - Only includes records where status = 'published'.
    - Uses verified publish_at UTC timestamp if in the past (<= now).
    - Falls back to verified uploaded_at timestamp if publish_at is absent.
    - Tracks unknown/unparseable historical publication dates explicitly under 'unknown_date_count'.
    - Includes zero-count days for complete chronological sequence.
    - End date is today in IST.
    - Validates days parameter (1 <= days <= 90).
    """
    if not isinstance(days, int) or days < 1 or days > 90:
        raise ValueError("Parameter 'days' must be an integer between 1 and 90.")

    import database
    target_db = db_path or database.get_default_db_path()
    current_time = now_dt or datetime.now(IST)
    if current_time.tzinfo is None:
        current_time = current_time.replace(tzinfo=IST)
    else:
        current_time = current_time.astimezone(IST)

    end_d = current_time.date()
    start_d = end_d - timedelta(days=days - 1)

    # Generate complete day sequence in chronological order
    date_sequence: List[date] = [start_d + timedelta(days=i) for i in range(days)]
    date_strings: List[str] = [d.strftime("%Y-%m-%d") for d in date_sequence]

    # Labels: 7 days uses day of week ('Mon', 'Tue'), >7 days uses 'MM/DD'
    if days <= 7:
        labels = [d.strftime("%a") for d in date_sequence]
    else:
        labels = [d.strftime("%m/%d") for d in date_sequence]

    counts_map: Dict[str, int] = {ds: 0 for ds in date_strings}
    unknown_date_count = 0
    now_utc = current_time.astimezone(timezone.utc)

    if target_db.is_file():
        conn = None
        try:
            conn = database.get_connection(target_db, readonly=True)
            cur = conn.cursor()
            # Retrieve publish_at and uploaded_at for verified published videos
            cur.execute("SELECT publish_at, uploaded_at FROM uploads WHERE status = 'published'")
            rows = cur.fetchall()

            for pub_str, up_str in rows:
                target_date: Optional[date] = None
                is_future_pub = False

                # 1. Check publish_at if available (must not be in the future)
                if pub_str:
                    d = parse_publish_ist_date(pub_str)
                    if d:
                        if d <= end_d:
                            target_date = d
                        else:
                            is_future_pub = True

                # 2. If publish_at missing or failed to parse (and not future-dated), check uploaded_at
                if not target_date and not is_future_pub and up_str:
                    d = parse_publish_ist_date(up_str)
                    if d:
                        target_date = d

                # 3. Categorize into date sequence or unknown bucket
                if target_date:
                    date_str = target_date.strftime("%Y-%m-%d")
                    if date_str in counts_map:
                        counts_map[date_str] += 1
                else:
                    unknown_date_count += 1

        except sqlite3.OperationalError:
            # Close previous connection if open before attempting fallback
            if conn:
                try:
                    conn.close()
                except Exception:
                    pass
                conn = None
            # Handle read-only or locked database gracefully using immutable URI
            try:
                uri = f"{target_db.resolve().as_uri()}?immutable=1"
                conn = sqlite3.connect(uri, uri=True)
                cur = conn.cursor()
                cur.execute("SELECT publish_at, uploaded_at FROM uploads WHERE status = 'published'")
                for pub_str, up_str in cur.fetchall():
                    target_date = parse_publish_ist_date(pub_str) or parse_publish_ist_date(up_str)
                    if target_date:
                        date_str = target_date.strftime("%Y-%m-%d")
                        if date_str in counts_map:
                            counts_map[date_str] += 1
                    else:
                        unknown_date_count += 1
            except Exception as e:
                logger.warning(f"[ANALYTICS] Fallback query error: {e}")
        finally:
            if conn:
                try:
                    conn.close()
                except Exception:
                    pass

    ordered_counts = [counts_map[ds] for ds in date_strings]
    total_published_in_period = sum(ordered_counts)

    return {
        "period_days": days,
        "start_date": date_strings[0],
        "end_date": date_strings[-1],
        "dates": date_strings,
        "labels": labels,
        "counts": ordered_counts,
        "total_published": total_published_in_period,
        "unknown_date_count": unknown_date_count,
    }
