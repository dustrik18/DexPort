"""DexPort RC11 — Privacy Policy Versioning, Local Retention & Granular Data Removal.

Implements the locally verifiable policy requirements for:
- LC-04: Material Privacy Policy change notifications & renewed consent tracking
         (editorial-only revisions never interrupt users).
- LC-05: Configurable local retention controls with preview & safe transactional purge.
         Provisional defaults are explicitly marked provisional and never delete
         original media, active/scheduled jobs, or queue records.
         YouTube API 30-day refresh/deletion rule is surfaced explicitly.
- LC-06: Granular local data removal (eligible history, application logs,
         YouTube disconnect/revoke separation, Gemini key removal, full reset)
         requiring explicit confirmation and protecting original video files.
- LC-17: Separate local YouTube disconnection vs external authorization revocation.
         Never performs live network revocation during isolated/test execution.
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

import database

# Policy versioning (LC-04)
CURRENT_PRIVACY_POLICY_VERSION = "1.0-draft-rc11"
CURRENT_PRIVACY_MATERIAL_REV = 1

# Provisional retention recommendations (LC-05 — NOT finalized requirements)
PROVISIONAL_RETENTION_DAYS: Dict[str, int] = {
    "app_logs_days": 30,
    "error_records_days": 30,
    "upload_history_days": 90,
}

# Only terminal, non-scheduled upload records may be purged locally.
ELIGIBLE_TERMINAL_UPLOAD_STATUSES = ("uploaded", "published", "failed", "cancelled")

YOUTUBE_API_REFRESH_DAYS = 30
YOUTUBE_API_REVOKE_DELETE_DAYS = 7

YOUTUBE_API_RETENTION_NOTICE = (
    "YouTube API Services Developer Policies require authorized user data to be refreshed "
    "or deleted every 30 calendar days, and deleted within 7 calendar days after consent "
    "revocation. Provider rules override the provisional 90-day local history recommendation."
)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _to_iso_z(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso_utc(raw: Any) -> Optional[datetime]:
    if not raw:
        return None
    try:
        s = str(raw).strip().replace("Z", "+00:00")
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def _get_setting(key: str, default: str = "", db_path: Optional[Path] = None) -> str:
    val = database.get_setting(key, default=default, db_path=db_path)
    return str(val if val is not None else default)


def _is_isolated_mode() -> bool:
    return any(
        os.environ.get(k) == "1"
        for k in ("SHORTSUPLOADER_TEST_MODE", "SHORTSUPLOADER_ISOLATED_TEST", "SHORTSUPLOADER_STRICT_ISOLATION")
    )


def is_consent_withdrawn(db_path: Optional[Path] = None) -> bool:
    """Returns True when the user has explicitly withdrawn privacy/AI processing consent."""
    return _get_setting("privacy_consent_withdrawn", "0", db_path=db_path).strip() == "1"


def get_data_classification() -> Dict[str, Any]:
    """Documents the 7 data categories and applicable retention rules (LC-05)."""
    return {
        "youtube_api_policy_note": YOUTUBE_API_RETENTION_NOTICE,
        "categories": [
            {
                "id": "user_provided",
                "label": "User-provided information",
                "examples": "Manual titles/overrides, creator/game tags, preferences, media folder path",
                "retention": "Until edited, cleared, or reset by user",
                "auto_delete": False,
            },
            {
                "id": "local_operational",
                "label": "Locally generated operational records",
                "examples": "Queue rows, schedules, activity_events, uploader.log",
                "retention": "Configurable (provisional 30d logs/errors; manual by default)",
                "auto_delete": "configurable",
            },
            {
                "id": "duplicate_hashes",
                "label": "Local duplicate-prevention hashes",
                "examples": "Locally computed SHA-256 of MP4 files (uploads.sha256)",
                "retention": "Retained separately from API-derived fields to prevent duplicate uploads",
                "auto_delete": False,
            },
            {
                "id": "youtube_api_derived",
                "label": "YouTube API-derived information",
                "examples": "Remote reconciliation status, channel metadata cache",
                "retention": "Refresh or delete every 30 calendar days; delete within 7 days after revocation",
                "auto_delete": "provider_mandated_30d",
            },
            {
                "id": "credentials_tokens",
                "label": "Authorization credentials and tokens",
                "examples": "token.dpapi, client_secret.json, Gemini API key (DPAPI)",
                "retention": "Until disconnected, removed, or revoked",
                "auto_delete": False,
            },
            {
                "id": "active_scheduled",
                "label": "Scheduled or active operations",
                "examples": "approved, uploading, scheduled rows",
                "retention": "Protected from automatic retention purge until completed/cancelled",
                "auto_delete": False,
            },
            {
                "id": "diagnostics",
                "label": "Diagnostic records",
                "examples": "Locally exported redacted diagnostic JSON reports",
                "retention": "Until manually deleted by user (never auto-transmitted)",
                "auto_delete": False,
            },
        ],
    }


def get_privacy_status(
    *,
    db_path: Optional[Path] = None,
    current_version: str = CURRENT_PRIVACY_POLICY_VERSION,
    current_material_rev: int = CURRENT_PRIVACY_MATERIAL_REV,
) -> Dict[str, Any]:
    """Returns non-secret LC-04/LC-05/LC-06 privacy & consent status."""
    ack_ver = _get_setting("privacy_policy_version_ack", "", db_path=db_path)
    try:
        ack_rev = int(_get_setting("privacy_policy_material_rev_ack", "0", db_path=db_path) or "0")
    except ValueError:
        ack_rev = 0
    withdrawn = _get_setting("privacy_consent_withdrawn", "0", db_path=db_path) == "1"
    data_consent = _get_setting("data_processing_consent", "0", db_path=db_path) == "1"

    material_update_pending = (ack_rev < int(current_material_rev)) or withdrawn
    return {
        "policy_version": current_version,
        "material_revision": int(current_material_rev),
        "acknowledged_version": ack_ver,
        "acknowledged_material_revision": ack_rev,
        "data_processing_consent": data_consent,
        "consent_withdrawn": withdrawn,
        "material_update_pending": material_update_pending,
        "editorial_only_change": (not material_update_pending) and (ack_ver != current_version),
        "retention": get_retention_policy(db_path=db_path),
        "disclosures": {
            "original_media_never_auto_deleted": True,
            "local_deletion_vs_external_revocation": (
                "Deleting local history or disconnecting YouTube does not delete published videos "
                "from YouTube. External authorization revocation must be performed separately or "
                "explicitly requested."
            ),
            "youtube_api_retention_notice": YOUTUBE_API_RETENTION_NOTICE,
            "telemetry_enabled": False,
        },
    }


def acknowledge_privacy_policy(
    *,
    policy_version: str = CURRENT_PRIVACY_POLICY_VERSION,
    material_revision: int = CURRENT_PRIVACY_MATERIAL_REV,
    accepted: bool = True,
    db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Records informed user acknowledgment or withdrawal of Privacy Policy consent (LC-04)."""
    now = _to_iso_z(_utc_now())
    if accepted:
        database.set_settings_batch(
            {
                "privacy_policy_version_ack": str(policy_version)[:64],
                "privacy_policy_material_rev_ack": str(int(material_revision)),
                "privacy_policy_ack_at": now,
                "privacy_consent_withdrawn": "0",
                "data_processing_consent": "1",
                "gemini_upload_consent": "1",
            },
            db_path=db_path,
        )
    else:
        database.set_settings_batch(
            {
                "privacy_consent_withdrawn": "1",
                "data_processing_consent": "0",
                "gemini_upload_consent": "0",
                "privacy_consent_withdrawn_at": now,
            },
            db_path=db_path,
        )
    return get_privacy_status(
        db_path=db_path,
        current_version=policy_version,
        current_material_rev=material_revision,
    )


def get_retention_policy(db_path: Optional[Path] = None) -> Dict[str, Any]:
    """Returns current retention configuration; 0 means keep until manual removal."""
    def _read_days(key: str, fallback: int) -> int:
        raw = _get_setting(key, str(fallback), db_path=db_path).strip()
        try:
            v = int(raw)
            return v if 0 <= v <= 3650 else fallback
        except ValueError:
            return fallback

    return {
        "app_logs_days": _read_days("retention_app_logs_days", 0),
        "error_records_days": _read_days("retention_error_records_days", 0),
        "upload_history_days": _read_days("retention_upload_history_days", 0),
        "exported_diagnostics": "manual",
        "preferences": "until_reset",
        "credentials": "until_removed",
        "original_videos": "never_auto_deleted",
        "provisional_recommendations": dict(PROVISIONAL_RETENTION_DAYS),
        "provisional_only": True,
        "youtube_api_retention_notice": YOUTUBE_API_RETENTION_NOTICE,
    }


def update_retention_policy(
    payload: Dict[str, Any],
    *,
    db_path: Optional[Path] = None,
) -> Tuple[bool, Dict[str, Any], Optional[str]]:
    """Validates and persists configurable local retention settings (LC-05)."""
    if not isinstance(payload, dict):
        return False, get_retention_policy(db_path=db_path), "Invalid retention payload."

    mapping = {
        "app_logs_days": "retention_app_logs_days",
        "error_records_days": "retention_error_records_days",
        "upload_history_days": "retention_upload_history_days",
    }
    updates: Dict[str, str] = {}
    for field, db_key in mapping.items():
        if field not in payload:
            continue
        raw = payload[field]
        if isinstance(raw, bool):
            return False, get_retention_policy(db_path=db_path), f"'{field}' must be an integer between 0 and 3650."
        try:
            days = int(raw)
        except (TypeError, ValueError):
            return False, get_retention_policy(db_path=db_path), f"'{field}' must be an integer between 0 and 3650."
        if days < 0 or days > 3650:
            return False, get_retention_policy(db_path=db_path), f"'{field}' must be between 0 (manual) and 3650 days."
        updates[db_key] = str(days)

    if updates:
        database.set_settings_batch(updates, db_path=db_path)
    return True, get_retention_policy(db_path=db_path), None


def _collect_purge_candidates(
    conn,
    policy: Dict[str, Any],
    now_utc: datetime,
) -> Dict[str, Any]:
    """Identifies eligible expired row IDs without modifying any table."""
    hist_days = int(policy.get("upload_history_days", 0) or 0)
    log_days = int(policy.get("app_logs_days", 0) or 0)
    err_days = int(policy.get("error_records_days", 0) or 0)

    upload_ids = []
    if hist_days > 0:
        cutoff = now_utc - timedelta(days=hist_days)
        rows = conn.execute(
            "SELECT id, status, uploaded_at, publish_at FROM uploads "
            "WHERE status IN ('uploaded', 'published', 'failed', 'cancelled')"
        ).fetchall()
        for r in rows:
            ts = _parse_iso_utc(r["uploaded_at"] or r["publish_at"])
            if ts is not None and ts < cutoff:
                upload_ids.append(r["id"])

    event_ids = []
    if log_days > 0 or err_days > 0:
        try:
            rows = conn.execute("SELECT id, severity, created_at FROM activity_events").fetchall()
            log_cutoff = (now_utc - timedelta(days=log_days)) if log_days > 0 else None
            err_cutoff = (now_utc - timedelta(days=err_days)) if err_days > 0 else None
            for r in rows:
                sev = str(r["severity"] or "").lower()
                ts = _parse_iso_utc(r["created_at"])
                if ts is None:
                    continue
                if sev in ("error", "critical"):
                    if err_cutoff is not None and ts < err_cutoff:
                        event_ids.append(r["id"])
                else:
                    if log_cutoff is not None and ts < log_cutoff:
                        event_ids.append(r["id"])
        except Exception:
            pass

    return {
        "upload_history_count": len(upload_ids),
        "activity_events_count": len(event_ids),
        "upload_ids": upload_ids,
        "event_ids": event_ids,
        "original_videos_affected": 0,
        "active_or_scheduled_affected": 0,
    }


def preview_retention_purge(
    *,
    policy: Optional[Dict[str, Any]] = None,
    now_utc: Optional[datetime] = None,
    db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Non-destructive dry-run preview of eligible local retention purge counts."""
    eff_policy = policy if policy is not None else get_retention_policy(db_path=db_path)
    eff_now = now_utc or _utc_now()
    with database.scoped_db_connection(db_path):
        conn = database.get_connection(db_path)
        found = _collect_purge_candidates(conn, eff_policy, eff_now)
    return {
        "ok": True,
        "preview": True,
        "upload_history_count": found["upload_history_count"],
        "activity_events_count": found["activity_events_count"],
        "original_videos_affected": 0,
        "active_or_scheduled_affected": 0,
    }


def execute_retention_purge(
    *,
    confirm: bool = False,
    policy: Optional[Dict[str, Any]] = None,
    now_utc: Optional[datetime] = None,
    db_path: Optional[Path] = None,
) -> Tuple[bool, Dict[str, Any], Optional[str]]:
    """Executes idempotent transactional purge of eligible expired local records (LC-05)."""
    if not confirm:
        return False, {"ok": False}, "Explicit confirm=true is required before purging expired local records."
    eff_policy = policy if policy is not None else get_retention_policy(db_path=db_path)
    eff_now = now_utc or _utc_now()
    with database.scoped_db_connection(db_path):
        conn = database.get_connection(db_path)
        found = _collect_purge_candidates(conn, eff_policy, eff_now)
        if found["upload_ids"]:
            q = ",".join("?" for _ in found["upload_ids"])
            conn.execute(f"DELETE FROM uploads WHERE id IN ({q})", found["upload_ids"])
        if found["event_ids"]:
            q = ",".join("?" for _ in found["event_ids"])
            conn.execute(f"DELETE FROM activity_events WHERE id IN ({q})", found["event_ids"])
        conn.commit()
    return (
        True,
        {
            "ok": True,
            "deleted_upload_history": found["upload_history_count"],
            "deleted_activity_events": found["activity_events_count"],
            "original_videos_deleted": 0,
            "active_or_scheduled_deleted": 0,
        },
        None,
    )


def clear_eligible_history(
    *,
    confirm: bool = False,
    db_path: Optional[Path] = None,
) -> Tuple[bool, Dict[str, Any], Optional[str]]:
    """Clears terminal upload history records only; preserves scheduled jobs & original media (LC-06)."""
    if not confirm:
        return False, {"ok": False}, "Explicit confirm=true is required to clear upload history."
    with database.scoped_db_connection(db_path):
        conn = database.get_connection(db_path)
        cur = conn.execute(
            "DELETE FROM uploads WHERE status IN ('uploaded', 'published', 'failed', 'cancelled')"
        )
        deleted = cur.rowcount if cur.rowcount is not None else 0
        conn.commit()
    return (
        True,
        {
            "ok": True,
            "deleted_upload_history": int(deleted),
            "original_videos_deleted": 0,
            "active_or_scheduled_deleted": 0,
            "note": "Published YouTube videos and original local video files were not deleted.",
        },
        None,
    )


def clear_application_logs(
    *,
    confirm: bool = False,
    log_file: Optional[Path] = None,
    db_path: Optional[Path] = None,
) -> Tuple[bool, Dict[str, Any], Optional[str]]:
    """Clears local activity events and truncates the local application log file (LC-06)."""
    if not confirm:
        return False, {"ok": False}, "Explicit confirm=true is required to clear application logs."
    deleted_events = 0
    with database.scoped_db_connection(db_path):
        conn = database.get_connection(db_path)
        try:
            cur = conn.execute("DELETE FROM activity_events")
            deleted_events = cur.rowcount if cur.rowcount is not None else 0
            conn.commit()
        except Exception:
            deleted_events = 0
    truncated_log = False
    if log_file is not None and Path(log_file).is_file():
        Path(log_file).write_text("", encoding="utf-8")
        truncated_log = True
    return (
        True,
        {
            "ok": True,
            "deleted_activity_events": int(deleted_events),
            "log_file_truncated": truncated_log,
            "original_videos_deleted": 0,
        },
        None,
    )


def disconnect_youtube_account(
    *,
    confirm: bool = False,
    revoke_remote: bool = False,
    revoke_fn: Optional[Callable[[], Tuple[bool, Optional[str]]]] = None,
    remove_local_tokens_fn: Optional[Callable[[], int]] = None,
) -> Tuple[bool, Dict[str, Any], Optional[str]]:
    """Separates local YouTube disconnection from external authorization revocation (LC-06, LC-17).

    In isolated/test mode, external network revocation is never attempted unless
    a mock ``revoke_fn`` is explicitly supplied.
    """
    if not confirm:
        return False, {"ok": False}, "Explicit confirm=true is required to disconnect YouTube."

    removed_files = 0
    if remove_local_tokens_fn is not None:
        removed_files = int(remove_local_tokens_fn() or 0)
    else:
        import youtube_auth
        for p in (youtube_auth.get_protected_token_file(), youtube_auth.get_token_file()):
            if p and p.is_file():
                p.unlink()
                removed_files += 1

    # Also scrub cached YouTube channel identity & avatar cache files on disconnect/revoke
    try:
        import youtube_auth
        if hasattr(youtube_auth, "invalidate_channel_cache"):
            youtube_auth.invalidate_channel_cache()
        if hasattr(youtube_auth, "get_channel_avatar_file"):
            av = youtube_auth.get_channel_avatar_file()
            if av and Path(av).is_file():
                Path(av).unlink()
    except Exception:
        pass

    remote_status = "not_requested"
    remote_error: Optional[str] = None
    if revoke_remote:
        try:
            database.set_setting("youtube_auth_revoked_at", _to_iso_z(_utc_now()))
        except Exception:
            pass
        if revoke_fn is not None:
            ok_r, err_r = revoke_fn()
            remote_status = "revoked" if ok_r else "failed"
            remote_error = err_r
        elif _is_isolated_mode():
            remote_status = "skipped_isolated_mode"
            remote_error = "Remote revocation skipped in isolated/test mode."
        else:
            remote_status = "manual_required"
            remote_error = (
                "Revoke access in Google Account -> Security -> Third-party apps to complete "
                "external authorization revocation."
            )

    return (
        True,
        {
            "ok": True,
            "local_disconnected": True,
            "removed_token_files": removed_files,
            "remote_revocation_status": remote_status,
            "remote_revocation_error": remote_error,
            "original_videos_deleted": 0,
            "published_videos_deleted": 0,
            "warning": (
                "Disconnecting or revoking access does not delete published videos or original "
                "local clips. Already scheduled YouTube releases may still publish."
            ),
        },
        None,
    )


def enforce_youtube_api_retention(
    *,
    now_utc: Optional[datetime] = None,
    revoked: bool = False,
    revoked_at: Optional[datetime] = None,
    force_immediate: bool = False,
    dry_run: bool = False,
    confirm: bool = False,
    db_path: Optional[Path] = None,
) -> Tuple[bool, Dict[str, Any], Optional[str]]:
    """Enforces YouTube API Services Developer Policies field-level retention on ``uploads``.

    Scrubs ONLY YouTube API-derived columns (``youtube_publish_at``, ``youtube_sync_state``,
    ``youtube_last_synced_at``, ``channel_id``, ``last_schedule_error``) while strictly
    preserving:
    - Local duplicate-prevention hash (``sha256``)
    - User-provided/local operational fields (``file_name``, ``file_path``, ``title``, ``status``)
    - Original local video files (never touched)

    Provisional local retention settings (e.g., ``upload_history_days = 90`` or ``0``)
    cannot disable or override this mandatory provider-rule enforcement.
    """
    if not dry_run and not confirm:
        return False, {"ok": False}, "Explicit confirm=true is required to scrub expired YouTube API-derived fields."

    eff_now = now_utc or _utc_now()
    cutoff_30d = eff_now - timedelta(days=YOUTUBE_API_REFRESH_DAYS)

    # Determine whether the 7-day post-revocation scrub applies
    revoke_scrub_due = False
    if revoked:
        if force_immediate:
            revoke_scrub_due = True
        elif revoked_at is not None:
            revoke_scrub_due = eff_now >= (revoked_at + timedelta(days=YOUTUBE_API_REVOKE_DELETE_DAYS))
        else:
            revoke_scrub_due = True

    with database.scoped_db_connection(db_path):
        conn = database.get_connection(db_path)
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(uploads)").fetchall()}
        api_cols = [c for c in ("youtube_publish_at", "youtube_last_synced_at", "channel_id", "last_schedule_error") if c in cols]
        has_sync_state = "youtube_sync_state" in cols

        select_cols = ["id", "status"]
        for c in ("youtube_last_synced_at", "youtube_sync_state", "youtube_publish_at", "channel_id", "last_schedule_error"):
            if c in cols:
                select_cols.append(c)

        rows = conn.execute(f"SELECT {', '.join(select_cols)} FROM uploads").fetchall()
        target_ids = []
        mode = "30d_refresh_expiry"
        for r in rows:
            has_api_data = any(r[c] is not None and str(r[c]).strip() != "" for c in api_cols)
            sync_state = str(r["youtube_sync_state"] or "").lower() if has_sync_state else ""
            if revoke_scrub_due:
                if has_api_data or (has_sync_state and sync_state not in ("", "unverified")):
                    target_ids.append(r["id"])
                    mode = "revocation_7d_purge"
            else:
                if not has_api_data:
                    continue
                synced_dt = _parse_iso_utc(r["youtube_last_synced_at"]) if "youtube_last_synced_at" in cols else None
                if synced_dt is not None and synced_dt < cutoff_30d:
                    target_ids.append(r["id"])

        if not dry_run and target_ids:
            set_parts = [f"{c} = NULL" for c in api_cols]
            if has_sync_state:
                new_state = "'unverified'" if revoke_scrub_due else "'stale_unverified'"
                set_parts.append(f"youtube_sync_state = {new_state}")
            if set_parts:
                q = ",".join("?" for _ in target_ids)
                conn.execute(f"UPDATE uploads SET {', '.join(set_parts)} WHERE id IN ({q})", target_ids)
                conn.commit()

    return (
        True,
        {
            "ok": True,
            "dry_run": bool(dry_run),
            "mode": mode,
            "affected_rows": len(target_ids),
            "scrubbed_fields": api_cols + (["youtube_sync_state"] if has_sync_state else []),
            "duplicate_hashes_preserved": True,
            "original_videos_deleted": 0,
            "provider_policy_overrides_local_setting": True,
        },
        None,
    )


def start_periodic_retention_thread(interval_seconds: int = 21600) -> bool:
    """Starts a single lightweight daemon thread (default 6h) for continuous-session retention.

    Note: A local-first desktop app cannot execute while the user's PC is powered off;
    startup + periodic checks together cover both continuous sessions and restarts.
    """
    import threading
    if _is_isolated_mode():
        return False
    if getattr(start_periodic_retention_thread, "_started", False):
        return False
    start_periodic_retention_thread._started = True  # type: ignore[attr-defined]

    def _loop() -> None:
        ev = threading.Event()
        while not ev.wait(max(60, int(interval_seconds))):
            try:
                rev_raw = database.get_setting("youtube_auth_revoked_at", default="")
                rev_dt = _parse_iso_utc(rev_raw) if rev_raw else None
                enforce_youtube_api_retention(
                    revoked=bool(rev_dt),
                    revoked_at=rev_dt,
                    dry_run=False,
                    confirm=True,
                )
            except Exception:
                pass

    t = threading.Thread(target=_loop, name="dexport-yt-retention", daemon=True)
    t.start()
    return True


def reset_dexport_local_state(
    *,
    confirm: bool = False,
    log_file: Optional[Path] = None,
    db_path: Optional[Path] = None,
) -> Tuple[bool, Dict[str, Any], Optional[str]]:
    """Resets local DexPort state safely while protecting original media (LC-06).

    Ensures live uploads are disabled and Privacy Policy consent is NOT silently accepted.
    """
    if not confirm:
        return False, {"ok": False}, "Explicit confirm=true is required to reset DexPort."

    ok_h, hist_res, _ = clear_eligible_history(confirm=True, db_path=db_path)
    ok_l, log_res, _ = clear_application_logs(confirm=True, log_file=log_file, db_path=db_path)

    database.set_settings_batch(
        {
            "simulation_mode": "1",
            "live_uploads_enabled": "0",
            "data_processing_consent": "0",
            "gemini_upload_consent": "0",
            "privacy_policy_version_ack": "",
            "privacy_policy_material_rev_ack": "0",
            "privacy_consent_withdrawn": "0",
            "retention_app_logs_days": "0",
            "retention_error_records_days": "0",
            "retention_upload_history_days": "0",
            "onboarding_completed": "0",
            "onboarding_step": "welcome",
        },
        db_path=db_path,
    )
    return (
        True,
        {
            "ok": True,
            "history_cleared": bool(ok_h),
            "deleted_upload_history": hist_res.get("deleted_upload_history", 0),
            "logs_cleared": bool(ok_l),
            "deleted_activity_events": log_res.get("deleted_activity_events", 0),
            "live_uploads_enabled": False,
            "simulation_mode": True,
            "data_processing_consent": False,
            "original_videos_deleted": 0,
            "note": (
                "Local settings, consent, logs, and terminal history were reset. "
                "Original video files and media folders were NOT deleted. "
                "Removing local data does not revoke external Google/YouTube authorization."
            ),
        },
        None,
    )
