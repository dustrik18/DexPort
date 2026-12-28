"""DexPort V1 Workstream B — Public-User Onboarding Service.

Provides clean first-run detection, user-selected media directory creation &
write-permission validation, safe defaults, explicit consent tracking, and
non-exposing readiness checks without developer-specific assumptions.

Never reads, migrates, or exposes production credentials or secrets.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import database


def _get_setting(key: str, default: str = "", db_path: Optional[Path] = None) -> str:
    val = database.get_setting(key, default=default, db_path=db_path)
    return str(val if val is not None else default)


def _set_setting(key: str, value: Any, db_path: Optional[Path] = None) -> None:
    database.set_setting(key, str(value), db_path=db_path)


def validate_and_prepare_media_dirs(base_dir: str | Path) -> Tuple[bool, Dict[str, str], Optional[str]]:
    """Validates a user-selected root media folder and safely creates Pending/Uploaded/Failed/Rejected.

    Performs a temporary write-permission probe so read-only folders fail clearly
    with actionable guidance before any clips are imported.
    """
    raw = str(base_dir or "").strip()
    if not raw:
        return False, {}, "Please choose a valid media folder path."
    try:
        root = Path(raw).expanduser().resolve()
    except Exception as exc:
        return False, {}, f"Invalid folder path: {exc}"

    if not Path(raw).expanduser().is_absolute():
        return False, {}, "Choose an absolute folder path."
    if root == root.parent:
        return False, {}, "Choose a dedicated workspace, not a drive root."
    if root.exists() and not root.is_dir():
        return False, {}, "Selected path exists but is not a folder."

    subdirs = {
        "pending_folder": root / "Pending",
        "uploaded_folder": root / "Uploaded",
        "failed_folder": root / "Failed",
        "rejected_folder": root / "Rejected",
    }
    try:
        if any(sub.is_symlink() or (sub.exists() and sub.resolve() != sub) for sub in subdirs.values()):
            return False, {}, "Workspace subfolders must not redirect to another location."
        root.mkdir(parents=True, exist_ok=True)
        for sub in subdirs.values():
            sub.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(prefix=".dexport_perm_", dir=str(sub))
            os.close(fd)
            os.unlink(tmp_name)
    except PermissionError:
        return False, {}, "Permission denied: DexPort cannot write to the selected folder. Choose a folder inside your user profile or grant write access."
    except OSError as exc:
        return False, {}, f"Could not prepare media folders: {exc}"

    return True, {k: str(v) for k, v in subdirs.items()}, None


def is_first_run_needed(db_path: Optional[Path] = None) -> bool:
    """Returns True for a clean new installation that has not completed onboarding."""
    completed = _get_setting("onboarding_completed", "0", db_path=db_path).strip().lower()
    return completed not in ("1", "true", "yes")


def get_onboarding_status(db_path: Optional[Path] = None) -> Dict[str, Any]:
    """Returns non-secret onboarding readiness state safe for UI rendering."""
    import credential_store
    import settings_service
    import youtube_auth

    gemini_st = settings_service.get_gemini_key_status()
    token_dpapi = youtube_auth.get_protected_token_file()
    token_legacy = youtube_auth.get_token_file()
    has_oauth_token = token_dpapi.is_file() or token_legacy.is_file()
    secret_exists = False
    try:
        secret_exists = (youtube_auth.get_credentials_dir() / "client_secret.json").is_file()
    except Exception:
        secret_exists = False

    media_root = _get_setting("onboarding_media_root", "", db_path=db_path)
    missing_items: List[str] = []
    if not media_root:
        missing_items.append("media_folder")
    if not secret_exists:
        missing_items.append("oauth_client_secret")
    if not has_oauth_token:
        missing_items.append("youtube_authorization")
    if not gemini_st.get("configured"):
        missing_items.append("gemini_api_key")

    return {
        "first_run_needed": is_first_run_needed(db_path=db_path),
        "onboarding_completed": not is_first_run_needed(db_path=db_path),
        "onboarding_cancelled": _get_setting("onboarding_cancelled", "0", db_path=db_path) == "1",
        "onboarding_step": _get_setting("onboarding_step", "welcome", db_path=db_path),
        "media_root": media_root,
        "default_visibility": _get_setting("default_visibility", "private", db_path=db_path),
        "preferred_release_time": _get_setting("preferred_release_time", "18:00", db_path=db_path),
        "data_processing_consent": _get_setting("data_processing_consent", "0", db_path=db_path) == "1",
        "gemini_deferred": _get_setting("gemini_deferred", "0", db_path=db_path) == "1",
        "dpapi_available": credential_store.is_dpapi_available(),
        "dpapi_token_mode_default": youtube_auth.is_dpapi_token_mode_enabled(),
        "oauth_client_configured": secret_exists,
        "youtube_token_present": has_oauth_token,
        "gemini_configured": bool(gemini_st.get("configured")),
        "missing_items": missing_items,
        "disclosures": {
            "gemini_external_video_processing": "When you start metadata preparation or regeneration, the selected MP4 file is sent to Google's Gemini API for analysis.",
            "local_storage_only_default": "Queue, schedules, settings, upload history, and logs remain stored locally on your Windows PC.",
            "safe_default_visibility": "private",
            "explicit_live_upload_consent_required": True,
        },
    }


def apply_onboarding_setup(payload: Dict[str, Any], db_path: Optional[Path] = None) -> Tuple[bool, Dict[str, Any], Optional[str]]:
    """Persists partial or complete onboarding configuration safely across restarts."""
    if not isinstance(payload, dict):
        return False, get_onboarding_status(db_path=db_path), "Invalid onboarding payload."

    if payload.get("cancel"):
        _set_setting("onboarding_cancelled", "1", db_path=db_path)
        if payload.get("step"):
            _set_setting("onboarding_step", str(payload["step"])[:40], db_path=db_path)
        return True, get_onboarding_status(db_path=db_path), None

    if payload.get("media_root"):
        ok, dirs, err = validate_and_prepare_media_dirs(payload["media_root"])
        if not ok:
            return False, get_onboarding_status(db_path=db_path), err
        database.set_settings_batch({"onboarding_media_root": str(Path(payload["media_root"]).expanduser().resolve()), **dirs}, db_path=db_path)

    if "data_processing_consent" in payload:
        consent = "1" if payload["data_processing_consent"] is True else "0"
        database.set_settings_batch({"data_processing_consent": consent, "gemini_upload_consent": consent}, db_path=db_path)

    if "gemini_deferred" in payload:
        _set_setting("gemini_deferred", "1" if payload["gemini_deferred"] is True else "0", db_path=db_path)

    if payload.get("step"):
        _set_setting("onboarding_step", str(payload["step"])[:40], db_path=db_path)

    # Validate and persist preferred release time (IST HH:MM)
    if "preferred_release_time" in payload:
        import re as _re
        prt = str(payload.get("preferred_release_time") or "").strip()
        if not _re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", prt):
            return False, get_onboarding_status(db_path=db_path), "Preferred release time must be in HH:MM (24-hour IST) format."
        _set_setting("preferred_release_time", prt, db_path=db_path)
    elif not _get_setting("preferred_release_time", "", db_path=db_path):
        _set_setting("preferred_release_time", "18:00", db_path=db_path)

    # Enforce safe default visibility ('private') during first-run setup
    if payload.get("default_visibility") in ("private", "unlisted", "public"):
        _set_setting("default_visibility", payload["default_visibility"], db_path=db_path)
    elif not _get_setting("default_visibility", "", db_path=db_path):
        _set_setting("default_visibility", "private", db_path=db_path)

    if payload.get("complete") is True:
        is_deferred = payload.get("skip_gemini") is True or payload.get("gemini_deferred") is True or _get_setting("gemini_deferred", "0", db_path=db_path) == "1"
        if _get_setting("data_processing_consent", "0", db_path=db_path) != "1" and not is_deferred:
            return False, get_onboarding_status(db_path=db_path), "Please review the external processing disclosure or defer Gemini."
        _set_setting("onboarding_completed", "1", db_path=db_path)
        _set_setting("onboarding_cancelled", "0", db_path=db_path)
        _set_setting("onboarding_step", "done", db_path=db_path)

    return True, get_onboarding_status(db_path=db_path), None
