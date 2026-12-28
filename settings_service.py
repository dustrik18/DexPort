"""
settings_service.py - Centralized Versioned Configuration, Validation & Safe Persistence
for Stage 11.3D.4 (Settings Foundation & Architecture).
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import activity_service
import database
import planner_service
from scheduler import MAX_UPLOADS_PER_DAY
from gemini_models import DEFAULT_FALLBACK_MODELS, DEFAULT_PRIMARY_MODEL


def is_forced_staging_dry_run() -> bool:
    """Returns True when isolated staging enforces dry-run via SHORTSUPLOADER_DRY_RUN=1."""
    return (
        os.environ.get("SHORTSUPLOADER_ISOLATED_TEST") == "1"
        and os.environ.get("SHORTSUPLOADER_DRY_RUN") == "1"
    )

CONFIG_SCHEMA_VERSION = 1

SETTINGS_CATEGORIES: Tuple[Dict[str, str], ...] = (
    {"id": "general", "label": "General", "description": "Upload defaults, daily cap, automation, and Windows startup."},
    {"id": "connections", "label": "Connections", "description": "YouTube OAuth 2.0 and Gemini API connection status."},
    {"id": "ai_metadata", "label": "AI & Metadata", "description": "Gemini model preferences, cooldowns, and metadata defaults."},
    {"id": "appearance", "label": "Appearance", "description": "Theme, interface zoom, and motion preferences."},
    {"id": "performance", "label": "Performance", "description": "Resource modes and concurrency without compromising integrity."},
    {"id": "notifications", "label": "Notifications", "description": "Toast visibility, severity threshold, and quiet preferences."},
    {"id": "storage_data", "label": "Storage & Data", "description": "Authorized media directories, cache limits, and retention."},
    {"id": "diagnostics", "label": "Diagnostics", "description": "Health checks, sanitized exports, backup/restore, and logging."},
)

_CATEGORY_IDS = {c["id"] for c in SETTINGS_CATEGORIES}

# Keys explicitly forbidden from general config export/import or settings overwrite
FORBIDDEN_CREDENTIAL_AND_ENV_KEYS = frozenset({
    "GEMINI_API_KEY",
    "gemini_api_key",
    "api_key",
    "token",
    "refresh_token",
    "access_token",
    "client_secret",
    "client_secret_json",
    "YOUTUBE_CLIENT_SECRET",
    "SHORTSUPLOADER_DB_PATH",
    "SHORTSUPLOADER_CREDENTIAL_DIR",
    "SHORTSUPLOADER_CREDENTIALS_DIR",
    "SHORTSUPLOADER_DATA_DIR",
    "SHORTSUPLOADER_DOTENV_PATH",
    "SHORTSUPLOADER_PENDING_DIR",
    "SHORTSUPLOADER_UPLOADED_DIR",
    "SHORTSUPLOADER_FAILED_DIR",
    "SHORTSUPLOADER_REJECTED_DIR",
    "PATH",
    "PYTHONPATH",
})


@dataclass(frozen=True)
class SettingSpec:
    key: str
    category: str
    label: str
    data_type: str
    default: Any
    persistence: str  # "sqlite" | "env_readonly" | "registry" | "client_local" | "runtime_status"
    sensitive: bool = False
    exportable: bool = True
    resettable: bool = True
    requires_restart: bool = False
    min_val: Optional[int] = None
    max_val: Optional[int] = None
    allowed_values: Optional[Tuple[str, ...]] = None
    description: str = ""

    def to_schema_dict(self) -> Dict[str, Any]:
        return {
            "key": self.key,
            "category": self.category,
            "label": self.label,
            "data_type": self.data_type,
            "default": self.default,
            "persistence": self.persistence,
            "sensitive": self.sensitive,
            "exportable": self.exportable,
            "resettable": self.resettable,
            "requires_restart": self.requires_restart,
            "min_val": self.min_val,
            "max_val": self.max_val,
            "allowed_values": list(self.allowed_values) if self.allowed_values else None,
            "description": self.description,
        }


SETTING_SPECS: Dict[str, SettingSpec] = {
    # 1. General
    "max_uploads_per_day": SettingSpec(
        key="max_uploads_per_day",
        category="general",
        label="Maximum Uploads Per Day (IST)",
        data_type="int",
        default=int(MAX_UPLOADS_PER_DAY),
        persistence="sqlite",
        min_val=1,
        max_val=50,
        description="Enforces daily Shorts release cap in IST (1 to 50, default 10). Subject to YouTube channel and API quota limits.",
    ),
    "default_visibility": SettingSpec(
        key="default_visibility",
        category="general",
        label="Default Visibility Target",
        data_type="enum",
        default="private",
        persistence="sqlite",
        allowed_values=("private", "unlisted", "public"),
        description="Default YouTube privacy status for uploaded clips.",
    ),
    "default_category": SettingSpec(
        key="default_category",
        category="general",
        label="Default Video Category ID",
        data_type="str",
        default="20",
        persistence="sqlite",
        min_val=1,
        max_val=999,
        description="Numeric YouTube video category ID (20 = Gaming).",
    ),
    "dry_run": SettingSpec(
        key="dry_run",
        category="general",
        label="Dry-Run Simulation Mode",
        data_type="bool",
        default=True,
        persistence="sqlite",
        description="Simulates YouTube payload building without executing live uploads.",
    ),
    "auto_upload": SettingSpec(
        key="auto_upload",
        category="general",
        label="Unattended Auto-Upload Mode",
        data_type="bool",
        default=False,
        persistence="sqlite",
        description="Automatically uploads approved clips on schedule when enabled.",
    ),
    "monitor_interval_seconds": SettingSpec(
        key="monitor_interval_seconds",
        category="general",
        label="Folder Monitor Interval (seconds)",
        data_type="int",
        default=5,
        persistence="sqlite",
        min_val=5,
        max_val=300,
        requires_restart=False,
        description="Polling interval for Pending folder monitoring when active.",
    ),
    "launch_at_startup": SettingSpec(
        key="launch_at_startup",
        category="general",
        label="Launch at Windows Startup",
        data_type="bool",
        default=False,
        persistence="registry",
        exportable=False,
        resettable=False,
        description="Managed via HKCU Windows Run registry key.",
    ),

    # 2. Connections (Sensitive & read-only status)
    "gemini_api_key_configured": SettingSpec(
        key="gemini_api_key_configured",
        category="connections",
        label="Gemini API Key Status",
        data_type="secret_status",
        default=False,
        persistence="env_readonly",
        sensitive=True,
        exportable=False,
        resettable=False,
        description="Masked boolean status of GEMINI_API_KEY in .env.",
    ),
    "youtube_oauth_configured": SettingSpec(
        key="youtube_oauth_configured",
        category="connections",
        label="YouTube OAuth Status",
        data_type="secret_status",
        default=False,
        persistence="runtime_status",
        sensitive=True,
        exportable=False,
        resettable=False,
        description="Non-secret OAuth client_secret and token discovery status.",
    ),

    # 3. AI & Metadata
    "primary_model": SettingSpec(
        key="primary_model",
        category="ai_metadata",
        label="Primary Gemini Model",
        data_type="enum",
        default=DEFAULT_PRIMARY_MODEL,
        persistence="sqlite",
        allowed_values=("gemini-3.5-flash-lite", "gemini-3.8-flash", "gemini-3.7-flash", "gemini-3.1-flash-lite"),
        exportable=True,
        resettable=True,
        requires_restart=False,
        description="Primary Gemini model used for metadata generation.",
    ),
    "fallback_models": SettingSpec(
        key="fallback_models",
        category="ai_metadata",
        label="Fallback Gemini Models",
        data_type="list_str",
        default=list(DEFAULT_FALLBACK_MODELS),
        persistence="sqlite",
        allowed_values=("gemini-3.5-flash-lite", "gemini-3.8-flash", "gemini-3.7-flash", "gemini-3.1-flash-lite"),
        exportable=True,
        resettable=True,
        requires_restart=False,
        description="Ordered fallback models if the primary model times out or hits quota.",
    ),
    "ai_cooldown_seconds": SettingSpec(
        key="ai_cooldown_seconds",
        category="ai_metadata",
        label="AI Request Cooldown (seconds)",
        data_type="int",
        default=2,
        persistence="sqlite",
        min_val=0,
        max_val=120,
        description="Minimum pause between consecutive AI metadata requests.",
    ),
    "ai_auto_generate_on_scan": SettingSpec(
        key="ai_auto_generate_on_scan",
        category="ai_metadata",
        label="Auto-Generate Metadata on Scan",
        data_type="bool",
        default=False,
        persistence="sqlite",
        description="Automatically run Gemini metadata generation when new clips are discovered.",
    ),
    "metadata_default_language": SettingSpec(
        key="metadata_default_language",
        category="ai_metadata",
        label="Default Metadata Language",
        data_type="enum",
        default="en",
        persistence="sqlite",
        allowed_values=("en", "hi", "hinglish", "auto"),
        description="Preferred language/tone for generated Shorts titles and descriptions.",
    ),
    "metadata_default_hashtags": SettingSpec(
        key="metadata_default_hashtags",
        category="ai_metadata",
        label="Default Fallback Hashtags",
        data_type="str",
        default="#Shorts #Gaming",
        persistence="sqlite",
        max_val=300,
        description="Fallback hashtags appended when clip context has none.",
    ),

    # 4. Appearance
    "theme": SettingSpec(
        key="theme",
        category="appearance",
        label="Application Theme",
        data_type="enum",
        default="classic",
        persistence="sqlite",
        allowed_values=("classic",),
        description="Visual theme (Classic is the default and only active theme in Batch A).",
    ),
    "interface_zoom_pct": SettingSpec(
        key="interface_zoom_pct",
        category="appearance",
        label="Interface Zoom (%)",
        data_type="int",
        default=100,
        persistence="sqlite",
        min_val=75,
        max_val=150,
        description="Persistent UI zoom percentage (75% to 150%).",
    ),
    "reduced_motion": SettingSpec(
        key="reduced_motion",
        category="appearance",
        label="Reduce Interface Animations",
        data_type="bool",
        default=False,
        persistence="sqlite",
        description="Minimizes transitions and animations for lower CPU/GPU overhead.",
    ),

    # 5. Performance
    "performance_mode": SettingSpec(
        key="performance_mode",
        category="performance",
        label="Performance Mode",
        data_type="enum",
        default="balanced",
        persistence="sqlite",
        allowed_values=("balanced", "low_resource", "high_responsiveness"),
        description="Balances responsiveness and memory usage without compromising upload integrity.",
    ),
    "max_concurrent_prep": SettingSpec(
        key="max_concurrent_prep",
        category="performance",
        label="Max Concurrent Prep Workers",
        data_type="int",
        default=1,
        persistence="sqlite",
        min_val=1,
        max_val=4,
        description="Maximum concurrent media preparation workers (1 recommended for laptops).",
    ),

    # 6. Notifications
    "notifications_enabled": SettingSpec(
        key="notifications_enabled",
        category="notifications",
        label="Enable Toast Notifications",
        data_type="bool",
        default=True,
        persistence="sqlite",
        description="Show non-blocking in-app status notifications.",
    ),
    "notifications_min_severity": SettingSpec(
        key="notifications_min_severity",
        category="notifications",
        label="Minimum Notification Severity",
        data_type="enum",
        default="info",
        persistence="sqlite",
        allowed_values=("info", "success", "warning", "error"),
        description="Minimum severity level displayed in toast notifications.",
    ),
    "notifications_desktop": SettingSpec(
        key="notifications_desktop",
        category="notifications",
        label="Desktop Tray Notifications",
        data_type="bool",
        default=True,
        persistence="sqlite",
        description="Allow tray balloon alerts for completed or failed operations.",
    ),

    # 7. Storage & Data
    "thumbnail_cache_max_mb": SettingSpec(
        key="thumbnail_cache_max_mb",
        category="storage_data",
        label="Thumbnail Cache Limit (MB)",
        data_type="int",
        default=250,
        persistence="sqlite",
        min_val=50,
        max_val=2048,
        description="Soft upper bound for cached video thumbnails before safe cleanup.",
    ),
    "activity_retention_days": SettingSpec(
        key="activity_retention_days",
        category="storage_data",
        label="Activity Log Retention (days)",
        data_type="int",
        default=30,
        persistence="sqlite",
        min_val=7,
        max_val=365,
        description="Number of days to retain completed activity timeline events.",
    ),
    "pending_folder": SettingSpec(
        key="pending_folder",
        category="storage_data",
        label="Pending Media Folder",
        data_type="str",
        default="",
        persistence="sqlite",
        description="Custom directory for incoming clips awaiting preparation/upload (empty uses default).",
    ),
    "uploaded_folder": SettingSpec(
        key="uploaded_folder",
        category="storage_data",
        label="Uploaded Media Folder",
        data_type="str",
        default="",
        persistence="sqlite",
        description="Custom directory for successfully uploaded clips (empty uses default).",
    ),
    "failed_folder": SettingSpec(
        key="failed_folder",
        category="storage_data",
        label="Failed Media Folder",
        data_type="str",
        default="",
        persistence="sqlite",
        description="Custom directory for clips that failed upload (empty uses default).",
    ),
    "rejected_folder": SettingSpec(
        key="rejected_folder",
        category="storage_data",
        label="Rejected Media Folder",
        data_type="str",
        default="",
        persistence="sqlite",
        description="Custom directory for rejected clips (empty uses default).",
    ),

    # 8. Diagnostics
    "diagnostics_log_level": SettingSpec(
        key="diagnostics_log_level",
        category="diagnostics",
        label="Diagnostic Log Level",
        data_type="enum",
        default="INFO",
        persistence="sqlite",
        allowed_values=("INFO", "WARNING", "ERROR", "DEBUG"),
        description="Verbosity for local application diagnostic logs.",
    ),
    "gemini_upload_consent": SettingSpec(
        key="gemini_upload_consent",
        category="ai_metadata",
        label="Gemini Video Transfer Consent",
        data_type="bool",
        default=False,
        persistence="sqlite",
        description="Explicit user consent to upload video clips to Google Gemini for metadata generation.",
    ),
    "diagnostics_include_traces": SettingSpec(
        key="diagnostics_include_traces",
        category="diagnostics",
        label="Include Sanitized Traces in Exports",
        data_type="bool",
        default=False,
        persistence="sqlite",
        description="Include redacted diagnostic details in exported JSON bundles (opt-in).",
    ),
}


def _coerce_bool(raw: Any, key: str) -> Tuple[Optional[bool], Optional[Dict[str, str]]]:
    if isinstance(raw, bool):
        return raw, None
    if isinstance(raw, int) and raw in (0, 1):
        return bool(raw), None
    if isinstance(raw, str):
        s = raw.strip().lower()
        if s in ("true", "1", "yes", "on"):
            return True, None
        if s in ("false", "0", "no", "off"):
            return False, None
    return None, {"error": f"{key} must be a boolean (true or false)"}


def validate_setting_value(key: str, raw_value: Any) -> Tuple[Any, Optional[Dict[str, str]]]:
    """Centralized validation for a single setting key against SETTING_SPECS."""
    if key in FORBIDDEN_CREDENTIAL_AND_ENV_KEYS:
        return None, {"error": f"Setting '{key}' is protected and cannot be modified via settings API."}

    spec = SETTING_SPECS.get(key)
    if spec is None:
        return None, {"error": f"Unknown setting key: {key}"}

    if spec.sensitive or spec.persistence in ("env_readonly", "runtime_status", "registry"):
        return None, {"error": f"Setting '{key}' is read-only and cannot be modified here."}

    if key == "max_uploads_per_day":
        return planner_service.validate_daily_cap_value(raw_value)

    if spec.data_type == "bool":
        return _coerce_bool(raw_value, key)

    if spec.data_type == "int":
        if isinstance(raw_value, bool):
            return None, {"error": f"{key} must be an integer"}
        try:
            val = int(raw_value)
        except (TypeError, ValueError):
            return None, {"error": f"{key} must be an integer"}
        if spec.min_val is not None and val < spec.min_val:
            return None, {"error": f"{key} must be >= {spec.min_val}"}
        if spec.max_val is not None and val > spec.max_val:
            return None, {"error": f"{key} must be <= {spec.max_val}"}
        return val, None

    if spec.data_type == "enum":
        s = str(raw_value).strip()
        allowed = spec.allowed_values or ()
        # Preserve case for diagnostics_log_level, normalize lowercase for others
        if key == "diagnostics_log_level":
            s_norm = s.upper()
        else:
            s_norm = s.lower()
        if s_norm not in allowed:
            if key == "default_visibility":
                return None, {"error": "visibility must be private, unlisted, or public"}
            return None, {"error": f"{key} must be one of: {', '.join(allowed)}"}
        return s_norm, None

    if spec.data_type == "str":
        s = str(raw_value if raw_value is not None else "").strip()
        if key == "default_category":
            if not s.isdigit():
                return None, {"error": "default_category must be numeric"}
            cat_num = int(s)
            if cat_num < 1 or cat_num > 999:
                return None, {"error": "default_category must be between 1 and 999"}
            return str(cat_num), None
        max_len = spec.max_val or 300
        return activity_service.sanitize_text(s, max_len=max_len), None

    if spec.data_type == "list_str":
        if isinstance(raw_value, str):
            items = [x.strip() for x in raw_value.split(",") if x.strip()]
        elif isinstance(raw_value, list):
            items = [str(x).strip() for x in raw_value if str(x).strip()]
        else:
            return None, {"error": f"{key} must be a list of supported model names"}
        allowed = set(spec.allowed_values or ())
        seen = set()
        deduped: List[str] = []
        for m in items:
            if allowed and m not in allowed:
                return None, {"error": f"Unsupported model '{m}' in {key}"}
            if m in seen:
                return None, {"error": f"Duplicate model '{m}' in {key}"}
            seen.add(m)
            deduped.append(m)
        return deduped, None

    return None, {"error": f"Unsupported setting type for '{key}'"}


def _parse_stored_value(spec: SettingSpec, raw_str: Optional[str]) -> Any:
    if raw_str is None:
        return spec.default
    if spec.data_type == "bool":
        return str(raw_str).strip().lower() in ("true", "1", "yes", "on")
    if spec.data_type == "int":
        try:
            return int(raw_str)
        except (TypeError, ValueError):
            return spec.default
    if spec.data_type == "enum":
        s = str(raw_str).strip()
        norm = s.upper() if spec.key == "diagnostics_log_level" else s.lower()
        return norm if (spec.allowed_values and norm in spec.allowed_values) else spec.default
    if spec.data_type == "str":
        return str(raw_str)
    if spec.data_type == "list_str":
        try:
            parsed = json.loads(raw_str)
            if isinstance(parsed, list):
                allowed = set(spec.allowed_values or ())
                return [str(x) for x in parsed if not allowed or str(x) in allowed]
        except Exception:
            pass
        return list(spec.default)
    return spec.default


def get_performance_profile(mode: str) -> Dict[str, Any]:
    """Returns concrete, safe runtime parameters for a performance mode without compromising integrity."""
    m = (mode or "balanced").strip().lower()
    if m == "low_resource":
        return {
            "mode": "low_resource",
            "idle_poll_interval_ms": 12000,
            "poll_interval_ms": 3000,
            "history_page_size": 25,
            "reduced_motion": True,
            "thumb_concurrency": 1,
        }
    if m == "high_responsiveness":
        return {
            "mode": "high_responsiveness",
            "idle_poll_interval_ms": 8000,
            "poll_interval_ms": 1500,
            "history_page_size": 50,
            "reduced_motion": False,
            "thumb_concurrency": 2,
        }
    return {
        "mode": "balanced",
        "idle_poll_interval_ms": 10000,
        "poll_interval_ms": 1500,
        "history_page_size": 50,
        "reduced_motion": False,
        "thumb_concurrency": 2,
    }


def get_gemini_credential_dir() -> Path:
    """Returns the credential storage directory, delegating to youtube_auth.get_credentials_dir() for single-source isolation."""
    import youtube_auth
    return youtube_auth.get_credentials_dir()


def _get_gemini_dpapi_path() -> Path:
    return get_gemini_credential_dir() / "gemini_key.dpapi"


def _get_gemini_disabled_marker_path() -> Path:
    return get_gemini_credential_dir() / "gemini_key.disabled"


def _resolve_gemini_state() -> Tuple[str, Dict[str, Any]]:
    """
    Single shared resolution and status helper for Gemini API credentials.
    - Respects explicit local removal marker across restarts even if env/.env has a fallback key.
    - Fails closed on unreadable DPAPI state without falling back to env/.env.
    """
    disabled_p = _get_gemini_disabled_marker_path()
    if disabled_p.is_file():
        return "", {
            "configured": False,
            "valid_format": False,
            "status": "removed",
            "source": "none",
            "disabled_by_user": True,
            "storage_label": "Removed locally (AI paused; revoke key in Google AI Studio if needed)",
            "recovery_guidance": "Save a Gemini API key in Settings -> Connections to resume AI preparation. Local removal pauses DexPort AI; provider revocation requires deleting the key in Google AI Studio.",
        }

    dpapi_p = _get_gemini_dpapi_path()
    if dpapi_p.is_file():
        try:
            key = _dpapi_unprotect(dpapi_p.read_bytes()).decode("utf-8").strip()
            ok, err = _validate_gemini_key_format(key)
            if not ok:
                return "", {
                    "configured": True,
                    "valid_format": False,
                    "status": "invalid",
                    "source": "dpapi",
                    "storage_label": "Windows DPAPI (invalid key format)",
                    "recovery_guidance": err or "Remove and re-save a valid Gemini API key in Settings -> Connections.",
                }
            return key, {
                "configured": True,
                "valid_format": True,
                "status": "configured",
                "source": "dpapi",
                "storage_label": "Windows DPAPI (user-protected local storage)",
            }
        except Exception:
            # Fail closed: do NOT fall back to env or .env when DPAPI file exists but cannot be decrypted
            return "", {
                "configured": False,
                "valid_format": False,
                "status": "dpapi_error",
                "source": "dpapi",
                "dpapi_unreadable": True,
                "storage_label": "Windows DPAPI (unreadable on current user/session)",
                "recovery_guidance": "Stored Gemini credential could not be decrypted by this Windows user session. Remove the unreadable credential and re-save your Gemini API key in Settings -> Connections.",
            }

    if os.environ.get("SHORTSUPLOADER_STRICT_ISOLATION") != "1":
        env_key = os.environ.get("GEMINI_API_KEY", "").strip()
        if env_key:
            ok, err = _validate_gemini_key_format(env_key)
            return (env_key if ok else ""), {
                "configured": True,
                "valid_format": ok,
                "status": "configured" if ok else "invalid",
                "source": "env",
                "storage_label": "Process environment variable (GEMINI_API_KEY)",
                **({"recovery_guidance": err} if not ok and err else {}),
            }

    dotenv_key = _read_dotenv_gemini_key()
    if dotenv_key:
        ok, err = _validate_gemini_key_format(dotenv_key)
        return (dotenv_key if ok else ""), {
            "configured": True,
            "valid_format": ok,
            "status": "configured" if ok else "invalid",
            "source": "dotenv",
            "storage_label": "Local .env file (GEMINI_API_KEY)",
            **({"recovery_guidance": err} if not ok and err else {}),
        }

    return "", {
        "configured": False,
        "valid_format": False,
        "status": "missing",
        "source": "none",
        "storage_label": "Not configured",
    }


def _dpapi_protect(raw_bytes: bytes) -> bytes:
    """Encrypts bytes using Windows DPAPI (CryptProtectData) for the current Windows user."""
    if sys.platform != "win32":
        raise OSError("Windows DPAPI is only available on Windows.")
    import ctypes
    from ctypes import wintypes

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_byte))]

    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    in_buf = (ctypes.c_byte * len(raw_bytes))(*raw_bytes)
    in_blob = DATA_BLOB(len(raw_bytes), in_buf)
    out_blob = DATA_BLOB()
    # CRYPTPROTECT_UI_FORBIDDEN = 0x01
    if not crypt32.CryptProtectData(ctypes.byref(in_blob), "DexPortGeminiKey", None, None, None, 0x01, ctypes.byref(out_blob)):
        raise OSError(ctypes.get_last_error() or kernel32.GetLastError(), "CryptProtectData failed")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        if out_blob.pbData:
            kernel32.LocalFree(out_blob.pbData)


def _dpapi_unprotect(enc_bytes: bytes) -> bytes:
    """Decrypts bytes protected with Windows DPAPI (CryptUnprotectData)."""
    if sys.platform != "win32":
        raise OSError("Windows DPAPI is only available on Windows.")
    import ctypes
    from ctypes import wintypes

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_byte))]

    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    in_buf = (ctypes.c_byte * len(enc_bytes))(*enc_bytes)
    in_blob = DATA_BLOB(len(enc_bytes), in_buf)
    out_blob = DATA_BLOB()
    if not crypt32.CryptUnprotectData(ctypes.byref(in_blob), None, None, None, None, 0x01, ctypes.byref(out_blob)):
        raise OSError(ctypes.get_last_error() or kernel32.GetLastError(), "CryptUnprotectData failed")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        if out_blob.pbData:
            kernel32.LocalFree(out_blob.pbData)


def _validate_gemini_key_format(api_key: str) -> Tuple[bool, Optional[str]]:
    val = str(api_key or "").strip()
    if not val:
        return False, "Gemini API key cannot be empty."
    if any(ch.isspace() for ch in val) or any(ord(ch) < 32 for ch in val):
        return False, "Gemini API key must not contain whitespace or control characters."
    if len(val) < 10 or len(val) > 512:
        return False, "Gemini API key length is invalid."
    return True, None


def _read_dotenv_gemini_key() -> str:
    if os.environ.get("SHORTSUPLOADER_ISOLATED_TEST") == "1" and not os.environ.get("SHORTSUPLOADER_DOTENV_PATH"):
        return ""
    env_p = Path(os.environ.get("SHORTSUPLOADER_DOTENV_PATH") or (Path(__file__).resolve().parent / ".env"))
    if not env_p.is_file():
        return ""
    try:
        from dotenv import dotenv_values
        vals = dotenv_values(env_p)
        return str(vals.get("GEMINI_API_KEY") or "").strip()
    except Exception:
        try:
            for line in env_p.read_text(encoding="utf-8", errors="ignore").splitlines():
                s = line.strip()
                if s.startswith("GEMINI_API_KEY="):
                    return s.split("=", 1)[1].strip().strip('"').strip("'")
        except Exception:
            pass
    return ""


def _remove_dotenv_gemini_key(env_path: Optional[Path] = None) -> bool:
    """Removes GEMINI_API_KEY from .env while preserving all unrelated entries, comments, and formatting."""
    env_p = env_path or Path(os.environ.get("SHORTSUPLOADER_DOTENV_PATH") or (Path(__file__).resolve().parent / ".env"))
    if not env_p.is_file():
        return False
    lines = env_p.read_text(encoding="utf-8", errors="ignore").splitlines(keepends=True)
    kept = [ln for ln in lines if not ln.lstrip().startswith("GEMINI_API_KEY=")]
    if len(kept) == len(lines):
        return False
    tmp_p = env_p.with_suffix(".env.tmp")
    tmp_p.write_text("".join(kept), encoding="utf-8")
    tmp_p.replace(env_p)
    return True


def resolve_gemini_api_key() -> str:
    """
    Resolves the active Gemini API key using the shared fail-closed status resolver.
    """
    key, _ = _resolve_gemini_state()
    return key


def get_gemini_key_status() -> Dict[str, Any]:
    """Returns non-secret Gemini API key configuration status and storage metadata."""
    _, status = _resolve_gemini_state()
    return status


def save_gemini_api_key(api_key: str) -> Tuple[bool, Dict[str, Any], Optional[str]]:
    """Validates and stores the Gemini API key in Windows DPAPI storage (never SQLite or logs)."""
    clean_key = str(api_key or "").strip()
    ok, err = _validate_gemini_key_format(clean_key)
    if not ok:
        return False, get_gemini_key_status(), err
    cred_dir = get_gemini_credential_dir()
    cred_dir.mkdir(parents=True, exist_ok=True)
    disabled_p = _get_gemini_disabled_marker_path()
    if disabled_p.is_file():
        try:
            disabled_p.unlink()
        except OSError:
            pass
    dpapi_p = _get_gemini_dpapi_path()
    tmp_p = dpapi_p.with_suffix(".dpapi.tmp")
    try:
        protected = _dpapi_protect(clean_key.encode("utf-8"))
        tmp_p.write_bytes(protected)
        tmp_p.replace(dpapi_p)
    except Exception as exc:
        try:
            if tmp_p.exists():
                tmp_p.unlink()
        except OSError:
            pass
        return False, get_gemini_key_status(), f"Failed to store protected Gemini credential: {exc}"
    return True, get_gemini_key_status(), None


def remove_gemini_api_key(*, clear_dotenv: bool = False) -> Dict[str, Any]:
    """
    Removes the DPAPI-protected Gemini credential and persists a local AI-disabled marker so
    provider calls remain stopped across restarts even if env/.env has another key.
    Never edits unrelated environment or .env entries.
    """
    cred_dir = get_gemini_credential_dir()
    cred_dir.mkdir(parents=True, exist_ok=True)
    dpapi_p = _get_gemini_dpapi_path()
    if dpapi_p.is_file():
        dpapi_p.unlink()
    if clear_dotenv:
        _remove_dotenv_gemini_key()
    disabled_p = _get_gemini_disabled_marker_path()
    disabled_p.write_text("removed_by_user\n", encoding="utf-8")
    return get_gemini_key_status()


def _is_gemini_key_configured() -> bool:
    """Non-secret check for GEMINI_API_KEY in DPAPI storage, os.environ, or local .env file."""
    return bool(get_gemini_key_status().get("configured"))


def apply_diagnostics_log_level(level_name: str) -> None:
    """Applies persisted diagnostics_log_level to the ShortsUploader logger safely."""
    import logging
    lvl_map = {
        "DEBUG": logging.DEBUG,
        "INFO": logging.INFO,
        "WARNING": logging.WARNING,
        "ERROR": logging.ERROR,
    }
    lvl = lvl_map.get(str(level_name or "INFO").strip().upper(), logging.INFO)
    try:
        app_logger = logging.getLogger("ShortsUploader")
        app_logger.setLevel(lvl)
        for h in app_logger.handlers:
            h.setLevel(lvl)
    except Exception:
        pass


def get_all_settings(db_path: Optional[Path] = None, include_schema: bool = False) -> Dict[str, Any]:
    """
    Returns merged configuration settings in a single SQLite read.
    Sensitive values (API keys, OAuth tokens, client secrets) are never exposed.
    """
    raw_map = database.get_settings_batch(db_path=db_path)
    out: Dict[str, Any] = {}

    for key, spec in SETTING_SPECS.items():
        if spec.persistence == "sqlite":
            out[key] = _parse_stored_value(spec, raw_map.get(key))
        elif key == "gemini_api_key_configured":
            out[key] = _is_gemini_key_configured()
        elif key == "youtube_oauth_configured":
            try:
                import youtube_auth
                oa = youtube_auth.get_oauth_status(verify_refresh=False)
                out[key] = bool(oa.get("authorized"))
                out["youtube_auth_state"] = oa.get("auth_state")
                out["youtube_client_configured"] = bool(oa.get("configured"))
                out["youtube_stored_credentials"] = bool(oa.get("stored_credentials"))
            except Exception:
                out[key] = False
                out["youtube_auth_state"] = "not_configured"
                out["youtube_client_configured"] = False
                out["youtube_stored_credentials"] = False
        elif spec.persistence == "registry":
            try:
                out[key] = bool(get_windows_startup_status().get("enabled", False))
            except Exception:
                out[key] = bool(spec.default)

    if is_forced_staging_dry_run():
        out["dry_run"] = True
    out["performance_profile"] = get_performance_profile(str(out.get("performance_mode", "balanced")))
    out["gemini_key_status"] = get_gemini_key_status()
    out["schema_version"] = int(raw_map.get("config_schema_version", CONFIG_SCHEMA_VERSION) or CONFIG_SCHEMA_VERSION)
    if include_schema:
        out["schema"] = get_schema_manifest()
    return out


def update_settings_validated(
    payload: Dict[str, Any],
    db_path: Optional[Path] = None,
) -> Tuple[bool, Optional[Dict[str, Any]], Optional[Dict[str, str]]]:
    """
    Validates every key in payload atomically before writing to SQLite.
    If any key is invalid or protected, nothing is persisted.
    """
    if not isinstance(payload, dict):
        return False, None, {"error": "Settings payload must be a JSON object."}

    # Prevent primary_model from also appearing in fallback_models within the same update
    eff_primary = payload.get("primary_model") or get_all_settings(db_path=db_path).get("primary_model", DEFAULT_PRIMARY_MODEL)
    to_store: Dict[str, str] = {}
    for key, raw_val in payload.items():
        typed_val, err = validate_setting_value(key, raw_val)
        if err:
            return False, None, err
        if key == "dry_run" and typed_val is False and is_forced_staging_dry_run():
            return False, None, {"dry_run": "Cannot disable dry_run while SHORTSUPLOADER_DRY_RUN=1 is active in isolated staging."}
        if key == "fallback_models" and eff_primary in typed_val:
            return False, None, {"error": f"Primary model '{eff_primary}' cannot also be in fallback_models."}
        if isinstance(typed_val, bool):
            to_store[key] = "true" if typed_val else "false"
        elif isinstance(typed_val, list):
            to_store[key] = json.dumps(typed_val)
        else:
            to_store[key] = str(typed_val)

    if "primary_model" in to_store and "fallback_models" not in payload:
        cur_fb = get_all_settings(db_path=db_path).get("fallback_models") or []
        if isinstance(cur_fb, list) and eff_primary in cur_fb:
            to_store["fallback_models"] = json.dumps([m for m in cur_fb if m != eff_primary])

    if to_store:
        database.set_settings_batch(to_store, db_path=db_path)
        if "diagnostics_log_level" in to_store:
            apply_diagnostics_log_level(to_store["diagnostics_log_level"])
        try:
            keys_sorted = sorted(to_store.keys())
            if keys_sorted == ["interface_zoom_pct"]:
                z_val = to_store["interface_zoom_pct"]
                activity_service.record_event(
                    category="system",
                    severity="info",
                    title="Interface zoom updated",
                    description=f"Interface zoom changed to {z_val}%.",
                    outcome="success",
                    details={"updated_keys": keys_sorted, "interface_zoom_pct": z_val},
                    db_path=db_path,
                )
            else:
                labels = [SETTING_SPECS[k].label if k in SETTING_SPECS else k for k in keys_sorted]
                n_s = len(keys_sorted)
                noun = "setting" if n_s == 1 else "settings"
                activity_service.record_event(
                    category="system",
                    severity="info",
                    title="Updated application settings",
                    description=f"Saved {n_s} {noun}: {', '.join(labels)}.",
                    outcome="success",
                    details={"updated_keys": keys_sorted},
                    db_path=db_path,
                )
        except Exception:
            pass

    return True, get_all_settings(db_path=db_path), None


def get_effective_gemini_models(db_path: Optional[Path] = None) -> Tuple[str, List[str]]:
    """Returns (primary_model, ordered_models_to_try) honoring persisted primary & fallback preferences."""
    cfg = get_all_settings(db_path=db_path)
    primary = str(cfg.get("primary_model") or DEFAULT_PRIMARY_MODEL)
    raw_fb = cfg.get("fallback_models")
    fb_list = list(raw_fb) if isinstance(raw_fb, list) else list(DEFAULT_FALLBACK_MODELS)
    fallbacks = [m for m in fb_list if m != primary]
    return primary, [primary] + fallbacks


def get_effective_metadata_prefs(db_path: Optional[Path] = None) -> Dict[str, Any]:
    """Returns persisted AI cooldown and metadata fallback preferences."""
    cfg = get_all_settings(db_path=db_path)
    return {
        "ai_cooldown_seconds": int(cfg.get("ai_cooldown_seconds", 2)),
        "metadata_default_language": str(cfg.get("metadata_default_language", "en")),
        "metadata_default_hashtags": str(cfg.get("metadata_default_hashtags", "#Shorts #Gaming")),
        "ai_auto_generate_on_scan": bool(cfg.get("ai_auto_generate_on_scan", False)),
    }


def reset_category_settings(
    category: str,
    db_path: Optional[Path] = None,
) -> Tuple[bool, Optional[Dict[str, Any]], Optional[Dict[str, str]]]:
    """Resets all resettable SQLite-backed settings in the given category to their defaults."""
    cat = (category or "").strip().lower()
    if cat not in _CATEGORY_IDS:
        return False, None, {"error": f"Unknown settings category: {category}"}

    defaults_to_write: Dict[str, str] = {}
    reset_keys: List[str] = []
    for key, spec in SETTING_SPECS.items():
        if spec.category == cat and spec.persistence == "sqlite" and spec.resettable:
            val = spec.default
            if isinstance(val, bool):
                defaults_to_write[key] = "true" if val else "false"
            elif isinstance(val, list):
                defaults_to_write[key] = json.dumps(val)
            else:
                defaults_to_write[key] = str(val)
            reset_keys.append(key)

    if defaults_to_write:
        database.set_settings_batch(defaults_to_write, db_path=db_path)
        activity_service.record_event(
            category="system",
            severity="info",
            title=f"Reset {cat} settings to defaults",
            description=f"Reset {len(reset_keys)} setting(s) in category '{cat}'.",
            outcome="success",
            details={"category": cat, "keys": reset_keys},
            db_path=db_path,
        )

    return True, get_all_settings(db_path=db_path), None


def export_settings_bundle(db_path: Optional[Path] = None) -> Dict[str, Any]:
    """
    Exports non-sensitive, portable SQLite settings for backup.
    Never includes API keys, OAuth tokens, client secrets, or env vars.
    """
    current = get_all_settings(db_path=db_path)
    portable: Dict[str, Any] = {}
    for key, spec in SETTING_SPECS.items():
        if spec.persistence == "sqlite" and spec.exportable and not spec.sensitive:
            portable[key] = current.get(key, spec.default)

    return {
        "schema_version": CONFIG_SCHEMA_VERSION,
        "exported_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "backup_notice": "Portable settings backups may include local folder paths. Credentials and OAuth tokens are never exported.",
        "settings": portable,
    }


def import_settings_bundle(
    bundle: Dict[str, Any],
    db_path: Optional[Path] = None,
) -> Tuple[bool, Optional[Dict[str, Any]], Optional[Dict[str, str]]]:
    """
    Validates and restores a portable settings backup.
    Rejects credential keys, arbitrary env vars, or invalid values atomically.
    """
    if not isinstance(bundle, dict):
        return False, None, {"error": "Invalid backup bundle format."}

    ver = bundle.get("schema_version")
    if isinstance(ver, bool) or not isinstance(ver, int) or ver < 1 or ver > CONFIG_SCHEMA_VERSION:
        return False, None, {"error": f"Unsupported settings schema_version: {ver}"}

    raw_settings = bundle.get("settings")
    if not isinstance(raw_settings, dict):
        return False, None, {"error": "Backup bundle missing 'settings' object."}

    # Fail-closed if bundle attempts to smuggle forbidden credential or env keys
    for key in raw_settings.keys():
        if key in FORBIDDEN_CREDENTIAL_AND_ENV_KEYS:
            return False, None, {"error": f"Import blocked: protected key '{key}' is not permitted in configuration backups."}
        spec = SETTING_SPECS.get(key)
        if spec is None or spec.sensitive or not spec.exportable or spec.persistence != "sqlite":
            return False, None, {"error": f"Import blocked: key '{key}' is not an importable setting."}

    ok, updated, err = update_settings_validated(raw_settings, db_path=db_path)
    if not ok:
        return False, None, err

    activity_service.record_event(
        category="system",
        severity="info",
        title="Imported settings configuration backup",
        description=f"Restored {len(raw_settings)} non-sensitive setting(s) from schema v{ver}.",
        outcome="success",
        details={"imported_keys": sorted(raw_settings.keys())},
        db_path=db_path,
    )
    return True, updated, None


def get_schema_manifest() -> Dict[str, Any]:
    """Returns the versioned Settings IA and schema definition."""
    return {
        "schema_version": CONFIG_SCHEMA_VERSION,
        "categories": list(SETTINGS_CATEGORIES),
        "settings": {k: v.to_schema_dict() for k, v in SETTING_SPECS.items()},
    }


def validate_authorized_path(target_path: Path, allowed_roots: List[Path]) -> bool:
    """Checks that target_path resolves strictly inside one of allowed_roots."""
    try:
        resolved = target_path.resolve()
    except OSError:
        return False
    for root in allowed_roots:
        try:
            root_resolved = root.resolve()
            if resolved == root_resolved or root_resolved in resolved.parents:
                return True
        except OSError:
            continue
    return False


def record_api_usage(
    provider: str,
    operation: str,
    model: Optional[str] = None,
    observed_requests: int = 1,
    estimated_units: int = 0,
    status: str = "ok",
    source_type: str = "locally_observed",
    db_path: Optional[Path] = None,
) -> None:
    """Records a real observed API call without fabricating historical data."""
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    conn = database.get_connection(db_path)
    try:
        with conn:
            conn.execute(
                """
                INSERT INTO api_usage_events (
                    created_at, provider, operation, model,
                    observed_requests, estimated_units, status, source_type
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    now_iso,
                    str(provider).strip().lower(),
                    str(operation).strip()[:80],
                    str(model).strip()[:80] if model else None,
                    max(0, int(observed_requests)),
                    max(0, int(estimated_units)),
                    str(status).strip().lower()[:32],
                    str(source_type).strip().lower()[:32],
                ),
            )
    finally:
        conn.close()


def get_api_usage_summary(hours: int = 24, db_path: Optional[Path] = None) -> Dict[str, Any]:
    """
    Returns locally observed and estimated API usage statistics.
    Never fabricates historical data; empty DB returns zero counts.
    """
    hrs = max(1, min(720, int(hours or 24)))
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=hrs)).strftime("%Y-%m-%dT%H:%M:%SZ")
    conn = database.get_connection(db_path)
    try:
        rows = conn.execute(
            """
            SELECT provider, operation, status, source_type,
                   COALESCE(SUM(observed_requests), 0) AS reqs,
                   COALESCE(SUM(estimated_units), 0) AS units
            FROM api_usage_events
            WHERE created_at >= ?
            GROUP BY provider, operation, status, source_type
            """,
            (cutoff,),
        ).fetchall()
        recent_rows = conn.execute(
            """
            SELECT created_at, provider, operation, model, observed_requests, estimated_units, status, source_type
            FROM api_usage_events
            WHERE created_at >= ?
              AND COALESCE(source_type, 'locally_observed') NOT IN ('mocked', 'dry_run')
            ORDER BY created_at DESC, id DESC
            LIMIT 15
            """,
            (cutoff,),
        ).fetchall()
    finally:
        conn.close()

    by_provider: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        prov = str(r["provider"])
        op = str(r["operation"] or "")
        st = str(r["status"] or "ok")
        src = str(r["source_type"] or "locally_observed")
        if src in ("mocked", "dry_run"):
            continue
        reqs = int(r["reqs"] or 0)
        units = int(r["units"] or 0)
        entry = by_provider.setdefault(
            prov,
            {
                "logical_operations": 0,
                "locally_observed_requests": 0,
                "retries_and_fallbacks": 0,
                "estimated_units": 0,
                "upload_calls": 0,
                "quota_bucket": "videos.insert (100/day default)" if prov == "youtube" else "Gemini tier rate limits",
            },
        )
        if op == "analyze_video_logical":
            entry["logical_operations"] += reqs
        else:
            entry["locally_observed_requests"] += reqs
            if prov == "youtube":
                entry["estimated_units"] += units
            if op == "videos.insert":
                entry["logical_operations"] += reqs
                entry["upload_calls"] += reqs
            if "retry" in op or "fallback" in op or st != "ok":
                entry["retries_and_fallbacks"] += reqs

    ist_offset = timedelta(hours=5, minutes=30)
    recent_events = []
    last_gemini_status = None
    for rr in recent_rows:
        raw_ts = str(rr["created_at"] or "")
        ist_ts = raw_ts
        try:
            dt_utc = datetime.strptime(raw_ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
            ist_ts = (dt_utc + ist_offset).strftime("%d %b · %H:%M:%S IST")
        except Exception:
            pass
        prov = str(rr["provider"] or "")
        st = str(rr["status"] or "ok")
        if prov == "gemini" and last_gemini_status is None:
            last_gemini_status = st
        recent_events.append(
            {
                "created_at": raw_ts,
                "timestamp_ist": ist_ts,
                "provider": prov,
                "operation": str(rr["operation"] or ""),
                "model": str(rr["model"] or ""),
                "observed_requests": int(rr["observed_requests"] or 0),
                "estimated_units": int(rr["estimated_units"] or 0),
                "status": st,
                "source_type": str(rr["source_type"] or "locally_observed"),
            }
        )

    yt_entry = by_provider.get("youtube") or {}
    return {
        "hours": hrs,
        "by_provider": by_provider,
        "youtube_upload_calls": int(yt_entry.get("upload_calls") or 0),
        "recent_events": recent_events,
        "last_gemini_status": last_gemini_status,
        "provider_confirmed_quota": None,
        "note": "Distinguishes logical operations from actual provider requests/retries and YouTube upload calls; excludes dry-run & mocked calls.",
    }


def get_windows_startup_status() -> Dict[str, Any]:
    """Reads Windows HKCU Run startup status (non-mutating; isolated in test mode)."""
    if os.environ.get("SHORTSUPLOADER_ISOLATED_TEST") == "1":
        return {"enabled": False, "supported": False, "isolated": True}
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run", 0, winreg.KEY_READ) as key:
            for name in ("DexPort", "ShortsUploader"):
                try:
                    winreg.QueryValueEx(key, name)
                    return {"enabled": True, "supported": True, "isolated": False}
                except FileNotFoundError:
                    continue
            return {"enabled": False, "supported": True, "isolated": False}
    except FileNotFoundError:
        return {"enabled": False, "supported": True, "isolated": False}
    except Exception:
        return {"enabled": False, "supported": False, "isolated": False}


def set_windows_startup_status(enable: bool) -> Tuple[bool, Dict[str, Any]]:
    """Toggles Windows HKCU Run startup entry (blocked in isolated test mode)."""
    if os.environ.get("SHORTSUPLOADER_ISOLATED_TEST") == "1":
        return False, {"error": "Windows startup registry modification is disabled in isolated test mode."}
    try:
        from desktop_app import set_launch_at_startup
        ok = bool(set_launch_at_startup(bool(enable)))
        if not ok:
            return False, {"error": "Failed to update Windows startup registry key."}
        return True, get_windows_startup_status()
    except Exception as exc:
        return False, {"error": activity_service.sanitize_text(str(exc), max_len=240)}


def get_system_resources_snapshot() -> Dict[str, Any]:
    """
    On-demand CPU and RAM snapshot for laptop-friendly diagnostics.
    Never runs background polling threads or timers.
    """
    import ctypes
    from ctypes import wintypes

    cpu_count = os.cpu_count() or 1
    total_ram_mb = 0.0
    avail_ram_mb = 0.0
    ram_used_pct = 0.0
    proc_rss_mb: Optional[float] = None

    try:
        class _MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [
                ("dwLength", wintypes.DWORD),
                ("dwMemoryLoad", wintypes.DWORD),
                ("ullTotalPhys", ctypes.c_uint64),
                ("ullAvailPhys", ctypes.c_uint64),
                ("ullTotalPageFile", ctypes.c_uint64),
                ("ullAvailPageFile", ctypes.c_uint64),
                ("ullTotalVirtual", ctypes.c_uint64),
                ("ullAvailVirtual", ctypes.c_uint64),
                ("sullAvailExtendedVirtual", ctypes.c_uint64),
            ]
        ms = _MEMORYSTATUSEX()
        ms.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(ms)):
            total_ram_mb = round(ms.ullTotalPhys / (1024 * 1024), 1)
            avail_ram_mb = round(ms.ullAvailPhys / (1024 * 1024), 1)
            ram_used_pct = float(ms.dwMemoryLoad)
    except Exception:
        pass

    try:
        class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD),
                ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]
        pmc = _PROCESS_MEMORY_COUNTERS()
        pmc.cb = ctypes.sizeof(_PROCESS_MEMORY_COUNTERS)
        kernel32 = ctypes.windll.kernel32
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        psapi = ctypes.windll.psapi
        psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESS_MEMORY_COUNTERS), wintypes.DWORD]
        psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
        h_proc = kernel32.GetCurrentProcess()
        if psapi.GetProcessMemoryInfo(h_proc, ctypes.byref(pmc), pmc.cb):
            proc_rss_mb = round(pmc.WorkingSetSize / (1024 * 1024), 1)
    except Exception:
        proc_rss_mb = None

    return {
        "captured_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "cpu_cores": cpu_count,
        "system_ram_total_mb": total_ram_mb,
        "system_ram_avail_mb": avail_ram_mb,
        "system_ram_used_pct": ram_used_pct,
        "app_rss_mb": proc_rss_mb,
        "sampled_available": proc_rss_mb is not None,
        "mode": "on_demand",
    }


def _dir_stats(path: Optional[Path]) -> Dict[str, Any]:
    if not path or not path.exists() or not path.is_dir():
        return {"path": str(path) if path else "", "exists": False, "files": 0, "size_mb": 0.0}
    total_bytes = 0
    file_count = 0
    try:
        for entry in path.rglob("*"):
            if entry.is_file():
                file_count += 1
                try:
                    total_bytes += entry.stat().st_size
                except OSError:
                    pass
    except OSError:
        pass
    return {
        "path": str(path),
        "exists": True,
        "files": file_count,
        "size_bytes": total_bytes,
        "size_mb": round(total_bytes / (1024 * 1024), 2),
    }


def get_storage_summary(
    directories: Dict[str, Path],
    cache_dir: Path,
    db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """On-demand storage summary for authorized directories, cache, and SQLite DB."""
    target_db = Path(db_path or database.DEFAULT_DB_PATH)
    db_size_mb = round(target_db.stat().st_size / (1024 * 1024), 2) if target_db.is_file() else 0.0
    dirs_out = {name: _dir_stats(p) for name, p in directories.items()}
    return {
        "captured_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "database": {"path": str(target_db), "size_mb": db_size_mb},
        "cache": _dir_stats(cache_dir),
        "directories": dirs_out,
    }


def clear_safe_cache(cache_dir: Path, allowed_roots: List[Path], db_path: Optional[Path] = None) -> Tuple[bool, Dict[str, Any]]:
    """
    Safely clears cached thumbnail/preview files strictly inside an explicitly authorized cache directory.
    Never touches uploads.db, credentials, or media directories.
    """
    if not validate_authorized_path(cache_dir, allowed_roots):
        return False, {"error": "Cache cleanup blocked: target directory is outside authorized cache locations."}

    removed_files = 0
    freed_bytes = 0
    try:
        import thumbnail_service as _ts_mod
        active_keys = _ts_mod._get_active_lock_keys()
    except Exception:
        active_keys = set()
    if cache_dir.exists() and cache_dir.is_dir():
        for entry in list(cache_dir.iterdir()):
            if entry.is_file() and entry.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp", ".tmp", ".cache"):
                stem = entry.stem[:-6] if entry.stem.endswith("_frame") else entry.stem
                if stem in active_keys:
                    continue
                try:
                    sz = entry.stat().st_size
                    entry.unlink()
                    removed_files += 1
                    freed_bytes += sz
                except OSError:
                    pass
    try:
        import thumbnail_service as _ts_mod
        _ts_mod.enforce_thumbnail_cache_limit(cache_dir=cache_dir, force_scan=True)
    except Exception:
        pass

    freed_mb = round(freed_bytes / (1024 * 1024), 2)
    activity_service.record_event(
        category="system",
        severity="info",
        title="Cleared thumbnail cache",
        description=f"Removed {removed_files} cached file(s) ({freed_mb} MB freed).",
        outcome="success",
        details={"removed_files": removed_files, "freed_mb": freed_mb},
        db_path=db_path,
    )
    return True, {"removed_files": removed_files, "freed_mb": freed_mb}


MEDIA_FOLDER_KEYS = {
    "pending": "pending_folder",
    "uploaded": "uploaded_folder",
    "failed": "failed_folder",
    "rejected": "rejected_folder",
}


def _is_valid_windows_folder_path(raw_path: str) -> Tuple[bool, Optional[str], Optional[Path]]:
    s = str(raw_path or "").strip()
    if not s:
        return False, "Folder path cannot be empty.", None
    if any(ord(ch) < 32 for ch in s):
        return False, "Folder path contains invalid control characters.", None
    # Allow drive letter colon at index 1, reject other invalid Windows filename chars
    tail = s[2:] if (len(s) >= 2 and s[1] == ":") else s
    if any(ch in '<>"|?*' for ch in tail) or ":" in tail:
        return False, f"Invalid Windows path characters in '{s}'.", None
    p = Path(s)
    if not p.is_absolute():
        return False, f"Folder path must be absolute: '{s}'.", None
    # Check drive / root availability on Windows
    if sys.platform == "win32" and p.drive:
        drive_root = Path(p.drive + "\\")
        if not drive_root.exists():
            return False, f"Drive or root '{p.drive}' is unavailable.", None
    return True, None, p


def validate_media_folders_config(
    target_folders: Dict[str, str],
    *,
    current_folders: Optional[Dict[str, Path]] = None,
) -> Tuple[bool, Dict[str, Path], Optional[str]]:
    """
    Validates Pending/Uploaded/Failed/Rejected media folder paths for syntax, drive availability,
    read/write permissions, duplicates, nested/overlapping paths, and test isolation.
    """
    import test_isolation
    resolved: Dict[str, Path] = {}
    for cat in ("pending", "uploaded", "failed", "rejected"):
        raw = target_folders.get(cat)
        if raw is None or str(raw).strip() == "":
            if current_folders and cat in current_folders:
                resolved[cat] = Path(current_folders[cat])
                continue
            return False, {}, f"Missing path for '{cat}' media folder."
        ok, err, p = _is_valid_windows_folder_path(str(raw))
        if not ok or p is None:
            return False, {}, err
        if os.environ.get("SHORTSUPLOADER_ISOLATED_TEST") == "1" or os.environ.get("SHORTS_UPLOADER_ISOLATED") == "1":
            prod_root = os.path.normcase(os.path.abspath(r"D:\YouTube"))
            cand_norm = os.path.normcase(os.path.abspath(str(p)))
            if cand_norm == prod_root or cand_norm.startswith(prod_root + os.sep):
                if any(cand_norm.endswith(os.sep + sub) for sub in ("pending", "uploaded", "failed", "rejected")):
                    return False, {}, f"Isolated mode blocks targeting production media folder '{p}'."
        if p.exists() and not p.is_dir():
            return False, {}, f"Path '{p}' exists and is not a directory."
        try:
            p.mkdir(parents=True, exist_ok=True)
            probe = p / f".su_perm_probe_{os.getpid()}.tmp"
            probe.write_bytes(b"ok")
            probe.unlink()
        except Exception as exc:
            return False, {}, f"Directory '{p}' is not readable/writable: {exc}"
        resolved[cat] = p.resolve()

    # Check duplicates & nested/overlapping folders
    cats = list(resolved.keys())
    for i in range(len(cats)):
        for j in range(i + 1, len(cats)):
            c1, c2 = cats[i], cats[j]
            p1, p2 = resolved[c1], resolved[c2]
            n1 = os.path.normcase(str(p1))
            n2 = os.path.normcase(str(p2))
            if n1 == n2:
                return False, {}, f"Duplicate folder destination: '{c1}' and '{c2}' cannot share '{p1}'."
            if n1.startswith(n2 + os.sep) or n2.startswith(n1 + os.sep):
                return False, {}, f"Nested/overlapping media folders are not allowed ('{c1}': '{p1}' vs '{c2}': '{p2}')."
    return True, resolved, None


def preview_media_folder_migration(
    target_folders: Dict[str, str],
    current_folders: Dict[str, Path],
) -> Tuple[bool, Dict[str, Any], Optional[str]]:
    """Inspects changed media folders and computes migration impact without moving any files."""
    ok, resolved, err = validate_media_folders_config(target_folders, current_folders=current_folders)
    if not ok:
        return False, {}, err

    changed: List[Dict[str, Any]] = []
    total_files = 0
    total_bytes = 0
    total_collisions = 0
    any_cross_volume = False
    sufficient_space = True

    for cat in ("pending", "uploaded", "failed", "rejected"):
        cur_p = Path(current_folders[cat]).resolve()
        new_p = resolved[cat]
        if os.path.normcase(str(cur_p)) == os.path.normcase(str(new_p)):
            continue
        files = [f for f in cur_p.iterdir() if f.is_file() and not f.name.startswith(".")] if cur_p.is_dir() else []
        cat_bytes = sum(f.stat().st_size for f in files)
        collisions = sum(1 for f in files if (new_p / f.name).exists())
        cross_vol = os.path.normcase(cur_p.drive) != os.path.normcase(new_p.drive)
        if cross_vol:
            any_cross_volume = True
        try:
            free_bytes = shutil.disk_usage(str(new_p)).free
        except OSError:
            free_bytes = 0
        if cross_vol and free_bytes < (cat_bytes + 5 * 1024 * 1024):
            sufficient_space = False
        changed.append({
            "category": cat,
            "old_path": str(cur_p),
            "new_path": str(new_p),
            "file_count": len(files),
            "total_bytes": cat_bytes,
            "total_mb": round(cat_bytes / (1024 * 1024), 2),
            "collisions": collisions,
            "cross_volume": cross_vol,
            "free_mb": round(free_bytes / (1024 * 1024), 2),
        })
        total_files += len(files)
        total_bytes += cat_bytes
        total_collisions += collisions

    return True, {
        "changed_categories": changed,
        "total_files": total_files,
        "total_bytes": total_bytes,
        "total_mb": round(total_bytes / (1024 * 1024), 2),
        "collisions": total_collisions,
        "cross_volume": any_cross_volume,
        "sufficient_space": sufficient_space,
    }, None


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def apply_media_folders_and_migrate(
    target_folders: Dict[str, str],
    current_folders: Dict[str, Path],
    *,
    migrate: bool = False,
    confirm_migration: bool = False,
    db_path: Optional[Path] = None,
    pause_monitoring_cb: Optional[Any] = None,
    resume_monitoring_cb: Optional[Any] = None,
    scan_lock: Optional[threading.Lock] = None,
) -> Tuple[bool, Dict[str, Any], Optional[str]]:
    """
    Applies new media folder configuration and optionally migrates existing files safely:
    - Requires `confirm_migration=True` when `migrate=True`.
    - Pauses folder monitoring and acquires `scan_lock` during migration.
    - Copies to `.migrating_<hex>.part`, verifies SHA-256 before removing originals,
      resolves filename collisions without overwriting, and updates `queue`/`uploads` `file_path`.
    """
    ok, preview, err = preview_media_folder_migration(target_folders, current_folders)
    if not ok:
        return False, {}, err
    if migrate and not confirm_migration:
        return False, {}, "Explicit confirm_migration=true is required to migrate existing media files."
    if migrate and not preview.get("sufficient_space", True):
        return False, {}, "Insufficient free disk space on destination volume for safe migration."

    _, resolved, _ = validate_media_folders_config(target_folders, current_folders=current_folders)
    was_paused = False
    if pause_monitoring_cb:
        was_paused = bool(pause_monitoring_cb())

    migrated_files = 0
    failed_files: List[Dict[str, str]] = []
    path_updates: List[Tuple[str, str]] = []

    def _do_work() -> None:
        nonlocal migrated_files
        if migrate:
            for item in preview["changed_categories"]:
                old_p = Path(item["old_path"])
                new_p = Path(item["new_path"])
                if not old_p.is_dir():
                    continue
                for src in sorted(old_p.iterdir(), key=lambda p: p.name.lower()):
                    if not src.is_file() or src.name.startswith("."):
                        continue
                    dest = new_p / src.name
                    if dest.exists():
                        dest = new_p / f"{src.stem}_{os.getpid()}_{uuid.uuid4().hex[:6]}{src.suffix}"
                    tmp_part = new_p / f".migrating_{uuid.uuid4().hex[:8]}.part"
                    try:
                        src_hash = _sha256_file(src)
                        with open(src, "rb") as rf, open(tmp_part, "wb") as wf:
                            shutil.copyfileobj(rf, wf)
                        dst_hash = _sha256_file(tmp_part)
                        if dst_hash != src_hash:
                            raise IOError(f"Checksum mismatch after copy for '{src.name}'")
                        try:
                            os.link(str(tmp_part), str(dest))
                            tmp_part.unlink()
                        except OSError:
                            if sys.platform == "win32":
                                import ctypes
                                if not ctypes.windll.kernel32.MoveFileExW(str(tmp_part), str(dest), 0):
                                    raise OSError(f"MoveFileExW failed moving '{tmp_part}' to '{dest}'")
                            else:
                                fd = os.open(str(dest), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                                os.close(fd)
                                os.replace(str(tmp_part), str(dest))
                        staged_moves.append((src, dest))
                        migrated_files += 1
                    except Exception as exc:
                        try:
                            if tmp_part.exists():
                                tmp_part.unlink()
                        except OSError:
                            pass
                        failed_files.append({"file": str(src), "error": str(exc)})

        # Commit DB path updates AND folder configuration atomically BEFORE removing any originals
        to_save = {MEDIA_FOLDER_KEYS[cat]: str(resolved[cat]) for cat in ("pending", "uploaded", "failed", "rejected")}
        now_ist = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        conn = database.get_connection(db_path)
        try:
            with conn:
                for old_path, new_path in staged_moves:
                    conn.execute("UPDATE queue SET file_path = ? WHERE file_path = ?", (str(new_path), str(old_path)))
                    conn.execute("UPDATE uploads SET file_path = ? WHERE file_path = ?", (str(new_path), str(old_path)))
                for sk, sv in to_save.items():
                    conn.execute(
                        "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
                        (sk, sv),
                    )
            # Verify committed folder settings & destination files exist before unlinking originals
            for sk, sv in to_save.items():
                row = conn.execute("SELECT value FROM settings WHERE key = ?", (sk,)).fetchone()
                if not row or str(row[0]) != sv:
                    raise RuntimeError(f"Post-commit verification failed for setting '{sk}'.")
            for _src, dest in staged_moves:
                if not dest.is_file():
                    raise RuntimeError(f"Post-commit destination verification failed for '{dest}'.")
        except Exception as db_exc:
            # Roll back newly created destination copies; preserve all original files untouched
            for _src, dest in staged_moves:
                try:
                    if dest.exists():
                        dest.unlink()
                except OSError:
                    pass
            raise RuntimeError(f"Migration aborted during database commit (originals preserved): {db_exc}") from db_exc
        finally:
            conn.close()

        # Safe to remove verified originals now that DB + destinations are committed and verified
        for src, _dest in staged_moves:
            try:
                if src.exists():
                    src.unlink()
            except OSError as unlink_err:
                failed_files.append({"file": str(src), "error": f"Copied & committed, but source cleanup failed: {unlink_err}"})

    staged_moves: List[Tuple[Path, Path]] = []
    try:
        if scan_lock is not None:
            with scan_lock:
                _do_work()
        else:
            _do_work()
    except Exception as mig_err:
        return False, {
            "folders": {cat: str(current_folders[cat]) for cat in ("pending", "uploaded", "failed", "rejected")},
            "migrated_files": 0,
            "failed_files": failed_files,
            "partial_failure": True,
        }, str(mig_err)
    finally:
        if resume_monitoring_cb and was_paused:
            try:
                resume_monitoring_cb()
            except Exception:
                pass

    return True, {
        "folders": {cat: str(resolved[cat]) for cat in ("pending", "uploaded", "failed", "rejected")},
        "migrated_files": migrated_files,
        "failed_files": failed_files,
        "partial_failure": len(failed_files) > 0,
    }, None


def run_application_health_check(
    db_path: Optional[Path] = None,
    pending_dir: Optional[Path] = None,
    oauth_status: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """On-demand local health check (zero external API/network requests)."""
    checks: List[Dict[str, str]] = []

    # 1. SQLite check
    conn = None
    try:
        conn = database.get_connection(db_path)
        qc = conn.execute("PRAGMA quick_check").fetchone()
        ok_db = bool(qc and str(qc[0]).lower() == "ok")
        checks.append({
            "name": "Database Integrity",
            "status": "ok" if ok_db else "error",
            "detail": "SQLite quick_check passed" if ok_db else f"Unexpected check result: {qc}",
        })
    except Exception as exc:
        checks.append({"name": "Database Integrity", "status": "error", "detail": activity_service.sanitize_text(str(exc), 180)})
    finally:
        if conn is not None:
            conn.close()

    # 2. Pending media folder check
    if pending_dir and pending_dir.exists() and pending_dir.is_dir():
        checks.append({"name": "Pending Media Folder", "status": "ok", "detail": "Accessible"})
    else:
        checks.append({"name": "Pending Media Folder", "status": "warn", "detail": "Folder not found or not yet created"})

    # 3. Gemini API key presence
    has_gem = _is_gemini_key_configured()
    checks.append({
        "name": "Gemini API Configuration",
        "status": "ok" if has_gem else "warn",
        "detail": "Gemini API key configured." if has_gem else "Gemini API key hasn't been added.",
    })

    # 4. YouTube OAuth status (non-network)
    oa = oauth_status or {}
    if oa.get("authorized"):
        checks.append({"name": "YouTube OAuth 2.0", "status": "ok", "detail": "YouTube account connected and authorized."})
    elif oa.get("has_client_secret"):
        checks.append({"name": "YouTube OAuth 2.0", "status": "warn", "detail": "YouTube client secret is ready; sign in to authorize uploads."})
    else:
        checks.append({"name": "YouTube OAuth 2.0", "status": "warn", "detail": "YouTube account hasn't been connected yet."})

    mandatory_ok = all(c["status"] == "ok" for c in checks[:2])
    has_err = any(c["status"] == "error" for c in checks)
    has_warn = any(c["status"] == "warn" for c in checks)
    dry_run_active = False
    try:
        dry_run_active = os.environ.get("SHORTSUPLOADER_DRY_RUN", "").strip() == "1" or str(database.get_setting("dry_run", "true")).lower() == "true"
    except Exception:
        pass
    if has_err:
        overall = "error"
    elif mandatory_ok and dry_run_active and has_warn:
        overall = "ok"
    elif has_warn:
        overall = "warn"
    else:
        overall = "ok"

    now_utc = datetime.now(timezone.utc)
    now_ist = now_utc + timedelta(hours=5, minutes=30)
    return {
        "checked_at_utc": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "checked_at_ist": now_ist.strftime("%d %b %Y, %I:%M:%S %p IST"),
        "overall": overall,
        "simulation_mode": dry_run_active,
        "checks": checks,
    }
