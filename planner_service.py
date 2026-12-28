"""
planner_service.py - Authoritative Scheduling Engine for Stage 11.3D.1 Publishing Planner

Centralizes:
- Daily upload cap enforcement (1-50, default 10)
- Default (09:00-22:30 IST, 90m) + weekday/weekend/day-override schedules & blocks
- Canonical UTC/IST conversions across midnight, month, year, and leap-year boundaries
- Deduplicated daily capacity vs physical upload vs tentative planning accounting
- Concurrency-safe SQLite BEGIN IMMEDIATE slot reservation & batch smart-assignment
- Conflict detection, expired-slot blocking & explicit-consent auto-reassignment
- Machine-readable structured error payloads shared across Planner & Queue APIs
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import database
from logger import IST, logger

DEFAULT_MAX_UPLOADS_PER_DAY = 10
MIN_DAILY_CAP = 1
MAX_DAILY_CAP = 50
MIN_FUTURE_LEAD_MINUTES = 15

DEFAULT_SLOT_STRINGS: List[str] = list(database.DEFAULT_PLANNER_SLOTS_IST)
RESERVING_QUEUE_STATUSES = {"approved", "uploading", "scheduled", "uncertain"}
TENTATIVE_QUEUE_STATUSES = {"pending", "metadata_ready", "preparing", "failed"}
ACTIVE_UPLOAD_STATUSES = {"scheduled", "published", "uploaded", "completed", "private"}


def build_planner_error(
    error_code: str,
    message: str,
    *,
    target_id: Optional[str] = None,
    requested_slot: Optional[str] = None,
    conflicts: Optional[List[Dict[str, Any]]] = None,
    auth_required: bool = False,
    reconciliation_required: bool = False,
    retry_safe: bool = True,
    extra: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Builds the standardized machine-readable error payload for Planner & Queue APIs."""
    payload: Dict[str, Any] = {
        "ok": False,
        "error": message,
        "error_code": error_code,
        "message": message,
        "target_id": target_id,
        "requested_slot": requested_slot,
        "conflicts": conflicts or [],
        "auth_required": bool(auth_required),
        "reconciliation_required": bool(reconciliation_required),
        "retry_safe": bool(retry_safe),
    }
    if extra:
        payload.update(extra)
    return payload


def validate_daily_cap_value(value: Any) -> Tuple[Optional[int], Optional[Dict[str, Any]]]:
    """Validates daily upload cap strictly in 1..50."""
    try:
        if isinstance(value, bool):
            raise ValueError("bool not allowed")
        parsed = int(value)
    except (TypeError, ValueError):
        return None, build_planner_error(
            "INVALID_DAILY_CAP",
            "max_uploads_per_day must be an integer between 1 and 50.",
            retry_safe=True,
        )
    if parsed < MIN_DAILY_CAP or parsed > MAX_DAILY_CAP:
        return None, build_planner_error(
            "INVALID_DAILY_CAP",
            f"max_uploads_per_day must be between {MIN_DAILY_CAP} and {MAX_DAILY_CAP} (got {parsed}).",
            retry_safe=True,
        )
    return parsed, None


def get_max_uploads_per_day(db_path: Optional[Path] = None) -> int:
    """Reads configured daily upload cap from settings, clamped to 1..50 (default 10)."""
    try:
        val = database.get_setting("max_uploads_per_day", default=DEFAULT_MAX_UPLOADS_PER_DAY, db_path=db_path)
        if val is not None:
            return max(MIN_DAILY_CAP, min(MAX_DAILY_CAP, int(val)))
    except Exception:
        pass
    return DEFAULT_MAX_UPLOADS_PER_DAY


def validate_slot_list_ist(slots: Any) -> Tuple[Optional[List[str]], Optional[Dict[str, Any]]]:
    """
    Validates a list of IST slot times ('HH:MM').
    Rejects non-lists, malformed times, duplicates, or > 50 slots.
    """
    if not isinstance(slots, list):
        return None, build_planner_error(
            "INVALID_TEMPLATE_SLOTS",
            "slots must be a JSON array of 'HH:MM' IST time strings.",
            retry_safe=True,
        )
    if len(slots) > MAX_DAILY_CAP:
        return None, build_planner_error(
            "INVALID_TEMPLATE_SLOTS",
            f"A day cannot configure more than {MAX_DAILY_CAP} slots.",
            retry_safe=True,
        )
    normalized: List[str] = []
    seen: Set[str] = set()
    for raw in slots:
        if not isinstance(raw, str):
            return None, build_planner_error(
                "INVALID_TEMPLATE_SLOTS",
                f"Malformed slot entry {raw!r}; expected 'HH:MM'.",
                retry_safe=True,
            )
        text = raw.strip()
        parts = text.split(":")
        if len(parts) != 2 or not (parts[0].isdigit() and parts[1].isdigit()):
            return None, build_planner_error(
                "INVALID_TEMPLATE_SLOTS",
                f"Malformed slot time '{raw}'; expected 24-hour 'HH:MM'.",
                retry_safe=True,
            )
        hh, mm = int(parts[0]), int(parts[1])
        if hh < 0 or hh > 23 or mm < 0 or mm > 59:
            return None, build_planner_error(
                "INVALID_TEMPLATE_SLOTS",
                f"Out-of-range slot time '{raw}'; expected 00:00..23:59.",
                retry_safe=True,
            )
        hhmm = f"{hh:02d}:{mm:02d}"
        if hhmm in seen:
            return None, build_planner_error(
                "DUPLICATE_SLOT_DEFINITION",
                f"Duplicate slot time '{hhmm}' is not allowed.",
                requested_slot=hhmm,
                retry_safe=True,
            )
        seen.add(hhmm)
        normalized.append(hhmm)
    normalized.sort()
    return normalized, None


def validate_date_ist_str(date_ist: Any) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
    """Validates YYYY-MM-DD calendar date."""
    if not isinstance(date_ist, str):
        return None, build_planner_error("INVALID_DATE", "Date must be formatted YYYY-MM-DD.")
    s = date_ist.strip()
    try:
        date.fromisoformat(s)
        return s, None
    except ValueError:
        return None, build_planner_error("INVALID_DATE", f"Invalid calendar date '{date_ist}'.")


def parse_slot_input_to_utc(
    slot_input: str,
) -> Tuple[Optional[datetime], Optional[str], Optional[Dict[str, Any]]]:
    """
    Parses any user/API slot timestamp ('YYYY-MM-DD HH:MM', 'YYYY-MM-DDTHH:MM',
    'YYYY-MM-DD HH:MM:SS IST', ISO UTC '...Z', etc.) cleanly.
    Naive values are interpreted in IST unless explicit UTC/offset suffix is given.
    Returns (utc_dt, ist_display_str, error_payload).
    """
    if not isinstance(slot_input, str) or not slot_input.strip():
        return None, None, build_planner_error("INVALID_TIMESTAMP", "Scheduled timestamp is required.")
    raw = slot_input.strip()

    dt_utc: Optional[datetime] = None
    if raw.endswith("Z") or raw.endswith(" IST") or "+" in raw[10:] or (len(raw) > 19 and "-" in raw[19:]):
        dt_utc = database.parse_utc_iso_canonical(raw)
    else:
        for fmt in (
            "%Y-%m-%d %H:%M:%S",
            "%Y-%m-%d %H:%M",
            "%Y-%m-%dT%H:%M:%S",
            "%Y-%m-%dT%H:%M",
        ):
            try:
                dt_ist = datetime.strptime(raw, fmt).replace(tzinfo=IST)
                dt_utc = dt_ist.astimezone(timezone.utc)
                break
            except ValueError:
                continue

    if dt_utc is None:
        return None, None, build_planner_error(
            "INVALID_TIMESTAMP",
            f"Unrecognized timestamp format '{slot_input}'.",
            requested_slot=slot_input,
        )

    dt_utc = dt_utc.replace(second=0, microsecond=0) if dt_utc.second == 0 else dt_utc.replace(microsecond=0)
    ist_display = database.format_ist_display(dt_utc)
    return dt_utc, ist_display, None


def _load_schedule_rules_from_conn(conn: sqlite3.Connection) -> Dict[str, Any]:
    """Reads global cap, recurring templates, per-day overrides, and blocks on an open connection."""
    val = None
    row_set = conn.execute("SELECT value FROM settings WHERE key = 'max_uploads_per_day'").fetchone()
    if row_set:
        val = row_set[0]
    try:
        global_cap = max(MIN_DAILY_CAP, min(MAX_DAILY_CAP, int(val))) if val is not None else DEFAULT_MAX_UPLOADS_PER_DAY
    except Exception:
        global_cap = DEFAULT_MAX_UPLOADS_PER_DAY

    templates_by_key: Dict[Tuple[str, int], Dict[str, Any]] = {}
    for r in conn.execute("SELECT * FROM schedule_templates").fetchall():
        d = dict(r)
        try:
            d["slots"] = json.loads(d["slots_json"])
        except Exception:
            d["slots"] = list(DEFAULT_SLOT_STRINGS)
        templates_by_key[(d["scope_type"], int(d["day_of_week"]))] = d

    overrides_by_date: Dict[str, Dict[str, Any]] = {}
    for r in conn.execute("SELECT * FROM schedule_day_overrides").fetchall():
        d = dict(r)
        try:
            d["slots"] = json.loads(d["slots_json"]) if d.get("slots_json") else []
        except Exception:
            d["slots"] = []
        overrides_by_date[d["date_ist"]] = d

    blocks = [dict(r) for r in conn.execute("SELECT * FROM blocked_slots").fetchall()]
    return {
        "global_cap": global_cap,
        "templates": templates_by_key,
        "overrides": overrides_by_date,
        "blocks": blocks,
    }


def resolve_day_schedule_rule(date_ist: str, rules: Dict[str, Any]) -> Dict[str, Any]:
    """
    Resolves effective slot list, enabled status, daily cap, and blocked slots for one IST date.
    Precedence:
    1. Per-day override
    2. Explicit day-of-week template ('dow', 0..6)
    3. Weekday/weekend template ('weekday' / 'weekend')
    4. Default template ('default')
    Then overlays day blocks and slot blocks from blocked_slots.
    """
    day_obj = date.fromisoformat(date_ist)
    dow = day_obj.weekday()  # 0=Mon..6=Sun
    global_cap = int(rules.get("global_cap", DEFAULT_MAX_UPLOADS_PER_DAY))
    templates = rules.get("templates", {})
    overrides = rules.get("overrides", {})
    blocks = rules.get("blocks", [])

    rule_source = "default"
    enabled = True
    slots_hhmm: List[str] = list(DEFAULT_SLOT_STRINGS)
    cap_override: Optional[int] = None
    disabled_reason: Optional[str] = None

    if date_ist in overrides:
        ov = overrides[date_ist]
        mode = (ov.get("mode") or "custom").lower()
        rule_source = f"override:{mode}"
        cap_override = ov.get("daily_cap_override")
        if mode in ("disabled", "holiday"):
            enabled = False
            slots_hhmm = []
            disabled_reason = ov.get("reason") or f"Day marked {mode}"
        else:
            slots_hhmm = list(ov.get("slots") or [])
    else:
        chosen = None
        if ("dow", dow) in templates:
            chosen = templates[("dow", dow)]
            rule_source = f"dow:{dow}"
        elif dow >= 5 and ("weekend", -1) in templates:
            chosen = templates[("weekend", -1)]
            rule_source = "weekend"
        elif dow < 5 and ("weekday", -1) in templates:
            chosen = templates[("weekday", -1)]
            rule_source = "weekday"
        elif ("default", -1) in templates:
            chosen = templates[("default", -1)]
            rule_source = "default"

        if chosen is not None:
            cap_override = chosen.get("daily_cap_override")
            if not int(chosen.get("is_enabled", 1)):
                enabled = False
                slots_hhmm = []
                disabled_reason = f"Recurring rule {chosen.get('template_name') or rule_source} is disabled"
            else:
                slots_hhmm = list(chosen.get("slots") or [])

    # Check full-day block in blocked_slots
    day_blocked = False
    day_block_reason: Optional[str] = None
    blocked_slot_reasons: Dict[str, str] = {}
    for b in blocks:
        b_scope = b.get("block_scope")
        if b_scope == "day" and b.get("date_ist") == date_ist:
            day_blocked = True
            day_block_reason = b.get("reason") or "Day blocked by user"
        elif b_scope == "slot" and b.get("date_ist") == date_ist and b.get("slot_time_ist"):
            blocked_slot_reasons[b["slot_time_ist"]] = b.get("reason") or "Slot blocked"
        elif b_scope == "weekday_slot" and int(b.get("day_of_week", -1)) == dow and b.get("slot_time_ist"):
            blocked_slot_reasons.setdefault(b["slot_time_ist"], b.get("reason") or "Recurring weekday slot blocked")

    effective_cap = 0 if (not enabled or day_blocked) else (
        max(MIN_DAILY_CAP, min(MAX_DAILY_CAP, int(cap_override))) if cap_override is not None else global_cap
    )

    return {
        "date_ist": date_ist,
        "day_of_week": dow,
        "rule_source": rule_source,
        "enabled": bool(enabled and not day_blocked),
        "day_blocked": day_blocked,
        "disabled_reason": day_block_reason or disabled_reason,
        "effective_cap": effective_cap,
        "global_cap": global_cap,
        "cap_override": cap_override,
        "slots_ist": slots_hhmm if (enabled and not day_blocked) else [],
        "raw_template_slots_ist": slots_hhmm,
        "blocked_slots": blocked_slot_reasons,
    }


def _fast_parse_utc_iso(raw: Optional[str]) -> Optional[datetime]:
    """Fast-path parser for canonical YYYY-MM-DDTHH:MM:SSZ timestamps, falling back to database.parse_utc_iso_canonical."""
    if not raw:
        return None
    if isinstance(raw, str) and len(raw) == 20 and raw[4] == "-" and raw[7] == "-" and raw[10] == "T" and raw[13] == ":" and raw[16] == ":" and raw[19] == "Z":
        try:
            return datetime(
                int(raw[0:4]), int(raw[5:7]), int(raw[8:10]),
                int(raw[11:13]), int(raw[14:16]), int(raw[17:19]),
                tzinfo=timezone.utc,
            )
        except ValueError:
            pass
    return database.parse_utc_iso_canonical(raw)


def _normalize_planner_items_from_conn(conn: sqlite3.Connection) -> List[Dict[str, Any]]:
    """
    Loads and deduplicates all uploads + queue items into canonical normalized items.
    An item present in both uploads and queue (same sha256) is represented once using
    its uploads record so it is NEVER double-counted for daily capacity.
    """
    items: List[Dict[str, Any]] = []
    seen_shas: Set[str] = set()
    seen_vids: Set[str] = set()

    orig_factory = conn.row_factory
    conn.row_factory = None
    try:
        up_cols_info = conn.execute("PRAGMA table_info(uploads)").fetchall()
        up_cols = {c[1] for c in up_cols_info}
        up_creator_sel = "creator" if "creator" in up_cols else "NULL"
        up_game_sel = "game" if "game" in up_cols else "NULL"
        up_dur_sel = "duration" if "duration" in up_cols else "NULL"

        upload_rows = conn.execute(
            f"""
            SELECT id, sha256, video_id, status, pending_target_publish_at, publish_at,
                   uploaded_at, file_name, file_path, title, privacy_status,
                   youtube_publish_at, youtube_sync_state, youtube_last_synced_at,
                   last_schedule_error, source, {up_creator_sel}, {up_game_sel}, {up_dur_sel}
            FROM uploads ORDER BY id DESC
            """
        ).fetchall()

        for row in upload_rows:
            (r_id, r_sha, r_vid, r_status, r_pend_pub, r_pub, r_up_at,
             r_fname, r_fpath, r_title, r_priv, r_yt_pub, r_sync, r_sync_at,
             r_err, r_src, r_creator, r_game, r_dur) = row
            sha = (r_sha or "").strip()
            vid = (r_vid or "").strip()
            status = (r_status or "uploaded").lower()
            target_pub = r_pend_pub or r_pub
            dt_pub = _fast_parse_utc_iso(target_pub) if target_pub else None
            dt_up = _fast_parse_utc_iso(r_up_at)

            release_dt = dt_pub or dt_up
            release_ist_dt = release_dt.astimezone(IST) if release_dt else None
            release_date_ist = f"{release_ist_dt.year:04d}-{release_ist_dt.month:02d}-{release_ist_dt.day:02d}" if release_ist_dt else None
            release_hhmm_ist = f"{release_ist_dt.hour:02d}:{release_ist_dt.minute:02d}" if release_ist_dt else None
            if release_dt:
                r_utc = release_dt if release_dt.tzinfo == timezone.utc else release_dt.astimezone(timezone.utc)
                release_utc_iso = f"{r_utc.year:04d}-{r_utc.month:02d}-{r_utc.day:02d}T{r_utc.hour:02d}:{r_utc.minute:02d}:{r_utc.second:02d}Z"
            else:
                release_utc_iso = None

            physical_ist_dt = dt_up.astimezone(IST) if dt_up else None
            physical_date_ist = f"{physical_ist_dt.year:04d}-{physical_ist_dt.month:02d}-{physical_ist_dt.day:02d}" if physical_ist_dt else None

            if sha:
                seen_shas.add(sha)
            if vid:
                seen_vids.add(vid)

            if dt_pub:
                p_utc = dt_pub if dt_pub.tzinfo == timezone.utc else dt_pub.astimezone(timezone.utc)
                pub_utc_iso = f"{p_utc.year:04d}-{p_utc.month:02d}-{p_utc.day:02d}T{p_utc.hour:02d}:{p_utc.minute:02d}:{p_utc.second:02d}Z"
                p_ist = p_utc.astimezone(IST)
                pub_ist_disp = f"{p_ist.year:04d}-{p_ist.month:02d}-{p_ist.day:02d} {p_ist.hour:02d}:{p_ist.minute:02d}:{p_ist.second:02d} IST"
            else:
                pub_utc_iso = None
                pub_ist_disp = None

            upload_consumes = (status in ACTIVE_UPLOAD_STATUSES) or (status == "uncertain")
            items.append({
                "kind": "upload",
                "item_id": str(r_id),
                "db_id": r_id,
                "sha256": sha,
                "video_id": vid or None,
                "file_name": r_fname,
                "file_path": r_fpath,
                "title": r_title or r_fname,
                "creator": r_creator,
                "game": r_game,
                "duration": r_dur,
                "privacy_status": r_priv,
                "status": status,
                "capacity_class": "reserving" if upload_consumes else "tentative",
                "consumes_capacity": upload_consumes,
                "is_scheduled_release": bool(dt_pub),
                "publish_at_utc": pub_utc_iso,
                "youtube_publish_at_utc": r_yt_pub,
                "pending_target_publish_at": r_pend_pub,
                "youtube_sync_state": r_sync or "unverified",
                "youtube_last_synced_at": r_sync_at,
                "last_schedule_error": r_err,
                "uploaded_at": r_up_at,
                "physical_date_ist": physical_date_ist,
                "release_date_ist": release_date_ist,
                "release_hhmm_ist": release_hhmm_ist,
                "release_utc_iso": release_utc_iso,
                "scheduled_time_ist": pub_ist_disp,
                "source": r_src,
            })

        q_cols_info = conn.execute("PRAGMA table_info(queue)").fetchall()
        q_cols = {c[1] for c in q_cols_info}
        q_dur_sel = "duration" if "duration" in q_cols else "NULL"

        queue_rows = conn.execute(
            f"""
            SELECT id, sha256, video_id, status, schedule_reserved, publish_at, scheduled_time,
                   file_name, file_path, title, creator, game, visibility, schedule_source,
                   metadata_stale, last_error, {q_dur_sel}
            FROM queue ORDER BY id ASC
            """
        ).fetchall()

        for row in queue_rows:
            (r_id, r_sha, r_vid, r_status, r_res, r_pub, r_sched,
             r_fname, r_fpath, r_title, r_creator, r_game, r_vis, r_ssrc,
             r_stale, r_err, r_dur) = row
            sha = (r_sha or "").strip()
            vid = (r_vid or "").strip()
            if (sha and sha in seen_shas) or (vid and vid in seen_vids):
                continue

            status = (r_status or "pending").lower()
            reserved_flag = int(r_res or 0)
            consumes = (status in RESERVING_QUEUE_STATUSES) or bool(reserved_flag)

            raw_ts = r_pub or r_sched
            dt_utc = _fast_parse_utc_iso(raw_ts) if raw_ts else None
            dt_ist = dt_utc.astimezone(IST) if dt_utc else None
            release_date_ist = f"{dt_ist.year:04d}-{dt_ist.month:02d}-{dt_ist.day:02d}" if dt_ist else None
            release_hhmm_ist = f"{dt_ist.hour:02d}:{dt_ist.minute:02d}" if dt_ist else None
            if dt_utc:
                q_utc = dt_utc if dt_utc.tzinfo == timezone.utc else dt_utc.astimezone(timezone.utc)
                release_utc_iso = f"{q_utc.year:04d}-{q_utc.month:02d}-{q_utc.day:02d}T{q_utc.hour:02d}:{q_utc.minute:02d}:{q_utc.second:02d}Z"
                q_ist_disp = f"{dt_ist.year:04d}-{dt_ist.month:02d}-{dt_ist.day:02d} {dt_ist.hour:02d}:{dt_ist.minute:02d}:{dt_ist.second:02d} IST"
            else:
                release_utc_iso = None
                q_ist_disp = r_sched

            if sha:
                seen_shas.add(sha)
            if vid:
                seen_vids.add(vid)

            items.append({
                "kind": "queue",
                "item_id": sha or str(r_id),
                "db_id": r_id,
                "sha256": sha,
                "video_id": vid or None,
                "file_name": r_fname,
                "file_path": r_fpath,
                "title": r_title or r_fname,
                "creator": r_creator,
                "game": r_game,
                "duration": r_dur,
                "visibility": r_vis or "private",
                "status": status,
                "capacity_class": "reserving" if consumes else "tentative",
                "consumes_capacity": consumes,
                "schedule_reserved": reserved_flag,
                "awaiting_approval_reserved": bool(reserved_flag and status not in RESERVING_QUEUE_STATUSES),
                "schedule_source": r_ssrc or "auto",
                "is_scheduled_release": bool(dt_utc),
                "publish_at_utc": release_utc_iso,
                "scheduled_time_ist": q_ist_disp,
                "release_date_ist": release_date_ist,
                "release_hhmm_ist": release_hhmm_ist,
                "release_utc_iso": release_utc_iso,
                "metadata_stale": bool(r_stale or 0),
                "last_error": r_err,
            })
    finally:
        conn.row_factory = orig_factory

    return items


def build_day_summary(
    date_ist: str,
    items: List[Dict[str, Any]],
    rules: Dict[str, Any],
    *,
    now_utc: Optional[datetime] = None,
    min_lead_minutes: int = MIN_FUTURE_LEAD_MINUTES,
    day_items: Optional[List[Dict[str, Any]]] = None,
    physical_uploads: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Builds complete capacity, slot occupancy, bookability, tentative, and physical upload summary for a day."""
    ref_utc = now_utc or datetime.now(timezone.utc)
    if ref_utc.tzinfo is None:
        ref_utc = ref_utc.replace(tzinfo=timezone.utc)
    cutoff_utc = ref_utc + timedelta(minutes=min_lead_minutes)
    cutoff_utc_iso = database.format_utc_iso_canonical(cutoff_utc)
    day_obj = date.fromisoformat(date_ist)

    day_rule = resolve_day_schedule_rule(date_ist, rules)
    if day_items is None:
        day_items = [it for it in items if it.get("release_date_ist") == date_ist]
    reserving_items = [it for it in day_items if it.get("consumes_capacity")]
    tentative_items = [it for it in day_items if not it.get("consumes_capacity")]
    if physical_uploads is None:
        physical_uploads = [
            it for it in items if it.get("kind") == "upload" and it.get("physical_date_ist") == date_ist
        ]

    occupied_slots: Dict[str, List[Dict[str, Any]]] = {}
    for it in reserving_items:
        hhmm = it.get("release_hhmm_ist")
        if hhmm:
            occupied_slots.setdefault(hhmm, []).append(it)

    tentative_slots: Dict[str, List[Dict[str, Any]]] = {}
    for it in tentative_items:
        hhmm = it.get("release_hhmm_ist")
        if hhmm:
            tentative_slots.setdefault(hhmm, []).append(it)

    used_count = len(reserving_items)
    eff_cap = day_rule["effective_cap"]
    remaining = max(0, eff_cap - used_count)
    day_enabled = bool(day_rule["enabled"])

    slots_detail: List[Dict[str, Any]] = []
    blocked_map = day_rule["blocked_slots"]
    bookable_slot_count = 0
    expired_empty_count = 0
    next_cutoff_dt: Optional[datetime] = None

    for hhmm in day_rule["slots_ist"]:
        is_blocked = hhmm in blocked_map
        occ = occupied_slots.get(hhmm, [])
        tent = tentative_slots.get(hhmm, [])
        slot_dt_ist = datetime.combine(day_obj, dtime.fromisoformat(hhmm), tzinfo=IST)
        slot_utc = slot_dt_ist.astimezone(timezone.utc)
        slot_utc_iso = database.format_utc_iso_canonical(slot_utc)
        is_expired = slot_utc < cutoff_utc
        is_occupied = len(occ) > 0
        has_tentative = len(tent) > 0
        is_bookable = day_enabled and (not is_blocked) and (not is_occupied) and (not is_expired) and (remaining > 0)

        if not day_enabled:
            slot_state = "day_disabled"
        elif is_blocked:
            slot_state = "blocked"
        elif is_occupied:
            slot_state = "occupied"
        elif has_tentative:
            slot_state = "tentative"
        elif is_expired:
            slot_state = "expired"
            expired_empty_count += 1
        elif remaining <= 0:
            slot_state = "cap_reached"
        else:
            slot_state = "available"

        if is_bookable:
            bookable_slot_count += 1
            slot_cutoff_trigger = slot_utc - timedelta(minutes=min_lead_minutes)
            if slot_cutoff_trigger > ref_utc and (next_cutoff_dt is None or slot_cutoff_trigger < next_cutoff_dt):
                next_cutoff_dt = slot_cutoff_trigger

        slots_detail.append({
            "time_ist": hhmm,
            "slot_utc": slot_utc_iso,
            "cutoff_utc": cutoff_utc_iso,
            "expired": is_expired,
            "bookable": is_bookable,
            "slot_state": slot_state,
            "blocked": is_blocked,
            "block_reason": blocked_map.get(hhmm),
            "occupied": is_occupied,
            "collision": len(occ) > 1,
            "reserving_count": len(occ),
            "tentative_count": len(tent),
            "items": occ + tent,
        })

    # Include arbitrary custom reservation times (e.g. 18:04) so Month selected-day details match Week/Day/Queue
    configured_set = set(day_rule["slots_ist"])
    custom_hhmms = sorted((set(occupied_slots.keys()) | set(tentative_slots.keys())) - configured_set)
    for hhmm in custom_hhmms:
        occ = occupied_slots.get(hhmm, [])
        tent = tentative_slots.get(hhmm, [])
        try:
            slot_dt_ist = datetime.combine(day_obj, dtime.fromisoformat(hhmm), tzinfo=IST)
            slot_utc = slot_dt_ist.astimezone(timezone.utc)
            slot_utc_iso = database.format_utc_iso_canonical(slot_utc)
            is_expired = slot_utc < cutoff_utc
        except Exception:
            slot_utc_iso = ""
            is_expired = False
        slots_detail.append({
            "time_ist": hhmm,
            "slot_utc": slot_utc_iso,
            "cutoff_utc": cutoff_utc_iso,
            "expired": is_expired,
            "bookable": False,
            "is_custom": True,
            "slot_state": "occupied" if occ else "tentative",
            "blocked": False,
            "block_reason": None,
            "occupied": len(occ) > 0,
            "collision": len(occ) > 1,
            "reserving_count": len(occ),
            "tentative_count": len(tent),
            "items": occ + tent,
        })
    slots_detail.sort(key=lambda s: s["time_ist"])

    remaining_bookable_slots = min(remaining, bookable_slot_count) if (day_enabled and remaining > 0) else 0
    disabled_reason_str = str(day_rule.get("disabled_reason") or "")
    is_holiday = bool(disabled_reason_str and "holiday" in disabled_reason_str.lower())

    return {
        "date_ist": date_ist,
        "day_of_week": day_rule["day_of_week"],
        "is_weekend": day_rule["day_of_week"] in (5, 6),
        "is_holiday": is_holiday,
        "rule_source": day_rule["rule_source"],
        "enabled": day_enabled,
        "day_blocked": day_rule["day_blocked"],
        "disabled_reason": day_rule["disabled_reason"],
        "effective_cap": eff_cap,
        "used_capacity": used_count,
        "remaining_capacity": remaining,
        "remaining_bookable_slots": remaining_bookable_slots,
        "configured_slots_count": len(day_rule["slots_ist"]),
        "custom_reservations_count": len(custom_hhmms),
        "expired_empty_slots_count": expired_empty_count,
        "next_cutoff_utc": database.format_utc_iso_canonical(next_cutoff_dt) if next_cutoff_dt else None,
        "over_limit": used_count > eff_cap and eff_cap >= 0,
        "tentative_count": len(tentative_items),
        "physical_uploads_count": len(physical_uploads),
        "reserving_counts": {
            "approved": sum(1 for i in reserving_items if i["kind"] == "queue" and i["status"] == "approved"),
            "uploading": sum(1 for i in reserving_items if i["kind"] == "queue" and i["status"] == "uploading"),
            "uncertain": sum(1 for i in reserving_items if i["kind"] == "queue" and i["status"] == "uncertain"),
            "scheduled": sum(1 for i in reserving_items if i["status"] == "scheduled"),
            "published": sum(1 for i in reserving_items if i["status"] == "published"),
            "uploaded": sum(1 for i in reserving_items if i["kind"] == "upload" and i["status"] not in ("scheduled", "published")),
        },
        "slots": slots_detail,
        "items": day_items,
    }


def calculate_daily_capacity(
    date_ist: str,
    db_path: Optional[Path] = None,
    *,
    now_utc: Optional[datetime] = None,
    min_lead_minutes: int = MIN_FUTURE_LEAD_MINUTES,
) -> Dict[str, Any]:
    """Returns authoritative daily capacity breakdown for one IST date."""
    conn = database.get_connection(db_path)
    try:
        rules = _load_schedule_rules_from_conn(conn)
        items = _normalize_planner_items_from_conn(conn)
        return build_day_summary(
            date_ist,
            items,
            rules,
            now_utc=now_utc,
            min_lead_minutes=min_lead_minutes,
        )
    finally:
        conn.close()


def _detect_conflicts_from_state(
    items: List[Dict[str, Any]],
    rules: Dict[str, Any],
    *,
    min_lead_minutes: int = MIN_FUTURE_LEAD_MINUTES,
    now_utc: Optional[datetime] = None,
) -> List[Dict[str, Any]]:
    """Pure in-memory conflict scanner over loaded items + schedule rules."""
    ref_utc = now_utc or datetime.now(timezone.utc)
    min_valid_utc = ref_utc + timedelta(minutes=min_lead_minutes)
    conflicts: List[Dict[str, Any]] = []

    by_day_reserving: Dict[str, List[Dict[str, Any]]] = {}
    by_slot_reserving: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    day_rules_cache: Dict[str, Dict[str, Any]] = {}

    def _get_day_rule(d_key: str) -> Dict[str, Any]:
        cached = day_rules_cache.get(d_key)
        if cached is None:
            cached = resolve_day_schedule_rule(d_key, rules)
            day_rules_cache[d_key] = cached
        return cached

    for it in items:
        d_ist = it.get("release_date_ist")
        hhmm = it.get("release_hhmm_ist")
        status = it["status"]
        kind = it["kind"]
        consumes = it["consumes_capacity"]
        pub_dt = _fast_parse_utc_iso(it.get("release_utc_iso")) if it.get("release_utc_iso") else None

        # 1. Expired slot detection for items still waiting to upload or publish
        if kind == "queue" and status in ("approved", "metadata_ready", "pending", "uploading", "uncertain") and pub_dt:
            if pub_dt < min_valid_utc:
                conflicts.append({
                    "conflict_type": "EXPIRED_SLOT",
                    "severity": "error" if status == "approved" else "warning",
                    "item_kind": kind,
                    "item_id": it["item_id"],
                    "title": it.get("title"),
                    "file_name": it.get("file_name"),
                    "creator": it.get("creator"),
                    "game": it.get("game"),
                    "status": status,
                    "date_ist": d_ist,
                    "time_ist": hhmm,
                    "scheduled_time_ist": it.get("scheduled_time_ist"),
                    "slot_utc": it.get("release_utc_iso"),
                    "message": f"Slot {d_ist} {hhmm} IST is expired or within {min_lead_minutes}m lead-time window.",
                })

        # 2. Stale unverified remote schedule
        if kind == "upload" and status == "scheduled" and pub_dt and pub_dt <= ref_utc:
            sync_state = (it.get("youtube_sync_state") or "unverified").lower()
            if sync_state != "published":
                conflicts.append({
                    "conflict_type": "STALE_UNVERIFIED_REMOTE",
                    "severity": "warning",
                    "item_kind": kind,
                    "item_id": it["item_id"],
                    "title": it.get("title"),
                    "status": status,
                    "date_ist": d_ist,
                    "time_ist": hhmm,
                    "slot_utc": it.get("release_utc_iso"),
                    "message": f"Scheduled timestamp {d_ist} {hhmm} IST passed; awaiting YouTube Studio verification.",
                })

        # 3. Remote drift / sync error
        if kind == "upload" and (it.get("youtube_sync_state") in ("drifted", "missing", "error")):
            conflicts.append({
                "conflict_type": "YOUTUBE_RECONCILIATION_ISSUE",
                "severity": "error" if it["youtube_sync_state"] == "missing" else "warning",
                "item_kind": kind,
                "item_id": it["item_id"],
                "title": it.get("title"),
                "status": status,
                "date_ist": d_ist,
                "time_ist": hhmm,
                "message": it.get("last_schedule_error") or f"YouTube state is {it['youtube_sync_state']}.",
            })

        if consumes and d_ist:
            by_day_reserving.setdefault(d_ist, []).append(it)
            if hhmm:
                by_slot_reserving.setdefault((d_ist, hhmm), []).append(it)

            # 4. Blocked slot / disabled day conflicts for future/queued or scheduled items
            if status not in ("published", "uploaded", "completed", "private") or (pub_dt and pub_dt >= ref_utc):
                rule = _get_day_rule(d_ist)
                if not rule["enabled"]:
                    conflicts.append({
                        "conflict_type": "DISABLED_DAY_CONFLICT",
                        "severity": "warning",
                        "item_kind": kind,
                        "item_id": it["item_id"],
                        "title": it.get("title"),
                        "date_ist": d_ist,
                        "time_ist": hhmm,
                        "message": f"{d_ist} is disabled/blocked ({rule.get('disabled_reason') or 'disabled'}).",
                    })
                elif hhmm and hhmm in rule["blocked_slots"]:
                    conflicts.append({
                        "conflict_type": "BLOCKED_SLOT_CONFLICT",
                        "severity": "warning",
                        "item_kind": kind,
                        "item_id": it["item_id"],
                        "title": it.get("title"),
                        "date_ist": d_ist,
                        "time_ist": hhmm,
                        "message": f"Slot {d_ist} {hhmm} IST is blocked ({rule['blocked_slots'][hhmm]}).",
                    })

    # 5. Same-slot collisions (2+ reserving items at identical date+time IST)
    for (d_ist, hhmm), slot_items in by_slot_reserving.items():
        if len(slot_items) > 1:
            conflicts.append({
                "conflict_type": "SLOT_COLLISION",
                "severity": "error",
                "date_ist": d_ist,
                "time_ist": hhmm,
                "item_ids": [f"{i['kind']}:{i['item_id']}" for i in slot_items],
                "count": len(slot_items),
                "message": f"{len(slot_items)} active items share slot {d_ist} {hhmm} IST.",
            })

    # 6. Daily capacity over-limit checks
    for d_ist, d_items in by_day_reserving.items():
        rule = resolve_day_schedule_rule(d_ist, rules)
        eff_cap = rule["effective_cap"]
        if len(d_items) > eff_cap:
            conflicts.append({
                "conflict_type": "DAILY_CAP_EXCEEDED",
                "severity": "error",
                "date_ist": d_ist,
                "used": len(d_items),
                "cap": eff_cap,
                "item_ids": [f"{i['kind']}:{i['item_id']}" for i in d_items],
                "message": f"{d_ist} has {len(d_items)} reserving items exceeding daily cap of {eff_cap}.",
            })

    return conflicts


def detect_schedule_conflicts(
    db_path: Optional[Path] = None,
    min_lead_minutes: int = MIN_FUTURE_LEAD_MINUTES,
    now_utc: Optional[datetime] = None,
) -> List[Dict[str, Any]]:
    """Returns all detected schedule conflicts across uploads, queue, blocks, and templates."""
    conn = database.get_connection(db_path)
    try:
        rules = _load_schedule_rules_from_conn(conn)
        items = _normalize_planner_items_from_conn(conn)
        return _detect_conflicts_from_state(items, rules, min_lead_minutes=min_lead_minutes, now_utc=now_utc)
    finally:
        conn.close()


def find_candidate_slots_in_conn(
    conn: sqlite3.Connection,
    count: int = 1,
    *,
    start_after_utc: Optional[datetime] = None,
    min_lead_minutes: int = MIN_FUTURE_LEAD_MINUTES,
    include_tentative_as_taken: bool = False,
    exclude_queue_sha: Optional[str] = None,
    exclude_upload_id: Optional[int] = None,
    max_search_days: int = 120,
    preferred_date_ist: Optional[str] = None,
    strict_single_day: bool = False,
) -> List[Tuple[str, str]]:
    """
    Finds up to `count` valid future slots `(ist_display, utc_iso)` using the current
    database snapshot inside the caller's connection (safe inside BEGIN IMMEDIATE).
    Respects daily cap (1-50), enabled days, blocked slots, lead time, and slot uniqueness.
    """
    if count <= 0:
        return []
    now_utc = datetime.now(timezone.utc)
    floor_utc = now_utc + timedelta(minutes=min_lead_minutes)
    if start_after_utc is not None:
        sa_utc = start_after_utc.replace(tzinfo=timezone.utc) if start_after_utc.tzinfo is None else start_after_utc.astimezone(timezone.utc)
        if sa_utc > floor_utc:
            floor_utc = sa_utc

    rules = _load_schedule_rules_from_conn(conn)
    items = _normalize_planner_items_from_conn(conn)

    day_used: Dict[str, int] = {}
    slot_taken: Dict[str, Set[str]] = {}
    for it in items:
        if exclude_queue_sha and it["kind"] == "queue" and it.get("sha256") == exclude_queue_sha:
            continue
        if exclude_upload_id is not None and it["kind"] == "upload" and int(it.get("db_id") or -1) == int(exclude_upload_id):
            continue
        d_ist = it.get("release_date_ist")
        hhmm = it.get("release_hhmm_ist")
        if not d_ist:
            continue
        if it.get("consumes_capacity"):
            day_used[d_ist] = day_used.get(d_ist, 0) + 1
            if hhmm:
                slot_taken.setdefault(d_ist, set()).add(hhmm)
        elif include_tentative_as_taken and hhmm:
            slot_taken.setdefault(d_ist, set()).add(hhmm)

    start_date_ist = date.fromisoformat(preferred_date_ist) if preferred_date_ist else floor_utc.astimezone(IST).date()
    search_days = 1 if strict_single_day else max_search_days

    # Workstream A (Option B): prioritize configured preferred_release_time (HH:MM IST)
    # without altering existing approved/scheduled uploads, manual slots, caps, or intervals.
    preferred_hhmm: Optional[str] = None
    try:
        row = conn.execute(
            "SELECT value FROM settings WHERE key = 'preferred_release_time' LIMIT 1"
        ).fetchone()
        raw_prt = str(row[0] if row else "").strip()
        if re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", raw_prt):
            preferred_hhmm = raw_prt
    except Exception:
        preferred_hhmm = None

    allocated: List[Tuple[str, str]] = []
    for offset in range(search_days):
        cur_day = start_date_ist + timedelta(days=offset)
        cur_date_str = cur_day.isoformat()
        rule = resolve_day_schedule_rule(cur_date_str, rules)
        if not rule["enabled"]:
            continue

        eff_cap = rule["effective_cap"]
        used_today = day_used.get(cur_date_str, 0)
        if used_today >= eff_cap:
            continue

        blocked_map = rule["blocked_slots"]
        taken_today = slot_taken.get(cur_date_str, set())

        candidate_slots = list(rule["slots_ist"])
        if preferred_hhmm:
            if preferred_hhmm in candidate_slots:
                candidate_slots.remove(preferred_hhmm)
            candidate_slots.insert(0, preferred_hhmm)

        for hhmm in candidate_slots:
            if hhmm in blocked_map or hhmm in taken_today:
                continue
            hh, mm = int(hhmm[:2]), int(hhmm[3:5])
            cand_ist = datetime(cur_day.year, cur_day.month, cur_day.day, hh, mm, 0, tzinfo=IST)
            cand_utc = cand_ist.astimezone(timezone.utc)
            if cand_utc < floor_utc:
                continue

            allocated.append((cand_ist.strftime("%Y-%m-%d %H:%M:%S IST"), database.format_utc_iso_canonical(cand_utc)))
            used_today += 1
            day_used[cur_date_str] = used_today
            taken_today.add(hhmm)
            slot_taken[cur_date_str] = taken_today

            if len(allocated) >= count or used_today >= eff_cap:
                break
        if len(allocated) >= count:
            break

    return allocated


def validate_target_slot_in_conn(
    conn: sqlite3.Connection,
    target_utc: datetime,
    *,
    exclude_queue_sha: Optional[str] = None,
    exclude_upload_id: Optional[int] = None,
    min_lead_minutes: int = MIN_FUTURE_LEAD_MINUTES,
    ignore_expired: bool = False,
    target_id: Optional[str] = None,
    now_utc: Optional[datetime] = None,
) -> Optional[Dict[str, Any]]:
    """
    Validates whether `target_utc` can accept one item (lead-time, day enabled,
    blocked slot, slot collision, daily cap). Returns None if valid or structured error dict.
    """
    ref_utc = now_utc or datetime.now(timezone.utc)
    t_utc = target_utc.replace(tzinfo=timezone.utc) if target_utc.tzinfo is None else target_utc.astimezone(timezone.utc)
    t_ist = t_utc.astimezone(IST)
    d_ist = t_ist.strftime("%Y-%m-%d")
    hhmm = t_ist.strftime("%H:%M")
    t_utc_iso = database.format_utc_iso_canonical(t_utc)

    if not ignore_expired and t_utc < (ref_utc + timedelta(minutes=min_lead_minutes)):
        sugg = find_candidate_slots_in_conn(
            conn, 1, min_lead_minutes=min_lead_minutes,
            exclude_queue_sha=exclude_queue_sha, exclude_upload_id=exclude_upload_id
        )
        return build_planner_error(
            "SLOT_EXPIRED",
            f"Target slot {d_ist} {hhmm} IST is expired or less than {min_lead_minutes} minutes ahead.",
            target_id=target_id,
            requested_slot=t_utc_iso,
            extra={"suggested_slot_ist": sugg[0][0] if sugg else None, "suggested_slot_utc": sugg[0][1] if sugg else None},
        )

    rules = _load_schedule_rules_from_conn(conn)
    rule = resolve_day_schedule_rule(d_ist, rules)
    if not rule["enabled"]:
        return build_planner_error(
            "DAY_DISABLED_OR_BLOCKED",
            f"Date {d_ist} is disabled or blocked ({rule.get('disabled_reason') or 'unavailable'}).",
            target_id=target_id,
            requested_slot=t_utc_iso,
        )

    if hhmm in rule["blocked_slots"]:
        return build_planner_error(
            "SLOT_BLOCKED",
            f"Slot {d_ist} {hhmm} IST is blocked ({rule['blocked_slots'][hhmm]}).",
            target_id=target_id,
            requested_slot=t_utc_iso,
        )

    items = _normalize_planner_items_from_conn(conn)
    used_today = 0
    same_slot_items: List[str] = []
    same_slot_titles: List[str] = []
    for it in items:
        if exclude_queue_sha and it["kind"] == "queue" and it.get("sha256") == exclude_queue_sha:
            continue
        if exclude_upload_id is not None and it["kind"] == "upload" and int(it.get("db_id") or -1) == int(exclude_upload_id):
            continue
        if not it.get("consumes_capacity"):
            continue
        if it.get("release_date_ist") == d_ist:
            used_today += 1
            if it.get("release_hhmm_ist") == hhmm:
                same_slot_items.append(f"{it['kind']}:{it['item_id']}")
                lbl = str(it.get("title") or it.get("file_name") or "another clip").strip()
                if lbl and lbl not in same_slot_titles:
                    same_slot_titles.append(lbl)

    if same_slot_items:
        occ_desc = same_slot_titles[0] if len(same_slot_titles) == 1 else ", ".join(same_slot_titles[:2])
        return build_planner_error(
            "SLOT_OCCUPIED",
            f"This slot is already reserved for {occ_desc}. Choose another release time.",
            target_id=target_id,
            requested_slot=t_utc_iso,
            conflicts=[{"conflict_type": "SLOT_COLLISION", "date_ist": d_ist, "time_ist": hhmm, "item_ids": same_slot_items, "titles": same_slot_titles}],
        )

    if used_today >= rule["effective_cap"]:
        return build_planner_error(
            "DAILY_CAP_EXCEEDED",
            f"Daily publishing capacity reached for {d_ist} ({used_today}/{rule['effective_cap']}).",
            target_id=target_id,
            requested_slot=t_utc_iso,
            conflicts=[{"conflict_type": "DAILY_CAP_EXCEEDED", "date_ist": d_ist, "used": used_today, "cap": rule["effective_cap"]}],
        )

    return None


def _run_immediate_tx(db_path: Optional[Path], fn, max_retries: int = 5):
    """Executes `fn(conn)` inside a short BEGIN IMMEDIATE SQLite transaction with busy retry."""
    last_err: Optional[Exception] = None
    for attempt in range(max_retries):
        conn = database.get_connection(db_path)
        real_conn = getattr(conn, "_real_conn", conn)
        try:
            if real_conn.in_transaction:
                real_conn.commit()
            real_conn.isolation_level = None
            real_conn.execute("BEGIN IMMEDIATE;")
            result = fn(real_conn)
            if real_conn.in_transaction:
                real_conn.execute("COMMIT;")
            return result
        except sqlite3.OperationalError as exc:
            try:
                if real_conn.in_transaction:
                    real_conn.execute("ROLLBACK;")
            except Exception:
                pass
            last_err = exc
            if "locked" in str(exc).lower() or "busy" in str(exc).lower():
                time.sleep(0.02 * (attempt + 1))
                continue
            raise
        except Exception:
            try:
                if real_conn.in_transaction:
                    real_conn.execute("ROLLBACK;")
            except Exception:
                pass
            raise
        finally:
            conn.close()
            import os as _os
            if _os.environ.get("SHORTSUPLOADER_ISOLATED_TEST") == "1":
                try:
                    import activity_service
                    activity_service.flush_async_events(timeout=1.0)
                except Exception:
                    pass
    raise last_err if last_err else RuntimeError("SQLite BEGIN IMMEDIATE failed")


def atomic_assign_tentative_slot_for_queue(
    sha256: str,
    *,
    db_path: Optional[Path] = None,
    min_lead_minutes: int = MIN_FUTURE_LEAD_MINUTES,
) -> Optional[Tuple[str, str]]:
    """
    Atomically assigns a tentative slot (schedule_reserved=0) at preparation commit time
    so concurrent/prepared clips receive distinct non-colliding proposals without locking quota.
    Preserves existing non-empty approved schedules cleanly.
    """
    def _tx(conn: sqlite3.Connection):
        row = conn.execute("SELECT status, scheduled_time, publish_at, schedule_reserved FROM queue WHERE sha256 = ?", (sha256,)).fetchone()
        if not row:
            return None
        status = (row["status"] or "").lower()
        if status in RESERVING_QUEUE_STATUSES and (row["scheduled_time"] or row["publish_at"]):
            return (row["scheduled_time"], row["publish_at"])

        slots = find_candidate_slots_in_conn(
            conn,
            count=1,
            min_lead_minutes=min_lead_minutes,
            include_tentative_as_taken=True,
            exclude_queue_sha=sha256,
        )
        if not slots:
            return None
        ist_str, utc_iso = slots[0]
        now_ist = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")
        conn.execute(
            """
            UPDATE queue
            SET scheduled_time = ?,
                publish_at = ?,
                schedule_reserved = 0,
                schedule_source = 'auto_tentative',
                updated_at = ?
            WHERE sha256 = ?
            """,
            (ist_str, utc_iso, now_ist, sha256),
        )
        return (ist_str, utc_iso)

    return _run_immediate_tx(db_path, _tx)



def atomic_reserve_or_reschedule_queue_item(
    sha256: str,
    target_slot_input: Optional[str] = None,
    *,
    new_status: Optional[str] = None,
    reserve_capacity: bool = True,
    source: str = "manual",
    min_lead_minutes: int = MIN_FUTURE_LEAD_MINUTES,
    allow_auto_reassign: bool = False,
    db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Atomically reserves or reschedules a queue item inside BEGIN IMMEDIATE.
    - Enforces lead time, blocked slots, disabled days, slot uniqueness, daily cap 1-50.
    - If target_slot_input is None and item lacks a slot (or expired + allow_auto_reassign=True),
      selects the next valid open slot atomically.
    """
    parsed_target_utc: Optional[datetime] = None
    if target_slot_input is not None:
        dt_u, _, parse_err = parse_slot_input_to_utc(target_slot_input)
        if parse_err:
            parse_err["target_id"] = sha256
            return parse_err
        parsed_target_utc = dt_u

    def _tx(conn: sqlite3.Connection) -> Dict[str, Any]:
        row = conn.execute("SELECT * FROM queue WHERE sha256 = ?", (sha256,)).fetchone()
        if not row:
            return build_planner_error("ITEM_NOT_FOUND", f"Queue item '{sha256}' not found.", target_id=sha256)
        item = dict(row)
        old_utc = item.get("publish_at") or (
            database.format_utc_iso_canonical(database.parse_utc_iso_canonical(item["scheduled_time"]))
            if item.get("scheduled_time") and database.parse_utc_iso_canonical(item["scheduled_time"])
            else None
        )
        eff_status = (new_status or item.get("status") or "metadata_ready").lower()
        will_reserve = reserve_capacity or (eff_status in RESERVING_QUEUE_STATUSES)

        chosen_utc = parsed_target_utc
        eff_source = source
        reassigned = False

        if chosen_utc is None:
            existing_utc = database.parse_utc_iso_canonical(item.get("publish_at") or item.get("scheduled_time"))
            if existing_utc is not None:
                chosen_utc = existing_utc
            else:
                cands = find_candidate_slots_in_conn(
                    conn, 1, min_lead_minutes=min_lead_minutes,
                    include_tentative_as_taken=False, exclude_queue_sha=sha256
                )
                if not cands:
                    return build_planner_error("NO_AVAILABLE_SLOT", "No open future schedule slots available.", target_id=sha256)
                chosen_utc = database.parse_utc_iso_canonical(cands[0][1])

        assert chosen_utc is not None
        val_err = validate_target_slot_in_conn(
            conn, chosen_utc, exclude_queue_sha=sha256, min_lead_minutes=min_lead_minutes, target_id=sha256
        )
        if val_err:
            if val_err["error_code"] == "SLOT_EXPIRED" and allow_auto_reassign:
                cands = find_candidate_slots_in_conn(
                    conn, 1, min_lead_minutes=min_lead_minutes,
                    include_tentative_as_taken=False, exclude_queue_sha=sha256
                )
                if not cands:
                    return val_err
                chosen_utc = database.parse_utc_iso_canonical(cands[0][1])
                eff_source = "reassigned"
                reassigned = True
            else:
                return val_err

        assert chosen_utc is not None
        new_utc_iso = database.format_utc_iso_canonical(chosen_utc)
        new_ist_str = database.format_ist_display(chosen_utc)
        now_ist = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")

        conn.execute(
            """
            UPDATE queue
            SET scheduled_time = ?,
                publish_at = ?,
                status = ?,
                schedule_reserved = ?,
                schedule_source = ?,
                updated_at = ?
            WHERE sha256 = ?
            """,
            (new_ist_str, new_utc_iso, eff_status, 1 if will_reserve else 0, eff_source, now_ist, sha256),
        )
        database.append_schedule_audit_log(
            item_kind="queue",
            item_id=sha256,
            action="reassign_expired" if reassigned else "reschedule",
            old_slot_utc=old_utc,
            new_slot_utc=new_utc_iso,
            old_status=item.get("status"),
            new_status=eff_status,
            reason=f"{eff_source}: {'expired slot reassigned' if reassigned else 'slot updated'}",
            conn=conn,
        )
        return {
            "ok": True,
            "sha256": sha256,
            "status": eff_status,
            "scheduled_time": new_ist_str,
            "publish_at": new_utc_iso,
            "reassigned": reassigned,
            "schedule_reserved": 1 if will_reserve else 0,
            "schedule_source": eff_source,
        }

    return _run_immediate_tx(db_path, _tx)



def atomic_approve_queue_item(
    sha256: str,
    *,
    confirm_uncertain: bool = False,
    confirm_stale: bool = False,
    allow_auto_reassign: bool = False,
    target_slot_input: Optional[str] = None,
    auto_assign_if_missing: bool = False,
    min_lead_minutes: int = MIN_FUTURE_LEAD_MINUTES,
    db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Atomically approves a queue item inside BEGIN IMMEDIATE, enforcing metadata readiness,
    uncertain/stale safeguards, slot validity, daily cap (1-50), and reservation.
    If the item has no scheduled slot and `auto_assign_if_missing=False` & `target_slot_input is None`,
    approval transitions status='approved' cleanly (preserving legacy unscheduled single-upload flow)
    while reserving capacity once scheduled.
    """
    parsed_target_utc: Optional[datetime] = None
    if target_slot_input is not None:
        dt_u, _, err = parse_slot_input_to_utc(target_slot_input)
        if err:
            err["target_id"] = sha256
            return err
        parsed_target_utc = dt_u

    def _tx(conn: sqlite3.Connection) -> Dict[str, Any]:
        row = conn.execute("SELECT * FROM queue WHERE sha256 = ?", (sha256,)).fetchone()
        if not row:
            return build_planner_error("ITEM_NOT_FOUND", f"Clip '{sha256}' not found.", target_id=sha256)
        item = dict(row)
        cur_status = (item.get("status") or "").lower()
        title = (item.get("title") or "").strip()

        if cur_status in ("pending", "preparing") or not title:
            return build_planner_error(
                "METADATA_INCOMPLETE",
                "Cannot approve unanalyzed clip or clip missing a title.",
                target_id=sha256,
            )
        if cur_status == "uncertain" and not confirm_uncertain:
            return build_planner_error(
                "RECONCILIATION_REQUIRED",
                "Uncertain clip requires explicit confirmation or reconciliation before approval.",
                target_id=sha256,
                reconciliation_required=True,
            )
        if int(item.get("metadata_stale") or 0) and not confirm_stale:
            return build_planner_error(
                "METADATA_STALE",
                "Clip metadata is stale after creator/game edit; confirm_stale=true required.",
                target_id=sha256,
            )

        existing_utc = database.parse_utc_iso_canonical(item.get("publish_at") or item.get("scheduled_time"))
        chosen_utc = parsed_target_utc or existing_utc
        reassigned = False
        new_source = item.get("schedule_source") or "auto"

        if chosen_utc is None and auto_assign_if_missing:
            cands = find_candidate_slots_in_conn(
                conn, 1, min_lead_minutes=min_lead_minutes, exclude_queue_sha=sha256
            )
            if not cands:
                return build_planner_error("NO_AVAILABLE_SLOT", "No open future slots available.", target_id=sha256)
            chosen_utc = database.parse_utc_iso_canonical(cands[0][1])

        if chosen_utc is not None:
            val_err = validate_target_slot_in_conn(
                conn, chosen_utc, exclude_queue_sha=sha256, min_lead_minutes=min_lead_minutes, target_id=sha256
            )
            if val_err:
                if val_err["error_code"] == "SLOT_EXPIRED" and allow_auto_reassign:
                    cands = find_candidate_slots_in_conn(
                        conn, 1, min_lead_minutes=min_lead_minutes, exclude_queue_sha=sha256
                    )
                    if not cands:
                        return val_err
                    chosen_utc = database.parse_utc_iso_canonical(cands[0][1])
                    reassigned = True
                    new_source = "reassigned"
                elif val_err["error_code"] == "SLOT_OCCUPIED" and item.get("schedule_source") == "auto_tentative" and parsed_target_utc is None:
                    # Tentative slot became occupied by another approved item -> reassign cleanly to next open slot
                    cands = find_candidate_slots_in_conn(
                        conn, 1, min_lead_minutes=min_lead_minutes, exclude_queue_sha=sha256
                    )
                    if not cands:
                        return val_err
                    chosen_utc = database.parse_utc_iso_canonical(cands[0][1])
                    new_source = "auto"
                else:
                    return val_err

        now_ist = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")
        if chosen_utc is not None:
            new_utc_iso = database.format_utc_iso_canonical(chosen_utc)
            new_ist_str = database.format_ist_display(chosen_utc)
            conn.execute(
                """
                UPDATE queue
                SET status = 'approved',
                    scheduled_time = ?,
                    publish_at = ?,
                    schedule_reserved = 1,
                    schedule_source = ?,
                    updated_at = ?
                WHERE sha256 = ?
                """,
                (new_ist_str, new_utc_iso, new_source, now_ist, sha256),
            )
        else:
            new_utc_iso = None
            new_ist_str = None
            conn.execute(
                """
                UPDATE queue
                SET status = 'approved',
                    schedule_reserved = 1,
                    updated_at = ?
                WHERE sha256 = ?
                """,
                (now_ist, sha256),
            )

        database.append_schedule_audit_log(
            item_kind="queue",
            item_id=sha256,
            action="reassign_expired" if reassigned else "approve_reserve",
            old_slot_utc=database.format_utc_iso_canonical(existing_utc) if existing_utc else None,
            new_slot_utc=new_utc_iso,
            old_status=cur_status,
            new_status="approved",
            reason="Clip approved and capacity reserved",
            conn=conn,
        )
        return {
            "ok": True,
            "sha256": sha256,
            "status": "approved",
            "scheduled_time": new_ist_str,
            "publish_at": new_utc_iso,
            "reassigned": reassigned,
        }

    return _run_immediate_tx(db_path, _tx)



def atomic_approve_all_queue_items(
    *,
    confirm_stale: bool = False,
    allow_auto_reassign: bool = False,
    min_lead_minutes: int = MIN_FUTURE_LEAD_MINUTES,
    db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Atomically approves eligible 'metadata_ready' titled clips inside BEGIN IMMEDIATE.
    Skips pending, incomplete, stale (unless confirm_stale=True), uncertain, and any
    item failing daily cap / expired-slot rules.
    """
    def _tx(conn: sqlite3.Connection) -> Dict[str, Any]:
        stale_clause = "" if confirm_stale else "AND COALESCE(metadata_stale, 0) = 0"
        rows = conn.execute(
            f"""
            SELECT * FROM queue
            WHERE status = 'metadata_ready'
              AND title IS NOT NULL AND TRIM(title) != ''
              AND title != '(Pending Gemini Analysis)'
              {stale_clause}
            ORDER BY id ASC
            """
        ).fetchall()
        approved: List[str] = []
        skipped: List[Dict[str, Any]] = []
        now_utc = datetime.now(timezone.utc)
        now_ist = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")

        for r in rows:
            item = dict(r)
            sha = item["sha256"]
            existing_utc = database.parse_utc_iso_canonical(item.get("publish_at") or item.get("scheduled_time"))
            chosen_utc = existing_utc
            new_source = item.get("schedule_source") or "auto"
            reassigned = False

            if chosen_utc is not None:
                val_err = validate_target_slot_in_conn(
                    conn, chosen_utc, exclude_queue_sha=sha, min_lead_minutes=min_lead_minutes,
                    target_id=sha, now_utc=now_utc
                )
                if val_err:
                    if val_err["error_code"] == "SLOT_EXPIRED" and allow_auto_reassign:
                        cands = find_candidate_slots_in_conn(
                            conn, 1, min_lead_minutes=min_lead_minutes, exclude_queue_sha=sha
                        )
                        if cands:
                            chosen_utc = database.parse_utc_iso_canonical(cands[0][1])
                            reassigned = True
                            new_source = "reassigned"
                        else:
                            skipped.append({"sha256": sha, "reason": val_err["error_code"], "message": val_err["message"]})
                            continue
                    elif val_err["error_code"] in ("SLOT_OCCUPIED", "SLOT_BLOCKED", "DAY_DISABLED_OR_BLOCKED", "DAILY_CAP_EXCEEDED") and (item.get("schedule_source") or "auto").startswith("auto"):
                        cands = find_candidate_slots_in_conn(
                            conn, 1, min_lead_minutes=min_lead_minutes, exclude_queue_sha=sha
                        )
                        if cands:
                            chosen_utc = database.parse_utc_iso_canonical(cands[0][1])
                            new_source = "auto"
                        else:
                            skipped.append({"sha256": sha, "reason": val_err["error_code"], "message": val_err["message"]})
                            continue
                    else:
                        skipped.append({"sha256": sha, "reason": val_err["error_code"], "message": val_err["message"]})
                        continue

            if chosen_utc is not None:
                new_utc_iso = database.format_utc_iso_canonical(chosen_utc)
                new_ist_str = database.format_ist_display(chosen_utc)
                conn.execute(
                    """
                    UPDATE queue
                    SET status = 'approved', scheduled_time = ?, publish_at = ?,
                        schedule_reserved = 1, schedule_source = ?, updated_at = ?
                    WHERE sha256 = ?
                    """,
                    (new_ist_str, new_utc_iso, new_source, now_ist, sha),
                )
            else:
                new_utc_iso = None
                conn.execute(
                    """
                    UPDATE queue
                    SET status = 'approved', schedule_reserved = 1, updated_at = ?
                    WHERE sha256 = ?
                    """,
                    (now_ist, sha),
                )
            database.append_schedule_audit_log(
                item_kind="queue",
                item_id=sha,
                action="reassign_expired" if reassigned else "approve_reserve",
                old_slot_utc=database.format_utc_iso_canonical(existing_utc) if existing_utc else None,
                new_slot_utc=new_utc_iso,
                old_status="metadata_ready",
                new_status="approved",
                reason="Bulk approval",
                conn=conn,
            )
            approved.append(sha)

        return {"ok": True, "approved_count": len(approved), "approved_shas": approved, "skipped": skipped}

    return _run_immediate_tx(db_path, _tx)



def atomic_smart_assign_queue_items(
    shas: Optional[List[str]] = None,
    *,
    preferred_date_ist: Optional[str] = None,
    include_tentative: bool = True,
    preserve_manual: bool = True,
    min_lead_minutes: int = MIN_FUTURE_LEAD_MINUTES,
    db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Atomically smart-assigns valid future slots across selected or unslotted/expired queue items.
    Preloads rules and existing capacity map once per transaction for O(N) performance even with
    1+ year historical datasets, while respecting templates, blocks, caps, and lead-time.
    """
    def _tx(conn: sqlite3.Connection) -> Dict[str, Any]:
        if shas:
            placeholders = ",".join("?" for _ in shas)
            rows = conn.execute(f"SELECT * FROM queue WHERE sha256 IN ({placeholders}) ORDER BY id ASC", shas).fetchall()
        else:
            statuses = ("approved", "metadata_ready", "pending") if include_tentative else ("approved",)
            placeholders = ",".join("?" for _ in statuses)
            rows = conn.execute(f"SELECT * FROM queue WHERE status IN ({placeholders}) ORDER BY id ASC", statuses).fetchall()

        rules = _load_schedule_rules_from_conn(conn)
        all_items = _normalize_planner_items_from_conn(conn)
        target_shas = {r["sha256"] for r in rows}

        # Precompute occupied capacity excluding target items unless they are preserved manual
        day_used: Dict[str, int] = {}
        slot_taken: Dict[str, Set[str]] = {}
        now_utc = datetime.now(timezone.utc)
        floor_utc = now_utc + timedelta(minutes=min_lead_minutes)
        now_ist = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")

        rows_by_sha = {r["sha256"]: dict(r) for r in rows}
        preserved_shas: Set[str] = set()
        for r in rows:
            item = dict(r)
            sha = item["sha256"]
            if preserve_manual and item.get("schedule_source") == "manual" and item.get("publish_at"):
                existing_dt = database.parse_utc_iso_canonical(item["publish_at"])
                if existing_dt and validate_target_slot_in_conn(
                    conn, existing_dt, exclude_queue_sha=sha, min_lead_minutes=min_lead_minutes
                ) is None:
                    preserved_shas.add(sha)

        for it in all_items:
            if it["kind"] == "queue" and it.get("sha256") in (target_shas - preserved_shas):
                continue
            d_ist = it.get("release_date_ist")
            hhmm = it.get("release_hhmm_ist")
            if not d_ist:
                continue
            if it.get("consumes_capacity"):
                day_used[d_ist] = day_used.get(d_ist, 0) + 1
                if hhmm:
                    slot_taken.setdefault(d_ist, set()).add(hhmm)
            elif hhmm and it["kind"] == "queue":
                slot_taken.setdefault(d_ist, set()).add(hhmm)

        start_date_ist = date.fromisoformat(preferred_date_ist) if preferred_date_ist else floor_utc.astimezone(IST).date()
        assigned: List[Dict[str, Any]] = []
        skipped: List[Dict[str, Any]] = []
        rule_cache: Dict[str, Dict[str, Any]] = {}
        search_day_cursor = 0

        for r in rows:
            item = dict(r)
            sha = item["sha256"]
            if sha in preserved_shas:
                skipped.append({"sha256": sha, "reason": "PRESERVED_MANUAL"})
                continue

            chosen_pair: Optional[Tuple[str, str]] = None
            for offset in range(search_day_cursor, 180):
                cur_day = start_date_ist + timedelta(days=offset)
                cur_date_str = cur_day.isoformat()
                rule = rule_cache.get(cur_date_str)
                if rule is None:
                    rule = resolve_day_schedule_rule(cur_date_str, rules)
                    rule_cache[cur_date_str] = rule
                if not rule["enabled"]:
                    continue
                eff_cap = rule["effective_cap"]
                used_today = day_used.get(cur_date_str, 0)
                if used_today >= eff_cap:
                    search_day_cursor = offset + 1
                    continue
                blocked_map = rule["blocked_slots"]
                taken_today = slot_taken.get(cur_date_str, set())
                for hhmm in rule["slots_ist"]:
                    if hhmm in blocked_map or hhmm in taken_today:
                        continue
                    hh, mm = int(hhmm[:2]), int(hhmm[3:5])
                    cand_ist = datetime(cur_day.year, cur_day.month, cur_day.day, hh, mm, 0, tzinfo=IST)
                    cand_utc = cand_ist.astimezone(timezone.utc)
                    if cand_utc < floor_utc:
                        continue
                    ist_s = cand_ist.strftime("%Y-%m-%d %H:%M:%S IST")
                    utc_s = database.format_utc_iso_canonical(cand_utc)
                    day_used[cur_date_str] = used_today + 1
                    taken_today.add(hhmm)
                    slot_taken[cur_date_str] = taken_today
                    chosen_pair = (ist_s, utc_s)
                    break
                if chosen_pair:
                    break

            if not chosen_pair:
                skipped.append({"sha256": sha, "reason": "NO_AVAILABLE_SLOT"})
                continue

            ist_str, utc_iso = chosen_pair
            old_utc = item.get("publish_at")
            res_flag = 1 if item["status"] in RESERVING_QUEUE_STATUSES else 0
            conn.execute(
                """
                UPDATE queue
                SET scheduled_time = ?, publish_at = ?, schedule_reserved = ?,
                    schedule_source = 'smart_assign', updated_at = ?
                WHERE sha256 = ?
                """,
                (ist_str, utc_iso, res_flag, now_ist, sha),
            )
            database.append_schedule_audit_log(
                item_kind="queue",
                item_id=sha,
                action="smart_assign",
                old_slot_utc=old_utc,
                new_slot_utc=utc_iso,
                old_status=item.get("status"),
                new_status=item.get("status"),
                reason="Smart-assigned next valid slot",
                conn=conn,
            )
            assigned.append({"sha256": sha, "scheduled_time": ist_str, "publish_at": utc_iso})

        return {"ok": True, "assigned": assigned, "assigned_count": len(assigned), "skipped": skipped}

    return _run_immediate_tx(db_path, _tx)



def atomic_unschedule_queue_item(
    sha256: str,
    *,
    db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Clears a queue item's reserved/tentative slot safely without deleting the clip or losing metadata.
    """
    def _tx(conn: sqlite3.Connection) -> Dict[str, Any]:
        row = conn.execute("SELECT * FROM queue WHERE sha256 = ?", (sha256,)).fetchone()
        if not row:
            return build_planner_error("ITEM_NOT_FOUND", f"Queue item '{sha256}' not found.", target_id=sha256)
        item = dict(row)
        old_utc = item.get("publish_at")
        now_ist = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")
        # Preserve explicit clip approval when clearing only the local schedule reservation.
        new_status = item.get("status")
        conn.execute(
            """
            UPDATE queue
            SET scheduled_time = NULL,
                publish_at = NULL,
                schedule_reserved = 0,
                schedule_source = 'unscheduled',
                status = ?,
                updated_at = ?
            WHERE sha256 = ?
            """,
            (new_status, now_ist, sha256),
        )
        database.append_schedule_audit_log(
            item_kind="queue",
            item_id=sha256,
            action="unschedule",
            old_slot_utc=old_utc,
            new_slot_utc=None,
            old_status=item.get("status"),
            new_status=new_status,
            reason="Removed schedule reservation on queue item",
            conn=conn,
        )
        return {"ok": True, "kind": "queue", "id": sha256, "status": new_status, "publish_at": None}

    return _run_immediate_tx(db_path, _tx)


def atomic_unschedule_expired_queue_items(
    sha256_list: Optional[List[str]] = None,
    *,
    min_lead_minutes: int = MIN_FUTURE_LEAD_MINUTES,
    db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Safely unschedules explicitly selected expired local queue-only items while retaining
    clips, titles, descriptions, hashtags, creator, game, and history records.
    Requires a non-empty `sha256_list` so unrelated expired clips cannot be touched.
    Never touches remote YouTube videos or `uploads` rows.
    """
    if not isinstance(sha256_list, list):
        return build_planner_error(
            "INVALID_SELECTION",
            "Explicit non-empty sha256_list selection is required to unschedule expired queue items.",
        )
    clean_shas: List[str] = []
    seen_shas = set()
    for raw in sha256_list:
        s = str(raw or "").strip()
        if s and s not in seen_shas:
            seen_shas.add(s)
            clean_shas.append(s)
    if not clean_shas:
        return build_planner_error(
            "INVALID_SELECTION",
            "Explicit non-empty sha256_list selection is required to unschedule expired queue items.",
        )

    now_utc = datetime.now(timezone.utc)
    min_valid_utc = now_utc + timedelta(minutes=max(0, int(min_lead_minutes or 0)))
    now_ist = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")

    def _tx(conn: sqlite3.Connection) -> Dict[str, Any]:
        unscheduled: List[Dict[str, Any]] = []
        skipped: List[Dict[str, Any]] = []
        for sha in clean_shas:
            row = conn.execute("SELECT * FROM queue WHERE sha256 = ?", (sha,)).fetchone()
            if not row:
                skipped.append({"sha256": sha, "reason": "not_found"})
                continue
            item = dict(row)
            if item.get("status") not in ("pending", "metadata_ready", "approved", "failed"):
                skipped.append({"sha256": sha, "file_name": item.get("file_name"), "reason": "status_not_eligible"})
                continue
            raw_pub = str(item.get("publish_at") or "").strip()
            if not raw_pub:
                skipped.append({"sha256": sha, "file_name": item.get("file_name"), "reason": "not_scheduled"})
                continue
            try:
                pub_utc = datetime.fromisoformat(raw_pub.replace("Z", "+00:00"))
                if pub_utc.tzinfo is None:
                    pub_utc = pub_utc.replace(tzinfo=timezone.utc)
                pub_utc = pub_utc.astimezone(timezone.utc)
            except Exception:
                skipped.append({"sha256": sha, "file_name": item.get("file_name"), "reason": "invalid_publish_at"})
                continue
            if pub_utc >= min_valid_utc:
                skipped.append({"sha256": sha, "file_name": item.get("file_name"), "reason": "not_expired"})
                continue

            old_utc = item.get("publish_at")
            old_status = item.get("status")
            new_status = "metadata_ready" if (old_status == "approved" and item.get("title")) else old_status
            conn.execute(
                """
                UPDATE queue
                SET scheduled_time = NULL,
                    publish_at = NULL,
                    schedule_reserved = 0,
                    schedule_source = 'unscheduled',
                    status = ?,
                    updated_at = ?
                WHERE sha256 = ?
                """,
                (new_status, now_ist, sha),
            )
            database.append_schedule_audit_log(
                item_kind="queue",
                item_id=sha,
                action="unschedule_expired",
                old_slot_utc=old_utc,
                new_slot_utc=None,
                old_status=old_status,
                new_status=new_status,
                reason="Safely unscheduled expired local queue slot while preserving clip and metadata",
                conn=conn,
            )
            unscheduled.append({
                "sha256": sha,
                "file_name": item.get("file_name"),
                "old_status": old_status,
                "new_status": new_status,
                "old_publish_at": old_utc,
            })
        return {
            "ok": True,
            "unscheduled_count": len(unscheduled),
            "skipped_count": len(skipped),
            "items": unscheduled,
            "skipped": skipped,
        }

    return _run_immediate_tx(db_path, _tx)



def validate_upload_preflight_in_conn(
    items: List[Dict[str, Any]],
    *,
    allow_auto_reassign: bool = False,
    min_lead_minutes: int = MIN_FUTURE_LEAD_MINUTES,
    db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Authoritative atomic preflight for batch uploads: checks expired slots (blocks unless
    allow_auto_reassign=True), disabled days, blocked slots, daily capacity caps, and
    intra-batch / existing slot collisions inside a single BEGIN IMMEDIATE transaction.
    """
    now_utc = datetime.now(timezone.utc)

    def _tx(conn: sqlite3.Connection) -> Dict[str, Any]:
        errors: List[Dict[str, Any]] = []
        reassigned_items: List[Dict[str, Any]] = []
        pending_caller_updates: List[Tuple[int, str, str]] = []
        conn.execute("SAVEPOINT sp_preflight;")

        rules = _load_schedule_rules_from_conn(conn)
        existing_items = _normalize_planner_items_from_conn(conn)

        batch_shas = {it["sha256"] for it in items if it.get("sha256")}
        batch_day_used: Dict[str, int] = {}
        occupied_slots: Dict[Tuple[str, str], List[str]] = {}
        for ex in existing_items:
            if ex["kind"] == "queue" and ex.get("sha256") in batch_shas:
                continue
            if ex.get("consumes_capacity") and ex.get("release_date_ist"):
                d_ex = ex["release_date_ist"]
                batch_day_used[d_ex] = batch_day_used.get(d_ex, 0) + 1
                hh_ex = ex.get("release_hhmm_ist")
                if hh_ex:
                    occupied_slots.setdefault((d_ex, hh_ex), []).append(f"{ex['kind']}:{ex['item_id']}")

        for idx, it in enumerate(items):
            sha = it["sha256"]
            raw_ts = it.get("publish_at") or it.get("scheduled_time")
            if not raw_ts:
                continue
            dt_utc = database.parse_utc_iso_canonical(raw_ts)
            if not dt_utc:
                errors.append(build_planner_error("INVALID_TIMESTAMP", f"Invalid scheduled time on {it.get('file_name')}.", target_id=sha))
                continue

            if dt_utc < (now_utc + timedelta(minutes=min_lead_minutes)):
                if allow_auto_reassign:
                    cands = find_candidate_slots_in_conn(
                        conn,
                        1,
                        min_lead_minutes=min_lead_minutes,
                        exclude_queue_sha=sha,
                    )
                    if not cands:
                        errors.append(build_planner_error(
                            "NO_SLOTS_AVAILABLE",
                            f"No valid future slots available for '{it.get('file_name')}'.",
                            target_id=sha,
                        ))
                        continue
                    ist_disp, utc_iso = cands[0]
                    now_iso = database.format_utc_iso_canonical(now_utc)
                    conn.execute(
                        """
                        UPDATE queue
                        SET scheduled_time = ?, publish_at = ?, schedule_reserved = 1,
                            schedule_source = 'auto', updated_at = ?
                        WHERE sha256 = ?
                        """,
                        (ist_disp, utc_iso, now_iso, sha),
                    )
                    pending_caller_updates.append((idx, ist_disp, utc_iso))
                    dt_utc = database.parse_utc_iso_canonical(utc_iso)
                    reassigned_items.append({"sha256": sha, "scheduled_time": ist_disp, "publish_at": utc_iso})
                else:
                    errors.append(build_planner_error(
                        "SLOT_EXPIRED",
                        f"Clip '{it.get('file_name')}' has expired slot {database.format_ist_display(dt_utc)}. Reassign or update schedule before uploading.",
                        target_id=sha,
                        requested_slot=database.format_utc_iso_canonical(dt_utc),
                    ))
                    continue

            t_ist = dt_utc.astimezone(IST)
            d_ist = t_ist.strftime("%Y-%m-%d")
            hhmm = t_ist.strftime("%H:%M")
            t_utc_iso = database.format_utc_iso_canonical(dt_utc)

            rule = resolve_day_schedule_rule(d_ist, rules)
            if not rule["enabled"]:
                errors.append(build_planner_error(
                    "DAY_DISABLED_OR_BLOCKED",
                    f"Date {d_ist} is disabled or blocked ({rule.get('disabled_reason') or 'unavailable'}).",
                    target_id=sha,
                    requested_slot=t_utc_iso,
                ))
                continue

            if hhmm in rule["blocked_slots"]:
                errors.append(build_planner_error(
                    "SLOT_BLOCKED",
                    f"Slot {d_ist} {hhmm} IST is blocked ({rule['blocked_slots'][hhmm]}).",
                    target_id=sha,
                    requested_slot=t_utc_iso,
                ))
                continue

            existing_holders = occupied_slots.get((d_ist, hhmm))
            if existing_holders:
                errors.append(build_planner_error(
                    "SLOT_OCCUPIED",
                    f"Slot {d_ist} {hhmm} IST is already occupied by {', '.join(existing_holders)}.",
                    target_id=sha,
                    requested_slot=t_utc_iso,
                    conflicts=[{"conflict_type": "SLOT_COLLISION", "date_ist": d_ist, "time_ist": hhmm, "item_ids": list(existing_holders)}],
                ))
                continue

            batch_day_used[d_ist] = batch_day_used.get(d_ist, 0) + 1
            if batch_day_used[d_ist] > rule["effective_cap"]:
                errors.append(build_planner_error(
                    "DAILY_CAP_EXCEEDED",
                    f"Daily limit exceeded for {d_ist} ({batch_day_used[d_ist]}/{rule['effective_cap']}).",
                    target_id=sha,
                    requested_slot=t_utc_iso,
                ))
                continue

            occupied_slots.setdefault((d_ist, hhmm), []).append(f"queue:{sha}")

        if errors:
            conn.execute("ROLLBACK TO sp_preflight;")
            conn.execute("RELEASE sp_preflight;")
            first = errors[0]
            return {
                "ok": False,
                "error": first["message"],
                "error_code": first["error_code"],
                "message": first["message"],
                "errors": errors,
                "reassigned": [],
            }
        conn.execute("RELEASE sp_preflight;")
        return {"ok": True, "reassigned": reassigned_items, "_caller_updates": pending_caller_updates}

    res = _run_immediate_tx(db_path, _tx)
    caller_updates = res.pop("_caller_updates", None)
    if res.get("ok") and caller_updates:
        for idx, ist_disp, utc_iso in caller_updates:
            items[idx]["scheduled_time"] = ist_disp
            items[idx]["publish_at"] = utc_iso
    return res


def get_planner_range_data(
    start_date_ist: str,
    end_date_ist: str,
    *,
    db_path: Optional[Path] = None,
    min_lead_minutes: int = MIN_FUTURE_LEAD_MINUTES,
    now_utc: Optional[datetime] = None,
) -> Dict[str, Any]:
    """
    Aggregates the complete Planner dataset for `[start_date_ist, end_date_ist]` in one fast query:
    daily summaries, items list, conflicts, active templates/overrides/blocks, and quota/sync meta.
    """
    ref_utc = now_utc or datetime.now(timezone.utc)
    if ref_utc.tzinfo is None:
        ref_utc = ref_utc.replace(tzinfo=timezone.utc)

    s_date = date.fromisoformat(start_date_ist)
    e_date = date.fromisoformat(end_date_ist)
    if e_date < s_date:
        s_date, e_date = e_date, s_date

    conn = database.get_connection(db_path)
    try:
        rules = _load_schedule_rules_from_conn(conn)
        items = _normalize_planner_items_from_conn(conn)
        conflicts = _detect_conflicts_from_state(items, rules, min_lead_minutes=min_lead_minutes, now_utc=ref_utc)

        items_by_date: Dict[str, List[Dict[str, Any]]] = {}
        physical_by_date: Dict[str, List[Dict[str, Any]]] = {}
        for it in items:
            rd = it.get("release_date_ist")
            if rd:
                items_by_date.setdefault(rd, []).append(it)
            if it.get("kind") == "upload":
                pd = it.get("physical_date_ist")
                if pd:
                    physical_by_date.setdefault(pd, []).append(it)

        days: List[Dict[str, Any]] = []
        next_cutoff_iso: Optional[str] = None
        cur = s_date
        while cur <= e_date:
            d_str = cur.isoformat()
            d_sum = build_day_summary(
                d_str,
                items,
                rules,
                now_utc=ref_utc,
                min_lead_minutes=min_lead_minutes,
                day_items=items_by_date.get(d_str, []),
                physical_uploads=physical_by_date.get(d_str, []),
            )
            days.append(d_sum)
            c_iso = d_sum.get("next_cutoff_utc")
            if c_iso and (next_cutoff_iso is None or c_iso < next_cutoff_iso):
                next_cutoff_iso = c_iso
            cur += timedelta(days=1)

        meta_rows = conn.execute("SELECT key, value, updated_at FROM planner_sync_meta").fetchall()
        sync_meta = {r["key"]: {"value": r["value"], "updated_at": r["updated_at"]} for r in meta_rows}
        audit_rows = conn.execute("SELECT * FROM schedule_audit_log ORDER BY id DESC LIMIT 30").fetchall()

        return {
            "ok": True,
            "server_now_utc": database.format_utc_iso_canonical(ref_utc),
            "min_lead_minutes": min_lead_minutes,
            "next_slot_cutoff_utc": next_cutoff_iso,
            "start_date_ist": s_date.isoformat(),
            "end_date_ist": e_date.isoformat(),
            "global_cap": rules["global_cap"],
            "days": days,
            "items": items,
            "conflicts": conflicts,
            "templates": list(rules["templates"].values()),
            "day_overrides": list(rules["overrides"].values()),
            "blocked_slots": rules["blocks"],
            "sync_meta": sync_meta,
            "recent_audit": [dict(r) for r in audit_rows],
        }
    finally:
        conn.close()


def detect_template_impact_conflicts(
    db_path: Optional[Path] = None,
) -> List[Dict[str, Any]]:
    """
    Finds reserved/scheduled future items whose slot no longer matches the configured
    template/override or falls on a blocked slot / exceeds effective daily cap.
    Never moves existing items automatically.
    """
    conn = database.get_connection(db_path)
    try:
        rules = _load_schedule_rules_from_conn(conn)
        items = _normalize_planner_items_from_conn(conn)
        impacts = _detect_conflicts_from_state(items, rules)
        # Also note items whose time_ist isn't in configured slots for their day
        for it in items:
            if not it.get("consumes_capacity"):
                continue
            d_ist = it.get("release_date_ist")
            hhmm = it.get("release_hhmm_ist")
            if not d_ist or not hhmm:
                continue
            if it["status"] in ("published", "uploaded", "completed", "private"):
                continue
            rule = resolve_day_schedule_rule(d_ist, rules)
            if rule["enabled"] and rule["slots_ist"] and hhmm not in rule["slots_ist"] and hhmm not in rule["blocked_slots"]:
                impacts.append({
                    "conflict_type": "OUTSIDE_TEMPLATE_SLOT",
                    "severity": "info",
                    "item_kind": it["kind"],
                    "item_id": it["item_id"],
                    "title": it.get("title"),
                    "date_ist": d_ist,
                    "time_ist": hhmm,
                    "message": f"{d_ist} {hhmm} IST is a custom slot outside the configured template.",
                })
        return impacts
    finally:
        conn.close()
