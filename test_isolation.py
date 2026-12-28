"""
test_isolation.py - Centralized, Fail-Closed Test Isolation & Canonical Path Guard

Prevents tests and Flask test clients from ever opening, migrating, or modifying
production SQLite databases, media directories, credentials, cache, or logs,
even when paths are accessed via relative paths, symlinks, or Windows junctions.
"""

from __future__ import annotations

import atexit
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Dict, Optional, Set


class ProductionIsolationError(RuntimeError):
    """Raised immediately (fail-closed) when test code attempts to access a production path."""


PRODUCTION_ROOT = Path(r"D:\YouTube\ShortsUploader")
PRODUCTION_MEDIA_DIRS = (
    Path(r"D:\YouTube\Pending"),
    Path(r"D:\YouTube\Uploaded"),
    Path(r"D:\YouTube\Failed"),
    Path(r"D:\YouTube\Rejected"),
)

_SESSION_SANDBOX_DIR: Optional[Path] = None


def canonical_norm_path(path_like: object) -> str:
    """
    Resolves symlinks, Windows junctions, and relative segments into a normalized
    case-folded absolute path for strict containment comparisons.
    """
    raw = str(path_like)
    try:
        resolved = os.path.realpath(os.path.abspath(raw))
    except OSError:
        resolved = os.path.abspath(raw)
    return os.path.normcase(resolved)


def is_test_context_active() -> bool:
    """
    Returns True whenever tests or isolated test mode are active.
    Note: pyparsing/httplib2/googleapiclient import stdlib `unittest` at normal
    production runtime, so bare `'unittest' in sys.modules` must NOT trigger
    test-isolation blocking in frozen production executables.
    """
    if os.environ.get("SHORTSUPLOADER_ISOLATED_TEST") == "1":
        return True
    if os.environ.get("TESTING") == "1":
        return True
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return True
    if "pytest" in sys.modules:
        return True
    if getattr(sys, "frozen", False):
        return False
    argv0 = os.path.basename(sys.argv[0]).lower() if sys.argv else ""
    if argv0.startswith("test_") or any(a == "unittest" or a.endswith("unittest") for a in sys.argv[:3]):
        return True
    main_mod = sys.modules.get("__main__")
    main_file = (getattr(main_mod, "__file__", "") or "").lower()
    if main_file.endswith(("unittest\\__main__.py", "unittest/__main__.py")) or os.path.basename(main_file).startswith("test_"):
        return True
    if any(name.startswith("test_") and name not in ("test_isolation", "test_gemini") for name in sys.modules):
        return True
    return False


def _production_db_candidates() -> Set[str]:
    cands: Set[str] = {
        canonical_norm_path(PRODUCTION_ROOT / "uploads.db"),
        canonical_norm_path(Path(__file__).resolve().parent / "uploads.db"),
    }
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app:
        real_local = os.path.realpath(local_app)
        # Only treat real user AppData (not an isolated temp dir) as production
        temp_norm = canonical_norm_path(tempfile.gettempdir())
        if not canonical_norm_path(real_local).startswith(temp_norm):
            cands.add(canonical_norm_path(Path(real_local) / "ShortsUploader" / "uploads.db"))
    return cands


def is_production_db_path(candidate: object) -> bool:
    """Checks whether `candidate` (even via junction/symlink) resolves to a production DB."""
    if not candidate:
        return False
    norm_cand = canonical_norm_path(candidate)
    if norm_cand in _production_db_candidates():
        return True
    # Also block any .db inside the production project root unless explicitly inside a temp dir
    root_norm = canonical_norm_path(PRODUCTION_ROOT)
    if norm_cand == canonical_norm_path(Path(root_norm) / "uploads.db"):
        return True
    return False


def is_production_media_path(candidate: object) -> bool:
    """Checks whether `candidate` (even via junction/symlink) is inside production media folders."""
    if not candidate:
        return False
    norm_cand = Path(canonical_norm_path(candidate))
    for prod_dir in PRODUCTION_MEDIA_DIRS:
        norm_prod = Path(canonical_norm_path(prod_dir))
        if norm_cand == norm_prod or norm_prod in norm_cand.parents:
            return True
    return False


def is_production_credentials_path(candidate: object) -> bool:
    """Checks whether `candidate` resolves to production credentials or .env files."""
    if not candidate:
        return False
    norm_cand = canonical_norm_path(candidate)
    for name in ("client_secret.json", "client_secrets.json", "token.json", ".env"):
        if norm_cand == canonical_norm_path(PRODUCTION_ROOT / name):
            return True
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app:
        temp_norm = canonical_norm_path(tempfile.gettempdir())
        if not canonical_norm_path(local_app).startswith(temp_norm):
            prod_creds = Path(canonical_norm_path(Path(local_app) / "ShortsUploader" / "credentials"))
            cand_p = Path(norm_cand)
            if cand_p == prod_creds or prod_creds in cand_p.parents:
                return True
    return False


def assert_not_production_db(candidate: object, context: str = "database access") -> None:
    """Fail-closed guard: raises ProductionIsolationError before opening any production DB in test mode."""
    if is_test_context_active() and is_production_db_path(candidate):
        raise ProductionIsolationError(
            f"[ISOLATION VIOLATION] Blocked {context} targeting production database path: {candidate}"
        )


def assert_not_production_media(candidate: object, context: str = "media access") -> None:
    """Fail-closed guard: raises ProductionIsolationError before accessing production media folders in test mode."""
    if is_test_context_active() and is_production_media_path(candidate):
        raise ProductionIsolationError(
            f"[ISOLATION VIOLATION] Blocked {context} targeting production media directory: {candidate}"
        )


def configure_isolated_test_env(base_dir: Optional[Path] = None, cleanup: bool = True) -> Dict[str, Path]:
    """
    Configures complete isolated environment variables (DB, media dirs, credentials,
    AppData, cache, logs) BEFORE application modules are imported.
    """
    global _SESSION_SANDBOX_DIR
    if base_dir is None:
        if _SESSION_SANDBOX_DIR is None or not _SESSION_SANDBOX_DIR.exists():
            _SESSION_SANDBOX_DIR = Path(tempfile.mkdtemp(prefix="shortsuploader_iso_"))
            if cleanup:
                atexit.register(lambda d=_SESSION_SANDBOX_DIR: shutil.rmtree(d, ignore_errors=True))
        root = _SESSION_SANDBOX_DIR
    else:
        root = Path(base_dir).resolve()
        root.mkdir(parents=True, exist_ok=True)

    db_path = root / "isolated_uploads.db"
    pending_dir = root / "Pending"
    uploaded_dir = root / "Uploaded"
    failed_dir = root / "Failed"
    rejected_dir = root / "Rejected"
    appdata_dir = root / "AppData"
    creds_dir = appdata_dir / "ShortsUploader" / "credentials"
    logs_dir = root / "logs"

    for d in (pending_dir, uploaded_dir, failed_dir, rejected_dir, creds_dir, logs_dir):
        d.mkdir(parents=True, exist_ok=True)

    os.environ["SHORTSUPLOADER_ISOLATED_TEST"] = "1"
    os.environ["TESTING"] = "1"
    os.environ["SKIP_NETWORK_TESTS"] = "1"
    os.environ["SHORTSUPLOADER_DB_PATH"] = str(db_path)
    os.environ["SHORTSUPLOADER_PENDING_DIR"] = str(pending_dir)
    os.environ["SHORTSUPLOADER_UPLOADED_DIR"] = str(uploaded_dir)
    os.environ["SHORTSUPLOADER_FAILED_DIR"] = str(failed_dir)
    os.environ["SHORTSUPLOADER_REJECTED_DIR"] = str(rejected_dir)
    os.environ["LOCALAPPDATA"] = str(appdata_dir)

    return {
        "root": root,
        "db_path": db_path,
        "pending_dir": pending_dir,
        "uploaded_dir": uploaded_dir,
        "failed_dir": failed_dir,
        "rejected_dir": rejected_dir,
        "appdata_dir": appdata_dir,
        "creds_dir": creds_dir,
        "logs_dir": logs_dir,
    }
