"""DexPort V1 Package 2 — Diagnostics Design A Service & Issue Registry.

Provides lightweight, manually initiated / event-driven system health checks
across 6 components (YouTube, Gemini API, Database, File System, Upload Engine,
Runtime), a stable deduplicated DXP-* issue registry, and sanitized diagnostic
report generation with strict secret redaction.

Never performs live YouTube or Gemini API requests or uploads.
"""

from __future__ import annotations

import os
import platform
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import activity_service
import database

SUPPORT_EMAIL = "dexport.support@gmail.com"
OFFICIAL_MOTTO = "Your content, on autopilot!"

# Stable documented diagnostic error-code registry
ERROR_CODE_REGISTRY: Dict[str, Dict[str, str]] = {
    "DXP-AUTH-001": {
        "component": "youtube",
        "severity": "warning",
        "title": "YouTube OAuth client not configured",
        "explanation": "Google OAuth client_secret.json has not been imported yet.",
        "resolution": "Open Settings → Connections or First-Run Setup to import your Desktop OAuth client configuration.",
    },
    "DXP-AUTH-002": {
        "component": "youtube",
        "severity": "warning",
        "title": "YouTube account not authorized",
        "explanation": "No valid local YouTube OAuth token is stored or authorization requires renewal.",
        "resolution": "Click Connect / Reconnect YouTube in Settings → Connections.",
    },
    "DXP-GEM-001": {
        "component": "gemini",
        "severity": "info",
        "title": "Gemini API key not configured",
        "explanation": "No protected Gemini API key is configured. Manual metadata entry still works.",
        "resolution": "Add your own Gemini API key in Settings → AI & Metadata to enable AI metadata generation.",
    },
    "DXP-DB-001": {
        "component": "database",
        "severity": "critical",
        "title": "Database accessibility or integrity issue",
        "explanation": "DexPort could not open or verify the local SQLite database cleanly.",
        "resolution": "Ensure no external program is locking uploads.db and restore from a verified backup if needed.",
    },
    "DXP-FS-001": {
        "component": "filesystem",
        "severity": "critical",
        "title": "Media folder missing or not writable",
        "explanation": "One or more configured media directories could not be created or written to.",
        "resolution": "Choose a writable folder inside your user profile in Settings → Storage & Data.",
    },
    "DXP-FS-002": {
        "component": "filesystem",
        "severity": "warning",
        "title": "Low disk space",
        "explanation": "Available free disk space on the media drive is below 1 GB.",
        "resolution": "Free disk space before importing large MP4 batches.",
    },
    "DXP-UPL-001": {
        "component": "upload_engine",
        "severity": "warning",
        "title": "Uncertain or failed uploads need attention",
        "explanation": "One or more upload records are marked failed or uncertain after an interruption.",
        "resolution": "Review failed/uncertain items in Upload Queue or Upload History before retrying.",
    },
    "DXP-DEP-001": {
        "component": "runtime",
        "severity": "critical",
        "title": "Required runtime dependency missing",
        "explanation": "A required Python or Windows runtime component could not be imported.",
        "resolution": "Repair or reinstall DexPort from the official Windows x64 package.",
    },
    "DXP-SYNC-001": {
        "component": "youtube",
        "severity": "warning",
        "title": "Recent synchronization issue",
        "explanation": "The last YouTube reconciliation recorded an error or incomplete state.",
        "resolution": "Retry Sync from Upload History or check network connectivity.",
    },
}

_CHECK_LOCK = threading.Lock()
_LAST_RESULT: Optional[Dict[str, Any]] = None
_ISSUE_REGISTRY: Dict[str, Dict[str, Any]] = {}


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _record_issue(code: str, *, detail: str = "", extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    meta = ERROR_CODE_REGISTRY.get(code, {
        "component": "runtime",
        "severity": "warning",
        "title": code,
        "explanation": "A diagnostic issue was detected.",
        "resolution": f"Contact {SUPPORT_EMAIL} with a sanitized diagnostic report.",
    })
    now = _utc_now()
    safe_detail = activity_service.sanitize_text(detail) if hasattr(activity_service, "sanitize_text") else str(detail)[:400]
    safe_extra = activity_service.sanitize_details(extra or {}) if hasattr(activity_service, "sanitize_details") else {}
    existing = _ISSUE_REGISTRY.get(code)
    if existing:
        existing["last_seen"] = now
        existing["occurrences"] = int(existing.get("occurrences", 1)) + 1
        existing["state"] = "active"
        if safe_detail:
            existing["detail"] = safe_detail
        if safe_extra:
            existing["technical_details"] = safe_extra
        return dict(existing)

    entry = {
        "code": code,
        "component": meta["component"],
        "severity": meta["severity"],
        "title": meta["title"],
        "explanation": meta["explanation"],
        "resolution": meta["resolution"],
        "detail": safe_detail,
        "technical_details": safe_extra,
        "state": "active",
        "occurrences": 1,
        "first_seen": now,
        "last_seen": now,
    }
    _ISSUE_REGISTRY[code] = entry
    return dict(entry)


def _resolve_issue_if_present(code: str) -> None:
    if code in _ISSUE_REGISTRY:
        _ISSUE_REGISTRY[code]["state"] = "resolved"
        _ISSUE_REGISTRY[code]["last_seen"] = _utc_now()


def run_health_check(
    *,
    db_path: Optional[Path] = None,
    media_root: Optional[Path] = None,
    check_remote: bool = False,
) -> Dict[str, Any]:
    """Executes all 6 lightweight local component health checks.

    Never makes live YouTube or Gemini API requests (check_remote is ignored
    unless a future explicit remote-probe endpoint is separately authorized).
    """
    global _LAST_RESULT
    if not _CHECK_LOCK.acquire(blocking=False):
        return {
            "ok": False,
            "already_in_progress": True,
            "error": "A health check is already running.",
        }

    t0 = time.perf_counter()
    active_issues: List[Dict[str, Any]] = []
    components: Dict[str, Dict[str, Any]] = {}
    try:
        # 1. YouTube (local config & token state only — zero live API calls)
        try:
            import youtube_auth
            creds_dir = youtube_auth.get_credentials_dir()
            secret_ok = (creds_dir / "client_secret.json").is_file()
            tok_dpapi = youtube_auth.get_protected_token_file().is_file()
            tok_legacy = youtube_auth.get_token_file().is_file()
            if not secret_ok:
                active_issues.append(_record_issue("DXP-AUTH-001"))
                components["youtube"] = {
                    "name": "YouTube",
                    "status": "warning",
                    "badge": "Setup needed",
                    "detail": "OAuth client_secret.json not configured locally.",
                }
            elif not (tok_dpapi or tok_legacy):
                _resolve_issue_if_present("DXP-AUTH-001")
                active_issues.append(_record_issue("DXP-AUTH-002"))
                components["youtube"] = {
                    "name": "YouTube",
                    "status": "warning",
                    "badge": "Not authorized",
                    "detail": "Client configured; sign in to authorize a channel.",
                }
            else:
                _resolve_issue_if_present("DXP-AUTH-001")
                _resolve_issue_if_present("DXP-AUTH-002")
                storage_note = "DPAPI protected" if tok_dpapi else "Legacy plaintext (migration pending approval)"
                components["youtube"] = {
                    "name": "YouTube",
                    "status": "ok",
                    "badge": "Configured",
                    "detail": f"Local token present ({storage_note}). Remote not probed.",
                }
        except Exception as exc:
            active_issues.append(_record_issue("DXP-AUTH-002", detail=str(exc)))
            components["youtube"] = {"name": "YouTube", "status": "warning", "badge": "Check error", "detail": str(exc)[:120]}

        # 2. Gemini API (local DPAPI/config state only — zero quota used)
        try:
            import settings_service
            gst = settings_service.get_gemini_key_status()
            if gst.get("configured"):
                _resolve_issue_if_present("DXP-GEM-001")
                src = gst.get("source") or "local"
                components["gemini"] = {
                    "name": "Gemini API",
                    "status": "ok",
                    "badge": "Configured",
                    "detail": f"API key configured ({src}). Not probed remotely.",
                }
            else:
                active_issues.append(_record_issue("DXP-GEM-001"))
                components["gemini"] = {
                    "name": "Gemini API",
                    "status": "warning",
                    "badge": "Not configured",
                    "detail": "Optional for manual workflows; add key to enable AI metadata.",
                }
        except Exception as exc:
            active_issues.append(_record_issue("DXP-GEM-001", detail=str(exc)))
            components["gemini"] = {"name": "Gemini API", "status": "warning", "badge": "Check error", "detail": str(exc)[:120]}

        # 3. Database (safe bounded quick_check — never repairs or mutates)
        try:
            conn = database.get_connection(db_path)
            try:
                qc = conn.execute("PRAGMA quick_check(1)").fetchone()[0]
                u_cnt = conn.execute("SELECT COUNT(*) FROM uploads").fetchone()[0]
                q_cnt = conn.execute("SELECT COUNT(*) FROM queue").fetchone()[0]
            finally:
                conn.close()
            if str(qc).lower() == "ok":
                _resolve_issue_if_present("DXP-DB-001")
                components["database"] = {
                    "name": "Database",
                    "status": "ok",
                    "badge": "Healthy",
                    "detail": f"Integrity OK · {q_cnt} queued, {u_cnt} history records.",
                }
            else:
                active_issues.append(_record_issue("DXP-DB-001", detail=f"quick_check={qc}"))
                components["database"] = {"name": "Database", "status": "error", "badge": "Issue", "detail": f"quick_check returned {qc}."}
        except Exception as exc:
            active_issues.append(_record_issue("DXP-DB-001", detail=str(exc)))
            components["database"] = {"name": "Database", "status": "error", "badge": "Error", "detail": str(exc)[:120]}

        # 4. File System (write-permission probe with guaranteed cleanup + free space check)
        try:
            probe_dir = Path(media_root) if media_root else Path(
                os.environ.get("SHORTSUPLOADER_PENDING_DIR") or (Path.home() / "Videos")
            )
            probe_dir.mkdir(parents=True, exist_ok=True)
            fd, tmp_p = tempfile.mkstemp(prefix=".dxp_hc_", dir=str(probe_dir))
            os.close(fd)
            os.unlink(tmp_p)
            usage = shutil.disk_usage(str(probe_dir))
            free_gb = round(usage.free / (1024 ** 3), 1)
            _resolve_issue_if_present("DXP-FS-001")
            if free_gb < 1.0:
                active_issues.append(_record_issue("DXP-FS-002", detail=f"free_gb={free_gb}"))
                components["filesystem"] = {
                    "name": "File System",
                    "status": "warning",
                    "badge": "Low space",
                    "detail": f"Writable · {free_gb} GB free (recommend >= 1 GB).",
                }
            else:
                _resolve_issue_if_present("DXP-FS-002")
                components["filesystem"] = {
                    "name": "File System",
                    "status": "ok",
                    "badge": "Healthy",
                    "detail": f"Writable · {free_gb} GB free.",
                }
        except Exception as exc:
            active_issues.append(_record_issue("DXP-FS-001", detail=str(exc)))
            components["filesystem"] = {"name": "File System", "status": "error", "badge": "Error", "detail": str(exc)[:120]}

        # 5. Upload Engine (ordinary pending/scheduled items are NOT bugs)
        try:
            conn = database.get_connection(db_path)
            try:
                failed_cnt = conn.execute("SELECT COUNT(*) FROM queue WHERE status = 'failed'").fetchone()[0]
                uncert_cnt = conn.execute("SELECT COUNT(*) FROM uploads WHERE status = 'uncertain'").fetchone()[0]
                sched_cnt = conn.execute("SELECT COUNT(*) FROM uploads WHERE status = 'scheduled'").fetchone()[0]
            finally:
                conn.close()
            if failed_cnt > 0 or uncert_cnt > 0:
                active_issues.append(_record_issue("DXP-UPL-001", detail=f"failed={failed_cnt}, uncertain={uncert_cnt}"))
                components["upload_engine"] = {
                    "name": "Upload Engine",
                    "status": "warning",
                    "badge": "Attention",
                    "detail": f"{failed_cnt} failed, {uncert_cnt} uncertain ({sched_cnt} scheduled).",
                }
            else:
                _resolve_issue_if_present("DXP-UPL-001")
                components["upload_engine"] = {
                    "name": "Upload Engine",
                    "status": "ok",
                    "badge": "Healthy",
                    "detail": f"Ready · {sched_cnt} scheduled (normal).",
                }
        except Exception as exc:
            active_issues.append(_record_issue("DXP-UPL-001", detail=str(exc)))
            components["upload_engine"] = {"name": "Upload Engine", "status": "error", "badge": "Error", "detail": str(exc)[:120]}

        # 6. Runtime (mandatory deps vs optional ffmpeg)
        missing_req: List[str] = []
        for mod in ("flask", "pydantic", "sqlite3"):
            try:
                __import__(mod)
            except Exception:
                missing_req.append(mod)
        ffmpeg_ok = bool(shutil.which("ffmpeg"))
        if missing_req:
            active_issues.append(_record_issue("DXP-DEP-001", detail=f"missing={missing_req}"))
            components["runtime"] = {
                "name": "Runtime",
                "status": "error",
                "badge": "Missing deps",
                "detail": f"Missing required: {', '.join(missing_req)}.",
            }
        else:
            _resolve_issue_if_present("DXP-DEP-001")
            ff_note = "ffmpeg found" if ffmpeg_ok else "ffmpeg optional/not installed"
            components["runtime"] = {
                "name": "Runtime",
                "status": "ok",
                "badge": "Healthy",
                "detail": f"Python {platform.python_version()} · {ff_note}.",
            }

        statuses = [c["status"] for c in components.values()]
        if "error" in statuses:
            overall = "critical_issue"
        elif "warning" in statuses:
            overall = "attention_required"
        else:
            overall = "healthy"

        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        result = {
            "ok": True,
            "overall": overall,
            "checked_at_utc": _utc_now(),
            "duration_ms": elapsed_ms,
            "components": components,
            "issues": active_issues,
            "active_issue_count": len(active_issues),
            "remote_probed": False,
            "note": "Local diagnostic checks completed. No live provider API requests were made.",
        }
        _LAST_RESULT = result
        return result
    finally:
        _CHECK_LOCK.release()


def get_last_health_check() -> Dict[str, Any]:
    if _LAST_RESULT is not None:
        return _LAST_RESULT
    return {
        "ok": True,
        "overall": "not_checked",
        "checked_at_utc": None,
        "duration_ms": 0,
        "components": {
            "youtube": {"name": "YouTube", "status": "not_checked", "badge": "Not checked", "detail": "Run Health Check to inspect local state."},
            "gemini": {"name": "Gemini API", "status": "not_checked", "badge": "Not checked", "detail": "Run Health Check to inspect key status."},
            "database": {"name": "Database", "status": "not_checked", "badge": "Not checked", "detail": "Run Health Check to inspect integrity."},
            "filesystem": {"name": "File System", "status": "not_checked", "badge": "Not checked", "detail": "Run Health Check to inspect permissions."},
            "upload_engine": {"name": "Upload Engine", "status": "not_checked", "badge": "Not checked", "detail": "Run Health Check to inspect queue state."},
            "runtime": {"name": "Runtime", "status": "not_checked", "badge": "Not checked", "detail": "Run Health Check to inspect dependencies."},
        },
        "issues": [],
        "active_issue_count": 0,
        "remote_probed": False,
    }


def build_sanitized_diagnostic_report(
    *,
    build_version: str = "dev",
    user_note: str = "",
) -> Dict[str, Any]:
    """Builds a strictly redacted diagnostic JSON payload for user preview & export."""
    import re as _re
    hc = get_last_health_check()
    safe_note = activity_service.sanitize_text(user_note) if hasattr(activity_service, "sanitize_text") else str(user_note)[:2000]
    # Extra PII & key redaction for user-shareable diagnostic bundles
    _email_re = _re.compile(r"(?i)\b[A-Z0-9._%+\-]+@[A-Z0-9.\-]+\.[A-Z]{2,}\b")
    _abs_path_re = _re.compile(r"(?i)[A-Z]:[\\/](?:Users|Documents|Videos|Downloads|Desktop)[\\/][^\s\"',;\}]+")
    _aiza_re = _re.compile(r"\bAIza[0-9A-Za-z\-_]{10,}\b")

    def _scrub_pii(obj: Any, _depth: int = 0) -> Any:
        if _depth > 8:
            return "[TRUNCATED]"
        if isinstance(obj, str):
            s = _email_re.sub(lambda m: m.group(0) if m.group(0).lower() == SUPPORT_EMAIL.lower() else "[REDACTED_EMAIL]", obj)
            s = _abs_path_re.sub("[REDACTED_PATH]", s)
            s = _aiza_re.sub("[REDACTED_API_KEY]", s)
            return s
        if isinstance(obj, dict):
            return {k: _scrub_pii(v, _depth + 1) for k, v in obj.items()}
        if isinstance(obj, (list, tuple)):
            return [_scrub_pii(i, _depth + 1) for i in obj]
        return obj

    raw_report = {
        "app_name": "DexPort",
        "motto": OFFICIAL_MOTTO,
        "support_email": SUPPORT_EMAIL,
        "build_version": build_version,
        "generated_at_utc": _utc_now(),
        "os": platform.platform(),
        "python_version": platform.python_version(),
        "health_summary": {
            "overall": hc.get("overall"),
            "checked_at_utc": hc.get("checked_at_utc"),
            "duration_ms": hc.get("duration_ms"),
            "components": hc.get("components"),
            "issues": hc.get("issues"),
        },
        "included_categories": [
            "Application version and build",
            "Windows version and platform metadata",
            "Application error codes",
            "Sanitized diagnostic summary",
            "Queue and scheduler health counts",
            "Dependency and local connectivity status",
        ],
        "excluded_categories": [
            "OAuth tokens and Gemini API keys",
            "Personal account details and emails",
            "Original video and audio files",
            "Private titles, descriptions, and metadata",
            "Unredacted personal file paths",
        ],
        "user_note": safe_note,
        "privacy_notice": "Redacted local diagnostic report. Nothing is transmitted automatically. Contains no OAuth tokens, API keys, video files, personal emails, or raw databases.",
    }
    sanitized = activity_service.sanitize_details(raw_report) if hasattr(activity_service, "sanitize_details") else raw_report
    return _scrub_pii(sanitized)


# Note: Qualified legal review must be completed before public distribution.
LEGAL_DOCS_DRAFT = False

_ALLOWED_DOCS: Dict[str, Tuple[str, str, bool]] = {
    "privacy": ("PRIVACY_POLICY_DRAFT.md", "Privacy Policy", LEGAL_DOCS_DRAFT),
    "terms": ("TERMS_AND_EULA_DRAFT.md", "Terms of Service & EULA", LEGAL_DOCS_DRAFT),
    "licenses": ("THIRD_PARTY_LICENSES.md", "Third-Party Software Licenses", False),
    "release_notes": ("RELEASE_NOTES_RC.md", "Release Notes (v0.12.8-rc11-r22)", False),
    "known_issues": ("KNOWN_ISSUES_PUBLIC.md", "Known Issues", False),
}


def _resolve_legal_docs_dir() -> Path:
    if getattr(sys, "frozen", False):
        base = Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
        p = base / "docs" / "legal"
        if p.is_dir():
            return p
    return Path(__file__).resolve().parent / "docs" / "legal"


def load_bundled_doc(doc_key: str) -> Optional[Dict[str, Any]]:
    """Loads an allowlisted bundled legal/support document safely (zero path traversal)."""
    key = str(doc_key or "").strip().lower()
    if key not in _ALLOWED_DOCS:
        return None
    filename, title, is_draft = _ALLOWED_DOCS[key]
    docs_root = _resolve_legal_docs_dir().resolve()
    target = (docs_root / filename).resolve()
    if target.parent != docs_root or not target.is_file():
        return None
    return {
        "ok": True,
        "key": key,
        "title": title,
        "is_draft": is_draft,
        "content": target.read_text(encoding="utf-8", errors="replace"),
    }


def check_for_updates(timeout_sec: float = 5.0) -> Dict[str, Any]:
    """Checks an explicitly configured authoritative release manifest URL.

    Never invents endpoints, never downloads/executes installers automatically,
    and returns an honest 'unavailable' state when DEXPORT_UPDATE_MANIFEST_URL is unset.
    """
    manifest_url = os.environ.get("DEXPORT_UPDATE_MANIFEST_URL", "").strip()
    if not manifest_url:
        return {
            "ok": True,
            "status": "unavailable",
            "message": "An authoritative public release endpoint has not been published yet. No network request was made.",
            "update_available": False,
        }
    if not manifest_url.startswith("https://"):
        return {
            "ok": False,
            "status": "invalid_endpoint",
            "message": "Update manifest URL must use HTTPS.",
            "update_available": False,
        }
    try:
        import json as _json
        import urllib.request as _ureq
        req = _ureq.Request(manifest_url, headers={"User-Agent": "DexPort-Desktop"})
        with _ureq.urlopen(req, timeout=timeout_sec) as resp:
            data = _json.loads(resp.read().decode("utf-8"))
        latest = str(data.get("latest_version") or "").strip()
        if not latest:
            raise ValueError("Manifest missing latest_version")
        return {
            "ok": True,
            "status": "checked",
            "latest_version": latest,
            "release_url": str(data.get("release_url") or ""),
            "update_available": False,
        }
    except Exception as exc:
        return {
            "ok": False,
            "status": "error",
            "message": f"Update check failed safely: {exc}",
            "update_available": False,
        }

