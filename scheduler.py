"""
scheduler.py - Intelligent Scheduling for YouTube Shorts in Indian Standard Time (IST) & UTC

Enforces a strict daily cap of 10 uploads per day, evenly spaced throughout the
day (between 09:00 and 22:30 IST at 90-minute intervals).
Converts IST timestamps correctly to UTC ISO 8601 for YouTube's native status.publishAt,
and supports scheduling multiple days in advance.
"""

import logging
from datetime import datetime, time as dtime, timedelta, timezone
from pathlib import Path
from typing import List, Optional, Tuple

from database import count_uploads_for_day, get_connection, get_setting

# Indian Standard Time (UTC+05:30)
IST = timezone(timedelta(hours=5, minutes=30), name="IST")

DEFAULT_MAX_UPLOADS_PER_DAY = 10
MAX_UPLOADS_PER_DAY = DEFAULT_MAX_UPLOADS_PER_DAY
MIN_DAILY_CAP = 1
MAX_DAILY_CAP = 50


def get_max_uploads_per_day(db_path: Optional[Path] = None) -> int:
    """
    Retrieves the configured max uploads per day from the settings table in SQLite.
    Supports values from 1 to 50 and falls back to DEFAULT_MAX_UPLOADS_PER_DAY (10).
    """
    try:
        val = get_setting("max_uploads_per_day", default=DEFAULT_MAX_UPLOADS_PER_DAY, db_path=db_path)
        if val is not None:
            return max(MIN_DAILY_CAP, min(MAX_DAILY_CAP, int(val)))
    except Exception as _dbg_exc:
        logging.getLogger("ShortsUploader").debug("scheduler.py:%d ignored %s", 34, type(_dbg_exc).__name__)
    return DEFAULT_MAX_UPLOADS_PER_DAY

# 10 evenly spaced upload slots across active viewing hours (09:00 to 22:30 IST)
STANDARD_SLOTS = [
    dtime(9, 0),    # Slot 1:  09:00 AM IST -> 03:30 UTC
    dtime(10, 30),  # Slot 2:  10:30 AM IST -> 05:00 UTC
    dtime(12, 0),   # Slot 3:  12:00 PM IST -> 06:30 UTC
    dtime(13, 30),  # Slot 4:  01:30 PM IST -> 08:00 UTC
    dtime(15, 0),   # Slot 5:  03:00 PM IST -> 09:30 UTC
    dtime(16, 30),  # Slot 6:  04:30 PM IST -> 11:00 UTC
    dtime(18, 0),   # Slot 7:  06:00 PM IST -> 12:30 UTC
    dtime(19, 30),  # Slot 8:  07:30 PM IST -> 14:00 UTC
    dtime(21, 0),   # Slot 9:  09:00 PM IST -> 15:30 UTC
    dtime(22, 30),  # Slot 10: 10:30 PM IST -> 17:00 UTC
]


def get_now_ist() -> datetime:
    """Returns the current datetime in Indian Standard Time (IST)."""
    return datetime.now(IST)


def ist_to_utc_iso(dt_ist: datetime) -> str:
    """
    Converts an IST datetime to a YouTube-compatible ISO 8601 UTC string.
    Example: 2026-11-22 09:00:00 IST -> 2026-11-22T03:30:00.000Z
    """
    dt_utc = dt_ist.astimezone(timezone.utc)
    return dt_utc.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def parse_utc_iso(utc_str: str) -> Optional[datetime]:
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


def utc_to_ist_str(utc_str: str) -> str:
    """Converts a UTC ISO string to a human-readable IST string."""
    dt_utc = parse_utc_iso(utc_str)
    if not dt_utc:
        return utc_str
    dt_ist = dt_utc.astimezone(IST)
    return dt_ist.strftime("%Y-%m-%d %H:%M:%S IST")


def parse_ist_time(time_str: str) -> Optional[datetime]:
    """Parses an IST formatted string into a timezone-aware datetime object."""
    if not time_str:
        return None
    cleaned = str(time_str).strip()
    if cleaned.endswith(" IST"):
        cleaned = cleaned[:-4].strip()
    
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M"):
        try:
            dt = datetime.strptime(cleaned, fmt)
            return dt.replace(tzinfo=IST)
        except ValueError:
            continue

    try:
        dt = datetime.fromisoformat(cleaned)
        if dt.tzinfo is not None:
            return dt.astimezone(IST)
        return dt.replace(tzinfo=IST)
    except Exception:
        return None


def is_slot_due(scheduled_time_str: str) -> bool:
    """Returns True if the scheduled time has arrived or passed in IST."""
    scheduled_dt = parse_ist_time(scheduled_time_str)
    if not scheduled_dt:
        return True
    return get_now_ist() >= scheduled_dt


def get_scheduled_slots_for_date(date_obj: datetime.date, db_path: Optional[Path] = None) -> List[datetime]:
    """
    Retrieves all unique capacity-reserving slot datetimes already booked for the given IST date.
    Excludes unreserved tentative metadata_ready/pending items and deduplicates uploads vs queue.
    """
    import planner_service

    date_str = date_obj.strftime("%Y-%m-%d")
    conn = get_connection(db_path)
    try:
        items = planner_service._normalize_planner_items_from_conn(conn)
    finally:
        conn.close()

    booked: List[datetime] = []
    seen = set()
    for it in items:
        if not it.get("consumes_capacity") or it.get("release_date_ist") != date_str:
            continue
        utc_iso = it.get("release_utc_iso")
        if not utc_iso:
            continue
        dt_utc = parse_utc_iso(utc_iso)
        if dt_utc:
            dt_ist = dt_utc.astimezone(IST)
            k = dt_ist.strftime("%Y-%m-%d %H:%M")
            if k not in seen:
                seen.add(k)
                booked.append(dt_ist)
    return booked


def find_next_available_slot(
    start_from: Optional[datetime] = None,
    exclude_slots: Optional[List[datetime]] = None,
    db_path: Optional[Path] = None,
) -> datetime:
    """
    Calculates the next available upload slot in Indian Standard Time (IST).
    Uses the authoritative planner rules (1-50 cap, weekday/weekend/day overrides,
    blocked slots/days, deduplicated reserving items, and 15m lead-time guard).
    """
    import planner_service

    now = start_from or get_now_ist()
    if now.tzinfo is None:
        now = now.replace(tzinfo=IST)
    else:
        now = now.astimezone(IST)
    cutoff_ist = now + timedelta(minutes=15)
    check_date = now.date()
    exclude_list = [
        (d.replace(tzinfo=IST) if d.tzinfo is None else d.astimezone(IST))
        for d in (exclude_slots or [])
    ]

    conn = get_connection(db_path)
    try:
        rules = planner_service._load_schedule_rules_from_conn(conn)
        items = planner_service._normalize_planner_items_from_conn(conn)
    finally:
        conn.close()

    day_used: dict[str, int] = {}
    day_booked: dict[str, set[str]] = {}
    for it in items:
        if not it.get("consumes_capacity"):
            continue
        d_ist = it.get("release_date_ist")
        hhmm = it.get("release_hhmm_ist")
        if d_ist:
            day_used[d_ist] = day_used.get(d_ist, 0) + 1
            if hhmm:
                day_booked.setdefault(d_ist, set()).add(hhmm)

    for day_offset in range(120):
        target_date = check_date + timedelta(days=day_offset)
        target_date_str = target_date.strftime("%Y-%m-%d")

        rule = planner_service.resolve_day_schedule_rule(target_date_str, rules)
        if not rule["enabled"]:
            continue

        excluded_for_day = [d for d in exclude_list if d.date() == target_date]
        daily_count = day_used.get(target_date_str, 0) + len(excluded_for_day)
        if daily_count >= rule["effective_cap"]:
            continue

        booked_hhmm = set(day_booked.get(target_date_str, set()))
        for d in excluded_for_day:
            booked_hhmm.add(d.strftime("%H:%M"))
        blocked_map = rule["blocked_slots"]

        for hhmm in rule["slots_ist"]:
            if hhmm in blocked_map or hhmm in booked_hhmm:
                continue
            hh, mm = int(hhmm[:2]), int(hhmm[3:5])
            slot_dt = datetime.combine(target_date, dtime(hh, mm), tzinfo=IST)
            if slot_dt <= cutoff_ist:
                continue
            return slot_dt

    return now + timedelta(days=1)


def allocate_batch_slots(
    num_clips: int,
    start_from: Optional[datetime] = None,
    db_path: Optional[Path] = None,
) -> List[Tuple[datetime, str]]:
    """
    Allocates sequential slots for a batch of clips across multiple days.
    Returns a list of (datetime_ist, utc_iso_publish_at) tuples.
    """
    allocated: List[datetime] = []
    results: List[Tuple[datetime, str]] = []

    for _ in range(num_clips):
        next_slot = find_next_available_slot(
            start_from=start_from,
            exclude_slots=allocated,
            db_path=db_path,
        )
        allocated.append(next_slot)
        utc_iso = ist_to_utc_iso(next_slot)
        results.append((next_slot, utc_iso))

    return results


def parse_datetime_local_input(dt_local_str: str) -> Optional[datetime]:
    """
    Parses a scheduling datetime input into a timezone-aware IST datetime.
    - If input is an HTML5 datetime-local string (YYYY-MM-DDTHH:MM without tz),
      treats it as local IST wall-clock time.
    - If input is a UTC ISO string (ending in Z or +00:00), converts UTC to IST,
      accurately shifting hours and dates across midnight.
    - If input has an explicit timezone offset, converts cleanly to IST.
    """
    if not dt_local_str:
        return None
    cleaned = str(dt_local_str).strip()

    # 1. UTC ISO string check (ends in Z or +00:00)
    if cleaned.endswith("Z") or "+00:00" in cleaned or "-00:00" in cleaned:
        dt_utc = parse_utc_iso(cleaned)
        if dt_utc:
            return dt_utc.astimezone(IST)

    # 2. String ending with "IST"
    if cleaned.endswith("IST"):
        return parse_ist_time(cleaned)

    # 3. Standard datetime-local format: YYYY-MM-DDTHH:MM or with tz offset
    try:
        dt = datetime.fromisoformat(cleaned)
        if dt.tzinfo is not None:
            return dt.astimezone(IST)
        return dt.replace(tzinfo=IST)
    except Exception as _dbg_exc:
        logging.getLogger("ShortsUploader").debug("scheduler.py:%d ignored %s", 280, type(_dbg_exc).__name__)

    # 4. Fallback for common space-separated formats
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(cleaned, fmt)
            return dt.replace(tzinfo=IST)
        except ValueError:
            continue

    return None


def validate_future_timestamp(dt: datetime, min_minutes_ahead: int = 15) -> Tuple[bool, str]:
    """
    Validates that a publication timestamp is strictly in the future.
    YouTube requires scheduled timestamps to be in the future.
    """
    now = get_now_ist()
    cutoff = now + timedelta(minutes=min_minutes_ahead)
    if dt < cutoff:
        return (
            False,
            f"Scheduled time must be at least {min_minutes_ahead} minutes in the future (after {cutoff.strftime('%I:%M %p IST')}).",
        )
    return (True, "OK")
