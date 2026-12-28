"""
youtube_auth.py - YouTube Data API v3 OAuth 2.0 Authentication

Handles Google OAuth 2.0 authentication using the local system browser,
requests minimum necessary scopes, securely stores and refreshes authorization tokens,
and verifies the authorized YouTube channel details.

Supports persistent configuration in %LOCALAPPDATA%\\ShortsUploader\\credentials
outside the PyInstaller bundle, safe discovery, seamless migration, and
credential status verification without leaking secret keys or tokens.
"""

from __future__ import annotations
import logging

import json
import os
import shutil
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, Optional, Tuple, Union


def _load_credentials_cls():
    from google.oauth2.credentials import Credentials
    return Credentials


def _load_refresh_error_cls():
    from google.auth.exceptions import RefreshError
    return RefreshError


def _load_auth_request_cls():
    from google.auth.transport.requests import Request
    return Request


def _load_installed_app_flow_cls():
    from google_auth_oauthlib.flow import InstalledAppFlow
    return InstalledAppFlow


def _load_youtube_discovery():
    import googleapiclient.discovery
    return googleapiclient.discovery


def _is_readonly_oauth_test_mode() -> bool:
    """Explicit opt-in isolated read-only OAuth testing mode (Phase 1).

    Requires ALL FOUR environment flags so it can never activate accidentally.
    """
    return (
        os.environ.get("SHORTSUPLOADER_ISOLATED_TEST") == "1"
        and os.environ.get("SHORTSUPLOADER_STRICT_ISOLATION") == "1"
        and os.environ.get("SHORTSUPLOADER_DRY_RUN") == "1"
        and os.environ.get("SHORTSUPLOADER_LIVE_OAUTH_READONLY_TEST") == "1"
    )


def _is_live_write_oauth_test_mode() -> bool:
    """Explicit opt-in isolated live-write OAuth testing mode (Phases 3-4).

    Disabled by default. Mutually exclusive with Phase 1 read-only mode.
    Requires strict isolation, DPAPI token mode, explicit opt-in flag, and
    an explicit expected test channel ID.
    """
    if os.environ.get("SHORTSUPLOADER_LIVE_OAUTH_READONLY_TEST") == "1":
        return False
    return (
        os.environ.get("SHORTSUPLOADER_ISOLATED_TEST") == "1"
        and os.environ.get("SHORTSUPLOADER_STRICT_ISOLATION") == "1"
        and os.environ.get("SHORTSUPLOADER_USE_DPAPI_TOKENS") == "1"
        and os.environ.get("SHORTSUPLOADER_LIVE_OAUTH_WRITE_TEST") == "1"
        and bool(os.environ.get("SHORTSUPLOADER_EXPECTED_TEST_CHANNEL_ID", "").strip())
    )


def _validate_test_client_secret_project(secret_path: Path, expected_project_id: str = "dexport-public-test") -> None:
    """Fail-closed check ensuring test OAuth modes only use the approved GCP test project."""
    try:
        parsed = json.loads(Path(secret_path).read_text(encoding="utf-8"))
        installed = parsed.get("installed") if isinstance(parsed, dict) else None
        project_id = (installed or {}).get("project_id", "")
    except Exception as exc:
        raise PermissionError(f"Could not validate test client_secret.json project_id: {exc}") from exc
    if project_id != expected_project_id:
        raise PermissionError(
            f"Isolated live-write test mode requires GCP project '{expected_project_id}', got '{project_id}'."
        )


def _verify_expected_test_channel(service: Any, expected_channel_id: str) -> Dict[str, Any]:
    """Confirms the authorized channel matches the expected test channel ID before write calls."""
    resp = service.channels().list(mine=True, part="snippet").execute()
    items = resp.get("items") or []
    if not items:
        raise PermissionError("No YouTube channel found for the authorized test account.")
    ch = items[0]
    actual_id = str(ch.get("id") or "").strip()
    if actual_id != expected_channel_id.strip():
        raise PermissionError(
            f"Channel isolation violation: expected test channel '{expected_channel_id}', got '{actual_id}'."
        )
    snippet = ch.get("snippet") or {}
    return {
        "channel_id": actual_id,
        "channel_title": snippet.get("title", ""),
        "custom_url": snippet.get("customUrl", ""),
    }


def _is_strict_dry_run_isolation() -> bool:
    return (
        os.environ.get("SHORTSUPLOADER_ISOLATED_TEST") == "1"
        and os.environ.get("SHORTSUPLOADER_DRY_RUN") == "1"
        and os.environ.get("SHORTSUPLOADER_STRICT_ISOLATION") == "1"
    )


def _effective_oauth_scopes() -> list:
    """Requests ONLY youtube.readonly in Phase 1 isolated read-only OAuth mode."""
    if _is_readonly_oauth_test_mode():
        return [YOUTUBE_READONLY_SCOPE]
    return list(SCOPES)


def _has_disallowed_write_scopes(creds: Any) -> bool:
    """Returns True if a token carries any scope beyond youtube.readonly."""
    granted = getattr(creds, "scopes", None) or []
    allowed = {YOUTUBE_READONLY_SCOPE}
    for s in granted:
        if str(s).strip() and str(s).strip() not in allowed:
            return True
    return False


class _LiveWriteInsertRequest:
    """Wraps videos().insert().execute() to record the newly created private test video ID."""

    def __init__(self, real_req: Any, parent: "_LiveWriteTestVideosResource"):
        self._real_req = real_req
        self._parent = parent

    def execute(self, *args, **kwargs):
        resp = self._real_req.execute(*args, **kwargs)
        vid = (resp or {}).get("id")
        if vid:
            self._parent.allowed_video_ids.add(str(vid).strip())
        self._parent.insert_count += 1
        self._parent._save_persistent_state()
        return resp

    def next_chunk(self, *args, **kwargs):
        status, resp = self._real_req.next_chunk(*args, **kwargs)
        if resp and isinstance(resp, dict) and resp.get("id"):
            self._parent.allowed_video_ids.add(str(resp["id"]).strip())
            self._parent.insert_count += 1
            self._parent._save_persistent_state()
        return status, resp

    def __getattr__(self, name: str):
        return getattr(self._real_req, name)


class _LiveWriteTestVideosResource:
    """Fail-closed proxy for isolated live-write tests (Phases 3-4).

    Allows ONLY:
    - videos().list(id=...) strictly for allowlisted/newly-inserted test video IDs
    - videos().insert(...) with privacyStatus=='private', NO publishAt, persistent max_inserts across restarts
    - videos().update(...) strictly on allowlisted/newly-inserted test video IDs, privacyStatus=='private', NO publishAt
    Blocks videos().delete() and all other write methods.
    """

    def __init__(
        self,
        real_videos: Any,
        allowed_video_ids: Optional[set] = None,
        max_inserts: int = 1,
        state_file: Optional[Path] = None,
    ):
        self._real = real_videos
        self.allowed_video_ids = set(allowed_video_ids or set())
        self.max_inserts = max_inserts
        self.insert_count = 0
        self._state_file = state_file
        self._load_persistent_state()

    def _load_persistent_state(self) -> None:
        if not self._state_file or not self._state_file.is_file():
            return
        try:
            data = json.loads(self._state_file.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                self.insert_count = max(self.insert_count, int(data.get("insert_count") or 0))
                for vid in (data.get("allowed_video_ids") or []):
                    if str(vid).strip():
                        self.allowed_video_ids.add(str(vid).strip())
        except Exception as _dbg_exc:
            logging.getLogger("ShortsUploader").debug("youtube_auth.py:%d ignored %s", 202, type(_dbg_exc).__name__)

    def _save_persistent_state(self) -> None:
        if not self._state_file:
            return
        try:
            self._state_file.parent.mkdir(parents=True, exist_ok=True)
            self._state_file.write_text(
                json.dumps(
                    {
                        "insert_count": self.insert_count,
                        "allowed_video_ids": sorted(self.allowed_video_ids),
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
        except Exception as _dbg_exc:
            logging.getLogger("ShortsUploader").debug("youtube_auth.py:%d ignored %s", 220, type(_dbg_exc).__name__)

    def list(self, *args, **kwargs):
        id_arg = str(kwargs.get("id") or "").strip()
        if not id_arg:
            raise PermissionError(
                "Isolated live-write test mode requires explicit video ID(s) on videos().list()."
            )
        req_ids = [s.strip() for s in id_arg.split(",") if s.strip()]
        for rid in req_ids:
            if rid not in self.allowed_video_ids:
                raise PermissionError(
                    f"Isolated live-write test mode blocks videos().list() for non-allowlisted video ID '{rid}'."
                )
        return self._real.list(*args, **kwargs)

    def insert(self, *args, **kwargs):
        self._load_persistent_state()
        if self.insert_count >= self.max_inserts:
            raise PermissionError(
                f"Isolated live-write test mode allows at most {self.max_inserts} private upload (persistent limit reached)."
            )
        body = kwargs.get("body") or {}
        status_block = body.get("status") if isinstance(body, dict) else {}
        privacy = str((status_block or {}).get("privacyStatus") or "").strip().lower()
        if privacy != "private":
            raise PermissionError(
                f"Isolated live-write test mode permits ONLY 'private' uploads (got '{privacy or 'unset'}')."
            )
        if (status_block or {}).get("publishAt"):
            raise PermissionError(
                "Isolated live-write test mode blocks publishAt scheduling to prevent unintended public release."
            )
        return _LiveWriteInsertRequest(self._real.insert(*args, **kwargs), self)

    def update(self, *args, **kwargs):
        self._load_persistent_state()
        body = kwargs.get("body") or {}
        vid = str((body or {}).get("id") or "").strip()
        if not vid or vid not in self.allowed_video_ids:
            raise PermissionError(
                f"Isolated live-write test mode blocks videos().update() for non-allowlisted video ID '{vid}'."
            )
        status_block = body.get("status") if isinstance(body, dict) else None
        if isinstance(status_block, dict):
            privacy = str(status_block.get("privacyStatus") or "").strip().lower()
            if privacy and privacy != "private":
                raise PermissionError(
                    f"Isolated live-write test mode permits ONLY 'private' visibility on updates (got '{privacy}')."
                )
            if status_block.get("publishAt"):
                raise PermissionError(
                    "Isolated live-write test mode blocks publishAt on updates to prevent public release."
                )
        return self._real.update(*args, **kwargs)

    def __getattr__(self, name: str):
        raise PermissionError(
            f"YouTube API method 'videos.{name}' is blocked in isolated live-write test mode."
        )


class _LiveWriteTestYouTubeClient:
    """Fail-closed proxy restricting isolated live-write tests to approved test operations only."""

    def __init__(
        self,
        real_service: Any,
        expected_channel_id: str,
        allowed_video_ids: Optional[set] = None,
        max_inserts: int = 1,
        state_file: Optional[Path] = None,
    ):
        self._real = real_service
        self.expected_channel_id = expected_channel_id
        self._videos_proxy = _LiveWriteTestVideosResource(
            real_service.videos(),
            allowed_video_ids=allowed_video_ids,
            max_inserts=max_inserts,
            state_file=state_file,
        )

    def channels(self):
        return _ReadOnlyChannelsResource(self._real.channels())

    def videos(self):
        return self._videos_proxy

    def new_batch_http_request(self, *args, **kwargs):
        raise PermissionError(
            "Batch HTTP requests are blocked in isolated live-write test mode."
        )

    def __getattr__(self, name: str):
        raise PermissionError(
            f"YouTube API resource '{name}' is blocked in isolated live-write test mode."
        )


class _ReadOnlyChannelsResource:
    """Fail-closed proxy allowing ONLY channels().list(mine=True, ...)."""

    def __init__(self, real_channels: Any):
        self._real = real_channels

    def list(self, *args, **kwargs):
        if kwargs.get("mine") is not True:
            raise PermissionError(
                "Read-only OAuth test mode permits only channels().list(mine=True, ...)."
            )
        return self._real.list(*args, **kwargs)

    def __getattr__(self, name: str):
        raise PermissionError(
            f"YouTube API method 'channels.{name}' is blocked in isolated read-only OAuth test mode."
        )


class _ReadOnlyYouTubeClient:
    """Fail-closed proxy blocking all YouTube API resources except channels().list(mine=True)."""

    def __init__(self, real_service: Any):
        self._real = real_service

    def channels(self):
        return _ReadOnlyChannelsResource(self._real.channels())

    def new_batch_http_request(self, *args, **kwargs):
        raise PermissionError(
            "Batch HTTP requests are blocked in isolated read-only OAuth test mode."
        )

    def __getattr__(self, name: str):
        raise PermissionError(
            f"YouTube API resource '{name}' is blocked in isolated read-only OAuth test mode."
        )


def __getattr__(name: str):
    """PEP 562 lazy attribute resolution for deferred Google SDK classes."""
    if name == "RefreshError":
        return _load_refresh_error_cls()
    if name == "Credentials":
        return _load_credentials_cls()
    if name == "Request":
        return _load_auth_request_cls()
    if name == "InstalledAppFlow":
        return _load_installed_app_flow_cls()
    if name == "HttpError":
        from googleapiclient.errors import HttpError
        return HttpError
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

# Minimum necessary scopes:
# 1. youtube.upload: Required to upload video files to YouTube
# 2. youtube.readonly: Required to retrieve authorized channel name and ID
YOUTUBE_UPLOAD_SCOPE = "https://www.googleapis.com/auth/youtube.upload"
YOUTUBE_READONLY_SCOPE = "https://www.googleapis.com/auth/youtube.readonly"
YOUTUBE_FORCE_SSL_SCOPE = "https://www.googleapis.com/auth/youtube.force-ssl"

SCOPES = [
    YOUTUBE_UPLOAD_SCOPE,
    YOUTUBE_READONLY_SCOPE,
    YOUTUBE_FORCE_SSL_SCOPE,
]

LEGACY_COMPAT_SCOPES = [
    YOUTUBE_UPLOAD_SCOPE,
    YOUTUBE_READONLY_SCOPE,
]

DEV_PROJECT_DIR = Path(r"D:\YouTube\ShortsUploader")


def _is_isolated_mode() -> bool:
    return (
        os.environ.get("SHORTSUPLOADER_ISOLATED_TEST") == "1"
        or os.environ.get("SHORTSUPLOADER_STRICT_ISOLATION") == "1"
    )


def _norm_canonical(path_str: str) -> str:
    return os.path.normcase(os.path.normpath(os.path.realpath(path_str)))


def _has_reparse_point_in_chain(p: Path) -> bool:
    """Returns True if p or any existing ancestor is a symlink, junction, or reparse point."""
    cur = p
    seen = set()
    while str(cur) not in seen:
        seen.add(str(cur))
        try:
            st = os.lstat(str(cur))
            attrs = getattr(st, "st_file_attributes", 0)
            if cur.is_symlink() or (attrs & 0x400):
                return True
        except FileNotFoundError:
            pass
        except OSError:
            return True
        if cur.parent == cur:
            break
        cur = cur.parent
    return False


def _validate_isolated_dir(raw: str, env_name: str) -> Path:
    """Validates an isolation override directory and fails closed on unsafe/production paths."""
    cleaned = str(raw or "").strip()
    if not cleaned:
        raise RuntimeError(f"Isolated mode requires {env_name} to be set to a safe non-production directory.")
    if ".." in cleaned.replace("/", "\\").split("\\"):
        raise RuntimeError(f"Unsafe path traversal rejected for {env_name}.")
    p = Path(cleaned)
    if not p.is_absolute():
        raise RuntimeError(f"{env_name} must be an absolute path in isolated mode.")
    if _has_reparse_point_in_chain(p):
        raise RuntimeError(f"Unsafe symlink/junction/reparse point rejected for {env_name}.")
    canon = _norm_canonical(str(p))
    drive_root = _norm_canonical(p.anchor) if p.anchor else ""
    if drive_root and canon == drive_root:
        raise RuntimeError(f"{env_name} must not point to a drive root in isolated mode.")
    prod_canon = _norm_canonical(str(DEV_PROJECT_DIR))
    if canon == prod_canon or canon.startswith(prod_canon + os.sep):
        raise RuntimeError(f"{env_name} must not resolve inside protected production directory ({DEV_PROJECT_DIR}).")
    return Path(os.path.realpath(str(p)))


def get_credentials_dir() -> Path:
    """
    Returns the persistent private configuration directory outside the PyInstaller bundle.
    Honors SHORTSUPLOADER_CREDENTIAL_DIR when set.
    In isolated/strict-isolation mode, fails closed if override is missing or unsafe.
    Default (non-isolated): %LOCALAPPDATA%\\ShortsUploader\\credentials
    Fallback (non-isolated): ~/.shorts_uploader/credentials
    """
    isolated = _is_isolated_mode()
    override = os.environ.get("SHORTSUPLOADER_CREDENTIAL_DIR", "").strip()
    if override:
        creds_dir = _validate_isolated_dir(override, "SHORTSUPLOADER_CREDENTIAL_DIR") if isolated else Path(override)
        try:
            creds_dir.mkdir(parents=True, exist_ok=True)
        except Exception as exc:
            if isolated:
                raise RuntimeError(f"Could not create isolated credentials directory: {exc}") from exc
        return creds_dir

    if isolated:
        raise RuntimeError(
            "Isolated mode requires SHORTSUPLOADER_CREDENTIAL_DIR to be set to a safe non-production directory."
        )

    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        creds_dir = Path(local_app_data) / "DexPort" / "credentials"
    else:
        creds_dir = Path.home() / ".dexport" / "credentials"

    try:
        creds_dir.mkdir(parents=True, exist_ok=True)
    except Exception as _dbg_exc:
        logging.getLogger("ShortsUploader").debug("youtube_auth.py:%d ignored %s", 481, type(_dbg_exc).__name__)
    return creds_dir


def find_dotenv_file() -> Optional[Path]:
    """Locates the .env configuration file in dev root, appdata, or executable directory."""
    if _is_isolated_mode():
        explicit = os.environ.get("SHORTSUPLOADER_DOTENV_PATH", "").strip()
        if explicit:
            p = Path(explicit)
            if ".." in explicit.replace("/", "\\").split("\\") or not p.is_absolute():
                raise RuntimeError("SHORTSUPLOADER_DOTENV_PATH must be a safe absolute path in isolated mode.")
            if _has_reparse_point_in_chain(p):
                raise RuntimeError("Unsafe symlink/junction/reparse point rejected for SHORTSUPLOADER_DOTENV_PATH.")
            prod_canon = _norm_canonical(str(DEV_PROJECT_DIR))
            canon = _norm_canonical(str(p))
            if canon == prod_canon or canon.startswith(prod_canon + os.sep):
                raise RuntimeError("SHORTSUPLOADER_DOTENV_PATH must not point inside protected production directory.")
            return p if p.is_file() else None
        isolated_env = get_credentials_dir().parent / ".env"
        return isolated_env if isolated_env.is_file() else None
    candidates = [
        DEV_PROJECT_DIR / ".env",
        get_credentials_dir().parent / ".env",
        Path(sys.executable).parent / ".env",
        Path(__file__).resolve().parent / ".env",
        Path(__file__).resolve().parent.parent / ".env",
    ]
    for c in candidates:
        if c.is_file():
            return c
    return None


def get_token_file() -> Path:
    """
    Resolves the persistent token.json file path in %LOCALAPPDATA%\\ShortsUploader\\credentials.
    If it doesn't exist yet, automatically migrates/seeds any existing token.json
    from the project root or executable folder without exposing credentials.
    """
    creds_dir = get_credentials_dir()
    target_token = creds_dir / "token.json"

    if (
        not target_token.exists()
        and os.environ.get("SHORTSUPLOADER_ISOLATED_TEST") != "1"
        and os.environ.get("SHORTSUPLOADER_ALLOW_LEGACY_DEV_DISCOVERY") == "1"
    ):
        # Legacy dev auto-migration is opt-in only; public installs never auto-discover dev tokens
        migration_candidates = []
        if getattr(sys, "frozen", False):
            migration_candidates.append(Path(sys.executable).parent / "token.json")
        else:
            migration_candidates.append(DEV_PROJECT_DIR / "token.json")
            migration_candidates.append(Path(sys.executable).parent / "token.json")

        for candidate in migration_candidates:
            if candidate.resolve() != target_token.resolve() and candidate.is_file():
                try:
                    shutil.copy2(candidate, target_token)
                    break
                except Exception as _dbg_exc:
                    logging.getLogger("ShortsUploader").debug("youtube_auth.py:%d ignored %s", 543, type(_dbg_exc).__name__)

    if target_token.exists() or os.environ.get("SHORTSUPLOADER_ISOLATED_TEST") == "1":
        return target_token

    if os.environ.get("SHORTSUPLOADER_ALLOW_LEGACY_DEV_DISCOVERY") == "1":
        for candidate in [DEV_PROJECT_DIR / "token.json", Path(sys.executable).parent / "token.json"]:
            if candidate.is_file():
                return candidate

    return target_token


def is_dpapi_token_mode_enabled() -> bool:
    """Secure-by-default for fresh/new installations while preserving existing plaintext owner token until approved."""
    raw = os.environ.get("SHORTSUPLOADER_USE_DPAPI_TOKENS", "").strip()
    if raw == "1":
        return True
    if raw == "0":
        return False
    # Auto-enable DPAPI for fresh installs (no existing plaintext token.json) or when token.dpapi already exists
    creds_dir = get_credentials_dir()
    if (creds_dir / "token.dpapi").is_file():
        return True
    return not (creds_dir / "token.json").is_file()


def get_protected_token_file() -> Path:
    """Returns the DPAPI-protected OAuth token path inside the credentials directory."""
    return get_credentials_dir() / "token.dpapi"


def save_token_json_str(token_file: Path, token_json_str: str) -> Path:
    """Persists OAuth credentials. In DPAPI mode, NEVER silently falls back to plaintext."""
    if is_dpapi_token_mode_enabled():
        import credential_store
        payload = json.loads(token_json_str)
        if not isinstance(payload, dict):
            raise ValueError("OAuth token payload must be a JSON object.")
        dst = get_protected_token_file()
        credential_store.save_json_protected(dst, payload)
        return dst
    token_file.write_text(token_json_str, encoding="utf-8")
    return token_file


def load_token_dict(token_file: Path) -> Optional[Dict[str, Any]]:
    """Loads OAuth credentials JSON dict from DPAPI store (when enabled) or legacy plaintext file."""
    if is_dpapi_token_mode_enabled():
        import credential_store
        dst = get_protected_token_file()
        if not dst.is_file():
            return None
        return credential_store.load_json_protected(dst)
    if not token_file.is_file():
        return None
    data = json.loads(token_file.read_text(encoding="utf-8"))
    return data if isinstance(data, dict) else None


def delete_stored_tokens(remove_legacy_plaintext: bool = True) -> None:
    """Removes stored DPAPI (and optionally legacy plaintext) tokens for revocation/account switch."""
    dpapi_path = get_protected_token_file()
    if dpapi_path.is_file():
        dpapi_path.unlink(missing_ok=True)
    if remove_legacy_plaintext:
        legacy = get_token_file()
        if legacy.is_file():
            legacy.unlink(missing_ok=True)


# Module-level alias for backward compatibility (deferred safely in isolated mode if override unset)
try:
    TOKEN_FILE = get_token_file()
except RuntimeError:
    TOKEN_FILE = None  # type: ignore[assignment]


def get_channel_cache_file() -> Path:
    """Returns the path to the cached channel info file."""
    creds_dir = get_credentials_dir()
    target = creds_dir / "channel_info.json"
    if _is_isolated_mode():
        creds_dir.mkdir(parents=True, exist_ok=True)
        return target
    if target.exists():
        return target
    try:
        creds_dir.mkdir(parents=True, exist_ok=True)
        return target
    except Exception as _dbg_exc:
        logging.getLogger("ShortsUploader").debug("youtube_auth.py:%d ignored %s", 634, type(_dbg_exc).__name__)
    return DEV_PROJECT_DIR / "channel_info.json"


def get_channel_avatar_file() -> Path:
    """
    Returns the path to the cached channel avatar image file.
    In isolated mode, stores exclusively inside the isolated credentials parent directory.
    Default (non-isolated): %LOCALAPPDATA%\\ShortsUploader\\channel_avatar.png
    Fallback (non-isolated): icons/channel_avatar.png
    """
    if _is_isolated_mode():
        target = get_credentials_dir().parent / "channel_avatar.png"
        target.parent.mkdir(parents=True, exist_ok=True)
        return target
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        target = Path(local_app_data) / "DexPort" / "channel_avatar.png"
    else:
        target = Path.home() / ".dexport" / "channel_avatar.png"

    if target.exists():
        return target

    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        return target
    except Exception as _dbg_exc:
        logging.getLogger("ShortsUploader").debug("youtube_auth.py:%d ignored %s", 662, type(_dbg_exc).__name__)

    return DEV_PROJECT_DIR / "icons" / "channel_avatar.png"


def fetch_and_cache_channel_avatar(
    youtube: Optional[Any] = None,
    avatar_url: Optional[str] = None,
    force_refresh: bool = False,
    expected_generation: Optional[int] = None,
) -> Optional[Path]:
    """
    Fetches the authenticated channel's profile picture and caches it locally as channel_avatar.png.
    Uses existing cached avatar if available to avoid repetitive network/API calls.
    Never launches interactive browser login and never hangs if offline.
    """
    avatar_file = get_channel_avatar_file()

    # If avatar file already exists and is non-empty, use it unless force_refresh
    if not force_refresh and avatar_file.is_file() and avatar_file.stat().st_size > 0:
        return avatar_file

    # Skip network API if in testing or skipping network
    if os.environ.get("TESTING") == "1" or os.environ.get("SKIP_NETWORK_TESTS") == "1":
        return avatar_file if (avatar_file.is_file() and avatar_file.stat().st_size > 0) else None

    url_to_download = avatar_url

    # If no URL provided directly, query via YouTube API snippet (strictly non-interactive)
    if not url_to_download:
        if youtube is None:
            try:
                youtube = get_youtube_client(interactive=False)
            except Exception:
                youtube = None

        if youtube is not None:
            try:
                response = youtube.channels().list(mine=True, part="snippet").execute()
                items = response.get("items", [])
                if items:
                    snippet = items[0].get("snippet", {})
                    thumbs = snippet.get("thumbnails", {})
                    url_to_download = (
                        thumbs.get("high", {}).get("url")
                        or thumbs.get("medium", {}).get("url")
                        or thumbs.get("default", {}).get("url")
                    )
            except Exception as _dbg_exc:
                logging.getLogger("ShortsUploader").debug("youtube_auth.py:%d ignored %s", 711, type(_dbg_exc).__name__)

    if url_to_download:
        try:
            import urllib.request
            req = urllib.request.Request(
                url_to_download,
                headers={"User-Agent": "DexPort-Desktop/1.0"},
            )
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                data = resp.read()
                if data:
                    with _CHANNEL_REFRESH_LOCK:
                        if _CHANNEL_REFRESH_SHUTDOWN or (
                            expected_generation is not None and expected_generation != _CHANNEL_GENERATION
                        ):
                            return None
                    avatar_file.write_bytes(data)
                    return avatar_file
        except Exception as _dbg_exc:
            logging.getLogger("ShortsUploader").debug("youtube_auth.py:%d ignored %s", 731, type(_dbg_exc).__name__)

    if avatar_file.is_file() and avatar_file.stat().st_size > 0:
        return avatar_file
    return None


def get_cached_channel_info() -> Optional[Dict[str, str]]:
    """Returns cached channel information if present."""
    cache_file = get_channel_cache_file()
    if cache_file.is_file():
        try:
            data = json.loads(cache_file.read_text(encoding="utf-8"))
            if isinstance(data, dict) and "channel_title" in data:
                return data
        except Exception as _dbg_exc:
            logging.getLogger("ShortsUploader").debug("youtube_auth.py:%d ignored %s", 747, type(_dbg_exc).__name__)

    # No fabricated developer-specific channel fallback for public users
    return None


def save_cached_channel_info(
    channel_info: Dict[str, Any],
    expected_generation: Optional[int] = None,
) -> bool:
    """Caches channel information securely to avoid unnecessary network queries."""
    with _CHANNEL_REFRESH_LOCK:
        if _CHANNEL_REFRESH_SHUTDOWN or (
            expected_generation is not None and expected_generation != _CHANNEL_GENERATION
        ):
            return False
    cache_file = get_channel_cache_file()
    try:
        payload = dict(channel_info)
        payload.setdefault("cached_at", time.time())
        cache_file.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        return True
    except Exception:
        return False


def validate_client_secret_data(data: Any) -> bool:
    """
    Validates that parsed JSON represents a valid Google OAuth 2.0 client secret.
    Does NOT log or return secrets.
    """
    if not isinstance(data, dict):
        return False
    entry = data.get("installed") or data.get("web")
    if not isinstance(entry, dict):
        return False
    return bool(entry.get("client_id") and entry.get("client_secret"))


def import_client_secret(source: Union[str, Path, bytes, dict]) -> Path:
    """
    Securely validates and imports client_secret.json into the persistent credentials directory.
    Accepts a filepath, raw JSON string/bytes, or a dictionary.
    Never logs or exposes the credentials.
    """
    creds_dir = get_credentials_dir()
    dest = creds_dir / "client_secret.json"

    if isinstance(source, (str, Path)) and os.path.exists(str(source)):
        src_path = Path(source)
        try:
            content = src_path.read_text(encoding="utf-8")
            parsed = json.loads(content)
        except Exception as e:
            raise ValueError(f"Invalid JSON in client secrets file: {e}")
        if not validate_client_secret_data(parsed):
            raise ValueError("File is not a valid Google OAuth 2.0 client secrets JSON (missing installed/web client credentials).")
        shutil.copy2(src_path, dest)
    elif isinstance(source, (str, bytes)):
        raw = source if isinstance(source, str) else source.decode("utf-8")
        try:
            parsed = json.loads(raw)
        except Exception as e:
            raise ValueError(f"Invalid JSON content: {e}")
        if not validate_client_secret_data(parsed):
            raise ValueError("Data is not a valid Google OAuth 2.0 client secrets JSON.")
        dest.write_text(json.dumps(parsed, indent=2), encoding="utf-8")
    elif isinstance(source, dict):
        if not validate_client_secret_data(source):
            raise ValueError("Data is not a valid Google OAuth 2.0 client secrets JSON.")
        dest.write_text(json.dumps(source, indent=2), encoding="utf-8")
    else:
        raise ValueError(f"Unsupported source type for client secrets import: {type(source)}")

    return dest


def find_client_secrets_file() -> Path:
    """
    Locates client_secret.json in the persistent configuration directory or fallbacks.
    Resolution order:
    1. Environment variables: SHORTS_UPLOADER_CLIENT_SECRET or GOOGLE_APPLICATION_CREDENTIALS
    2. Persistent credentials directory (%LOCALAPPDATA%\\ShortsUploader\\credentials\\client_secret.json)
    3. Development project directory (D:\\YouTube\\ShortsUploader\\client_secret.json)
    4. Executable parent directory (when packaged, adjacent to ShortsUploader.exe)
    5. Source parent directory (when running directly from python source)

    If found in fallbacks (3-5), automatically synchronizes/seeds it into the persistent
    credentials directory so the packaged app remains fully self-contained.
    """
    creds_dir = get_credentials_dir()
    persistent_secret = creds_dir / "client_secret.json"
    persistent_alt = creds_dir / "client_secrets.json"

    # 1. Environment variables
    for env_var in ("SHORTS_UPLOADER_CLIENT_SECRET", "GOOGLE_APPLICATION_CREDENTIALS"):
        env_val = os.environ.get(env_var)
        if env_val:
            env_path = Path(env_val).resolve()
            if env_path.is_file():
                # Auto-seed to persistent directory if not there
                if not persistent_secret.exists():
                    try:
                        shutil.copy2(env_path, persistent_secret)
                    except Exception as _dbg_exc:
                        logging.getLogger("ShortsUploader").debug("youtube_auth.py:%d ignored %s", 852, type(_dbg_exc).__name__)
                return env_path

    # 2. Persistent credentials directory
    if persistent_secret.is_file():
        return persistent_secret
    if persistent_alt.is_file():
        return persistent_alt

    if os.environ.get("SHORTSUPLOADER_ISOLATED_TEST") == "1":
        raise FileNotFoundError(f"Isolated test mode: client_secret.json not found in {creds_dir}")

    # 3. Fallback candidates to discover and auto-migrate
    candidates = []
    if getattr(sys, "frozen", False):
        exe_parent = Path(sys.executable).parent
        candidates.append(exe_parent / "client_secret.json")
        candidates.append(exe_parent / "client_secrets.json")
    else:
        candidates.append(DEV_PROJECT_DIR / "client_secret.json")
        candidates.append(DEV_PROJECT_DIR / "client_secrets.json")
        candidates.append(Path(sys.executable).parent / "client_secret.json")

    for candidate in candidates:
        if candidate.resolve() != persistent_secret.resolve() and candidate.is_file():
            # Auto-migrate into persistent directory
            try:
                shutil.copy2(candidate, persistent_secret)
                return persistent_secret
            except Exception:
                return candidate

    raise FileNotFoundError(
        "Could not find client_secret.json!\n"
        f"Please place your OAuth 2.0 Client Secret file at:\n"
        f"  '{persistent_secret}'\n"
        f"or configure it via Dashboard Settings."
    )


def get_oauth_status() -> Dict[str, Any]:
    """
    Returns non-sensitive OAuth credential status for API responses and dashboard display.
    Reads DPAPI-protected token.dpapi when DPAPI mode is enabled; never creates plaintext tokens
    and never exposes API keys, secrets, or raw token data.
    """
    creds_dir = get_credentials_dir()
    token_file = get_token_file()
    dpapi_mode = is_dpapi_token_mode_enabled()
    active_token_file = get_protected_token_file() if dpapi_mode else token_file
    token_storage_mode = "dpapi" if dpapi_mode else "plaintext"

    secret_path = None
    has_secret = False
    try:
        secret_path = find_client_secrets_file()
        has_secret = secret_path.is_file()
    except FileNotFoundError:
        has_secret = False

    has_token = active_token_file.is_file()
    is_valid = False
    is_expired = False
    has_refresh = False
    token_corrupted = False

    if has_token:
        try:
            info = load_token_dict(token_file)
            if info is None:
                token_corrupted = True
            else:
                Credentials = _load_credentials_cls()
                creds = Credentials.from_authorized_user_info(info, scopes=None)
                is_valid = bool(creds.valid)
                is_expired = bool(creds.expired)
                has_refresh = bool(creds.refresh_token)
        except Exception:
            is_valid = False
            token_corrupted = True

    cached_ch = get_cached_channel_info()
    channel_title = cached_ch.get("channel_title") if cached_ch else None
    channel_id = cached_ch.get("channel_id") if cached_ch else None
    custom_url = cached_ch.get("custom_url") if cached_ch else None
    avatar_url = "/api/channel/avatar"

    error_message = None
    if not has_secret:
        error_message = f"client_secret.json not found in {creds_dir}"
    elif not has_token:
        error_message = "Channel not authorized. Sign-in required."
    elif token_corrupted:
        error_message = "Stored authorization token could not be read or decrypted. Re-authorization required."
    elif not is_valid and not has_refresh:
        error_message = "Authorization token is invalid or expired."

    return {
        "configured": has_secret,
        "authorized": bool(is_valid),
        "token_valid": bool(is_valid),
        "token_expired": bool(is_expired),
        "has_refresh_token": bool(has_refresh),
        "stored_credentials": bool(has_token and (is_valid or has_refresh)),
        "token_corrupted": bool(token_corrupted),
        "token_storage_mode": token_storage_mode,
        "credentials_dir": str(creds_dir),
        "client_secret_path": str(secret_path) if secret_path else str(creds_dir / "client_secret.json"),
        "token_path": str(active_token_file),
        "channel_title": channel_title,
        "channel_id": channel_id,
        "custom_url": custom_url,
        "avatar_url": avatar_url,
        "error": error_message,
    }


def get_credentials(force_reauth: bool = False, interactive: bool = False) -> Credentials:
    """
    Retrieves valid user credentials from token.json or runs the local server OAuth flow.
    Automatically refreshes expired tokens when a refresh_token is present.
    Never prints or logs token contents.
    Never launches interactive browser flow unless explicitly requested via interactive=True.
    """
    readonly_test = _is_readonly_oauth_test_mode()
    if _is_strict_dry_run_isolation() and not readonly_test:
        raise RuntimeError("Live Google OAuth credentials/refresh are blocked in strict isolated dry-run staging.")
    creds: Optional[Any] = None
    token_file = get_token_file()
    Credentials = _load_credentials_cls()

    # Load existing token if available and not forcing re-authorization
    if not force_reauth:
        if is_dpapi_token_mode_enabled():
            dpapi_file = get_protected_token_file()
            if dpapi_file.is_file():
                try:
                    info = load_token_dict(token_file)
                    if info is not None:
                        creds = Credentials.from_authorized_user_info(info, scopes=None)
                except Exception as err:
                    print(f"[Notice] Could not decrypt protected token file ({err}). Re-authenticating...")
                    creds = None
        elif token_file.exists():
            try:
                creds = Credentials.from_authorized_user_file(str(token_file), scopes=None)
            except Exception as err:
                print(f"[Notice] Could not load existing token file ({err}). Re-authenticating...")
                creds = None

    # Check validity and refresh if expired
    if creds and creds.valid:
        return creds

    if creds and creds.expired and creds.refresh_token:
        prior_refresh_token = creds.refresh_token
        try:
            print("[OAuth] Access token is expired. Refreshing token using stored refresh token...")
            Request = _load_auth_request_cls()
            creds.refresh(Request())
            # Defensively preserve prior refresh_token if omitted from refreshed payload
            refreshed_json = creds.to_json()
            try:
                refreshed_data = json.loads(refreshed_json)
                if isinstance(refreshed_data, dict) and not refreshed_data.get("refresh_token") and prior_refresh_token:
                    refreshed_data["refresh_token"] = prior_refresh_token
                    refreshed_json = json.dumps(refreshed_data)
            except Exception as ser_err:
                logging.getLogger("ShortsUploader").debug("Could not inspect refreshed token payload (%s)", type(ser_err).__name__)
            # Save refreshed credentials
            save_token_json_str(token_file, refreshed_json)
            # Keep dev token file synchronized only outside test isolation & DPAPI modes
            if (
                not is_dpapi_token_mode_enabled()
                and os.environ.get("SHORTSUPLOADER_ISOLATED_TEST") != "1"
                and os.environ.get("TESTING") != "1"
            ):
                dev_token = DEV_PROJECT_DIR / "token.json"
                if dev_token.exists() and dev_token.resolve() != token_file.resolve():
                    try:
                        shutil.copy2(token_file, dev_token)
                    except Exception as _dbg_exc:
                        logging.getLogger("ShortsUploader").debug("youtube_auth.py:%d ignored %s", 1034, type(_dbg_exc).__name__)
            print("[OAuth] Token successfully refreshed.")
            return creds
        except Exception as refresh_err:
            print(f"[Warning] Failed to refresh token ({refresh_err}).")
            if not interactive or os.environ.get("TESTING") == "1":
                raise RuntimeError(
                    f"OAuth token refresh failed ({refresh_err}). Interactive browser authorization required."
                ) from refresh_err
            creds = None

    if not interactive or os.environ.get("TESTING") == "1":
        raise RuntimeError(
            "OAuth credentials unavailable or expired, and interactive login is disabled in non-interactive/test mode."
        )

    # Refuse to reuse tokens carrying broader write-capable scopes during Phase 1 read-only mode
    if readonly_test and creds is not None and _has_disallowed_write_scopes(creds):
        raise PermissionError(
            "Existing token carries write-capable scopes beyond youtube.readonly; "
            "refusing to reuse broader-scope credentials in Phase 1 read-only OAuth test mode."
        )

    # Start interactive OAuth flow using system browser
    client_secrets_path = find_client_secrets_file()
    eff_scopes = _effective_oauth_scopes()
    print("\n[OAuth] Starting Google OAuth 2.0 authorization...")
    print(f"        Using client secrets from: {client_secrets_path.name}")
    print("        Requesting scopes:")
    for scope in eff_scopes:
        print(f"          - {scope}")
    print("\nA browser window will open shortly. Please sign in and grant permission to your YouTube account.")

    InstalledAppFlow = _load_installed_app_flow_cls()
    flow = InstalledAppFlow.from_client_secrets_file(
        str(client_secrets_path),
        scopes=eff_scopes,
    )

    # Capture intended channel identity before interactive re-authorization
    cached_ch = get_cached_channel_info() or {}
    expected_ch_id = (cached_ch.get("channel_id") or "").strip()
    if expected_ch_id in ("Active", "Loading...", ""):
        expected_ch_id = ""

    # Run local server on an available port with prompt for offline access (refresh token)
    new_creds = flow.run_local_server(
        port=0,
        prompt="consent",
        access_type="offline",
    )

    # Validate replacement credentials & verify intended channel BEFORE overwriting token
    if not new_creds or not getattr(new_creds, "valid", False):
        raise RuntimeError("Replacement OAuth credentials were invalid or cancelled; existing credentials preserved.")
    if readonly_test and _has_disallowed_write_scopes(new_creds):
        raise PermissionError(
            "Granted token carries scopes beyond youtube.readonly; refusing to persist in Phase 1 read-only mode."
        )

    discovery = _load_youtube_discovery()
    raw_temp_yt = discovery.build("youtube", "v3", credentials=new_creds, cache_discovery=False)
    temp_yt = _ReadOnlyYouTubeClient(raw_temp_yt) if readonly_test else raw_temp_yt
    new_ch = get_authorized_channel(temp_yt)
    new_ch_id = (new_ch.get("channel_id") or "").strip()
    if expected_ch_id and new_ch_id and new_ch_id != expected_ch_id:
        raise RuntimeError(
            f"Replacement OAuth credentials belong to channel '{new_ch_id}' instead of '{expected_ch_id}'. Existing credentials preserved."
        )

    # Persist validated credentials cleanly
    saved_path = save_token_json_str(token_file, new_creds.to_json())
    if (
        not is_dpapi_token_mode_enabled()
        and os.environ.get("SHORTSUPLOADER_ISOLATED_TEST") != "1"
        and os.environ.get("TESTING") != "1"
    ):
        dev_token = DEV_PROJECT_DIR / "token.json"
        if dev_token.exists() and dev_token.resolve() != token_file.resolve():
            try:
                shutil.copy2(token_file, dev_token)
            except Exception as _dbg_exc:
                logging.getLogger("ShortsUploader").debug("youtube_auth.py:%d ignored %s", 1116, type(_dbg_exc).__name__)
    print(f"[OAuth] Authorization credentials validated and saved securely to '{saved_path}'.")

    return new_creds


def get_youtube_client(force_reauth: bool = False, interactive: bool = False) -> Any:
    """Builds and returns an authenticated YouTube Data API v3 service resource."""
    readonly_test = _is_readonly_oauth_test_mode()
    live_write_test = _is_live_write_oauth_test_mode()
    if _is_strict_dry_run_isolation() and not readonly_test and not live_write_test:
        raise RuntimeError("Live YouTube API client creation is blocked in strict isolated dry-run staging.")
    if live_write_test:
        _validate_test_client_secret_project(find_client_secrets_file())
    creds = get_credentials(force_reauth=force_reauth, interactive=interactive)
    if readonly_test and _has_disallowed_write_scopes(creds):
        raise PermissionError(
            "Token carries scopes beyond youtube.readonly; blocked in Phase 1 read-only OAuth test mode."
        )
    discovery = _load_youtube_discovery()
    service = discovery.build(
        "youtube",
        "v3",
        credentials=creds,
        cache_discovery=False,
    )
    if readonly_test:
        return _ReadOnlyYouTubeClient(service)
    if live_write_test:
        expected_ch = os.environ.get("SHORTSUPLOADER_EXPECTED_TEST_CHANNEL_ID", "").strip()
        _verify_expected_test_channel(service, expected_ch)
        allowed_env = os.environ.get("SHORTSUPLOADER_ALLOWED_TEST_VIDEO_ID", "").strip()
        allowed_ids = {allowed_env} if allowed_env else set()
        data_dir_env = os.environ.get("SHORTSUPLOADER_DATA_DIR", "").strip()
        state_file = (Path(data_dir_env) / "rc11_r7_live_write_state.json") if data_dir_env else None
        return _LiveWriteTestYouTubeClient(
            service,
            expected_ch,
            allowed_video_ids=allowed_ids,
            max_inserts=1,
            state_file=state_file,
        )
    return service


def _record_oauth_api_telemetry(operation: str, status: str = "ok", estimated_units: int = 1) -> None:
    """Safely records non-secret locally observed YouTube API usage telemetry."""
    try:
        import settings_service
        source_type = "isolated_live_readonly_test" if _is_readonly_oauth_test_mode() else "locally_observed"
        env_db = os.environ.get("SHORTSUPLOADER_DB_PATH", "").strip()
        db_override = Path(env_db) if env_db else None
        settings_service.record_api_usage(
            provider="youtube",
            operation=operation,
            model=None,
            observed_requests=1,
            estimated_units=estimated_units,
            status=status,
            source_type=source_type,
            db_path=db_override,
        )
    except Exception as _dbg_exc:
        logging.getLogger("ShortsUploader").debug("youtube_auth.py:%d ignored %s", 1179, type(_dbg_exc).__name__)


def get_authorized_channel(
    youtube: Any,
    expected_generation: Optional[int] = None,
) -> Dict[str, str]:
    """
    Fetches the authorized user's YouTube channel details (ID, Title, Custom URL).
    Caches channel information locally to persist across offline / test runs.
    """
    with _CHANNEL_REFRESH_LOCK:
        gen = expected_generation if expected_generation is not None else _CHANNEL_GENERATION
    try:
        response = youtube.channels().list(
            mine=True,
            part="snippet,contentDetails",
        ).execute()
        _record_oauth_api_telemetry("channels.list", status="ok", estimated_units=1)

        items = response.get("items", [])
        if not items:
            raise RuntimeError(
                "No YouTube channel found associated with this authorized Google account.\n"
                "Please make sure your Google account has a created YouTube channel."
            )

        channel = items[0]
        snippet = channel.get("snippet", {})
        channel_id = channel.get("id", "Unknown")
        channel_title = snippet.get("title", "Unknown")
        custom_url = snippet.get("customUrl", "")
        thumbs = snippet.get("thumbnails", {})
        avatar_url = (
            thumbs.get("high", {}).get("url")
            or thumbs.get("medium", {}).get("url")
            or thumbs.get("default", {}).get("url")
            or ""
        )

        info = {
            "channel_id": channel_id,
            "channel_title": channel_title,
            "custom_url": custom_url,
            "avatar_url": avatar_url,
        }
        save_cached_channel_info(info, expected_generation=gen)

        if avatar_url:
            try:
                fetch_and_cache_channel_avatar(avatar_url=avatar_url, expected_generation=gen)
            except Exception as _dbg_exc:
                logging.getLogger("ShortsUploader").debug("youtube_auth.py:%d ignored %s", 1231, type(_dbg_exc).__name__)

        return info

    except Exception as err:
        _record_oauth_api_telemetry("channels.list", status="error", estimated_units=1)
        with _CHANNEL_REFRESH_LOCK:
            still_current = (gen == _CHANNEL_GENERATION) and not _CHANNEL_REFRESH_SHUTDOWN
        cached = get_cached_channel_info() if still_current else None
        if cached:
            return cached
        try:
            from googleapiclient.errors import HttpError
            if isinstance(err, HttpError):
                error_details = f"HTTP {err.resp.status}: {err.error_details if hasattr(err, 'error_details') else err}"
                raise RuntimeError(f"Failed to query YouTube channel details: {error_details}") from err
        except ImportError:
            pass
        raise RuntimeError(f"Failed to query YouTube channel details: {err}") from err
        raise


def display_channel_info(channel_info: Dict[str, str]) -> None:
    """Displays authorized channel details clearly."""
    print("=" * 65)
    print("  Authorized YouTube Channel Details")
    print("=" * 65)
    print(f"  Channel Title: {channel_info['channel_title']}")
    print(f"  Channel ID:    {channel_info['channel_id']}")
    if channel_info.get("custom_url"):
        print(f"  Channel URL:   https://youtube.com/{channel_info['custom_url']}")
    else:
        print(f"  Channel URL:   https://youtube.com/channel/{channel_info['channel_id']}")
    print("=" * 65)


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Authenticate with YouTube Data API v3.")
    parser.add_argument(
        "--reauth",
        action="store_true",
        help="Force re-authorization even if token.json already exists.",
    )
    args = parser.parse_args()

    try:
        youtube = get_youtube_client(force_reauth=args.reauth, interactive=True)
        channel = get_authorized_channel(youtube)
        print("\n[SUCCESS] Authentication successful!")
        display_channel_info(channel)
        print(f"\nCredentials directory: {get_credentials_dir()}")
        print(f"Token stored at:       {get_token_file()}")
        print("You can now run youtube_upload.py to test video metadata generation and uploading.")
        return 0

    except FileNotFoundError as err:
        print(f"\n[ERROR] {err}")
        return 1
    except Exception as err:
        print(f"\n[ERROR] Authentication failed: {err}")
        return 1


_LAST_OAUTH_ERROR: Optional[Dict[str, Any]] = None
_ORIG_GET_OAUTH_STATUS = get_oauth_status
_ORIG_GET_CREDENTIALS = get_credentials


def clear_oauth_error() -> None:
    """Clears cached non-secret OAuth failure state after valid auth."""
    global _LAST_OAUTH_ERROR
    _LAST_OAUTH_ERROR = None
    with _CHANNEL_REFRESH_LOCK:
        global _CHANNEL_REFRESH_STATE, _CHANNEL_REFRESH_LAST_ATTEMPT
        _CHANNEL_REFRESH_STATE = None
        _CHANNEL_REFRESH_LAST_ATTEMPT = 0.0


def record_oauth_error(error_code: str, message: str) -> None:
    """Records a safe non-secret OAuth failure descriptor.

    Explicitly distinguishes:
    - OAUTH_USER_REVOKED      -> confirmed_revocation (persists youtube_auth_revoked_at for 7d scrub)
    - OAUTH_INVALID_GRANT     -> ambiguous_invalid_grant (could be revocation, 7d Testing expiry, password reset,
                                 or token limit; does NOT claim confirmed user revocation; persists
                                 youtube_auth_invalid_grant_at separately so 30d expiry rule applies safely)
    - OAUTH_REFRESH_FAILED    -> transient_failure (network/5xx; does NOT mark revoked)
    """
    from datetime import datetime as _dt_cls, timezone as _tz
    global _LAST_OAUTH_ERROR
    now_iso = _dt_cls.now(_tz.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if error_code == "OAUTH_USER_REVOKED":
        category = "confirmed_revocation"
    elif error_code == "OAUTH_INVALID_GRANT":
        category = "ambiguous_invalid_grant"
    else:
        category = "transient_failure"
    _LAST_OAUTH_ERROR = {
        "error_code": error_code,
        "error_category": category,
        "message": message,
        "recorded_at": now_iso,
        "revocation_confirmed": (category == "confirmed_revocation"),
    }
    try:
        import database
        env_db = os.environ.get("SHORTSUPLOADER_DB_PATH", "").strip()
        db_override = Path(env_db) if env_db else None
        if category == "confirmed_revocation":
            database.set_setting("youtube_auth_revoked_at", now_iso, db_path=db_override)
        elif category == "ambiguous_invalid_grant":
            database.set_setting("youtube_auth_invalid_grant_at", now_iso, db_path=db_override)
    except Exception as _dbg_exc:
        logging.getLogger("ShortsUploader").debug("youtube_auth.py:%d ignored %s", 1346, type(_dbg_exc).__name__)
    with _CHANNEL_REFRESH_LOCK:
        global _CHANNEL_REFRESH_STATE
        _CHANNEL_REFRESH_STATE = "authorization_required"


def _read_token_scopes_safe(token_file: Path) -> List[str]:
    """Reads ONLY granted scope metadata from DPAPI or legacy token storage without returning or logging secrets."""
    try:
        raw = load_token_dict(token_file)
        if not isinstance(raw, dict):
            return []
        scopes = raw.get("scopes")
        if isinstance(scopes, list):
            return sorted({str(s).strip() for s in scopes if str(s).strip()})
        scope_str = raw.get("scope")
        if isinstance(scope_str, str) and scope_str.strip():
            return sorted({s.strip() for s in scope_str.split() if s.strip()})
    except Exception as _dbg_exc:
        logging.getLogger("ShortsUploader").debug("youtube_auth.py:%d ignored %s", 1365, type(_dbg_exc).__name__)
    return []


def get_credentials(*args, **kwargs):
    """Capability-aware credentials loader that surfaces invalid_grant cleanly without losing error state."""
    try:
        creds = _ORIG_GET_CREDENTIALS(*args, **kwargs)
        if creds and getattr(creds, "valid", False):
            clear_oauth_error()
        return creds
    except Exception as exc:
        try:
            RefreshError = _load_refresh_error_cls()
        except Exception:
            RefreshError = ()
        if isinstance(exc, RefreshError):
            msg = "YouTube OAuth refresh token was revoked or expired (invalid_grant). Please re-authorize."
            if "invalid_grant" in str(exc).lower():
                record_oauth_error("OAUTH_INVALID_GRANT", msg)
            else:
                record_oauth_error("OAUTH_REFRESH_FAILED", "YouTube OAuth token refresh failed. Please re-authorize.")
            raise RuntimeError(msg) from exc
        if "invalid_grant" in str(exc).lower():
            msg = "YouTube OAuth refresh token was revoked or expired (invalid_grant). Please re-authorize."
            record_oauth_error("OAUTH_INVALID_GRANT", msg)
        raise


def get_oauth_status(verify_refresh: bool = False) -> Dict[str, Any]:
    """
    Returns non-secret, capability-aware OAuth status.
    - Reads DPAPI-protected token.dpapi when DPAPI mode is enabled (never writes plaintext token.json).
    - Does NOT invalidate legacy tokens lacking youtube.force-ssl for local/upload/read flows.
    - Accurately distinguishes read-only connected, upload authorized, and remote scheduling authorized.
    - Surfaces revoked / invalid_grant / corrupted failures cleanly without auto-launching a browser.
    - Ordinary polling (verify_refresh=False) never performs token refreshes or network calls.
    """
    status = dict(_ORIG_GET_OAUTH_STATUS())
    token_file = get_token_file()
    dpapi_mode = is_dpapi_token_mode_enabled()
    active_token_file = get_protected_token_file() if dpapi_mode else token_file
    granted = _read_token_scopes_safe(token_file)

    # Check if valid creds loaded scopes directly in memory when JSON omits them
    if not granted and active_token_file.is_file() and not status.get("token_corrupted"):
        try:
            info = load_token_dict(token_file)
            if info is not None:
                Credentials = _load_credentials_cls()
                c = Credentials.from_authorized_user_info(info, scopes=None)
                if c.scopes:
                    granted = sorted({str(s).strip() for s in c.scopes if str(s).strip()})
        except Exception as _dbg_exc:
            logging.getLogger("ShortsUploader").debug("youtube_auth.py:%d ignored %s", 1419, type(_dbg_exc).__name__)

    if verify_refresh and active_token_file.is_file() and status.get("configured") and not _is_strict_dry_run_isolation():
        try:
            info = load_token_dict(token_file)
            if info is not None:
                Credentials = _load_credentials_cls()
                Request = _load_auth_request_cls()
                c = Credentials.from_authorized_user_info(info, scopes=None)
                if c and not c.valid and c.expired and c.refresh_token:
                    c.refresh(Request())
                    save_token_json_str(token_file, c.to_json())
                    clear_oauth_error()
                    status["authorized"] = True
                    status["token_valid"] = True
                    status["token_expired"] = False
                    status["error"] = None
        except Exception as ref_err:
            try:
                RefreshError = _load_refresh_error_cls()
            except Exception:
                RefreshError = ()
            if isinstance(ref_err, RefreshError):
                code = "OAUTH_INVALID_GRANT" if "invalid_grant" in str(ref_err).lower() else "OAUTH_REFRESH_FAILED"
                msg = "YouTube OAuth token expired or revoked. Explicit re-authorization required."
                record_oauth_error(code, msg)
                status["authorized"] = False
                status["error"] = msg

    granted_set = set(granted)
    has_full_root = "https://www.googleapis.com/auth/youtube" in granted_set
    can_force_ssl = (YOUTUBE_FORCE_SSL_SCOPE in granted_set) or has_full_root
    has_upload_scope = YOUTUBE_UPLOAD_SCOPE in granted_set
    has_readonly_scope = YOUTUBE_READONLY_SCOPE in granted_set
    is_readonly_only = bool(status.get("authorized")) and has_readonly_scope and not has_upload_scope and not can_force_ssl

    can_upload = bool(status.get("authorized")) and (
        can_force_ssl
        or has_upload_scope
        or (not granted_set)  # legacy token without serialized scope array
    )
    can_read = bool(status.get("authorized")) and (
        can_force_ssl
        or has_readonly_scope
        or (not granted_set)
    )

    missing_scopes = [
        s for s in SCOPES
        if s not in granted_set and not has_full_root
    ]
    if can_force_ssl:
        missing_scopes = [s for s in missing_scopes if s != YOUTUBE_FORCE_SSL_SCOPE]

    if _LAST_OAUTH_ERROR:
        status["authorized"] = False
        status["error"] = _LAST_OAUTH_ERROR["message"]
        status["error_code"] = _LAST_OAUTH_ERROR["error_code"]
        can_upload = False
        can_read = False
        can_force_ssl_effective = False
        is_readonly_only = False
    elif status.get("token_corrupted"):
        status["authorized"] = False
        status["error_code"] = "OAUTH_TOKEN_CORRUPTED"
        can_upload = False
        can_read = False
        can_force_ssl_effective = False
        is_readonly_only = False
    else:
        status["error_code"] = None
        can_force_ssl_effective = bool(status.get("authorized")) and can_force_ssl

    has_stored_unverified = (
        bool(status.get("stored_credentials"))
        and not bool(status.get("authorized"))
        and not bool(_LAST_OAUTH_ERROR)
        and not bool(status.get("token_corrupted"))
    )
    reauth_required = bool(status.get("configured")) and (
        not bool(status.get("authorized"))
        or bool(_LAST_OAUTH_ERROR)
        or bool(status.get("token_corrupted"))
    )
    reauth_required_for_remote = bool(status.get("authorized")) and not can_force_ssl_effective

    if not status.get("configured"):
        auth_state = "not_configured"
        connection_label = "Not connected"
    elif _LAST_OAUTH_ERROR or status.get("token_corrupted"):
        auth_state = "revoked_or_expired"
        connection_label = "Reauthorization required"
    elif has_stored_unverified:
        auth_state = "stored_unverified"
        connection_label = "Authorization pending"
    elif not status.get("authorized"):
        auth_state = "not_authorized"
        connection_label = "Not connected"
    elif can_force_ssl_effective:
        auth_state = "full"
        connection_label = "Remote scheduling authorized"
    elif is_readonly_only:
        auth_state = "readonly"
        connection_label = "Read-only connected"
    elif can_upload:
        auth_state = "upload_authorized"
        connection_label = "Upload authorized"
    else:
        auth_state = "legacy_limited"
        connection_label = "Authorization pending"

    status.update({
        "auth_state": auth_state,
        "connection_label": connection_label,
        "revocation_confirmed": bool(_LAST_OAUTH_ERROR and _LAST_OAUTH_ERROR.get("revocation_confirmed")),
        "oauth_error_category": (_LAST_OAUTH_ERROR.get("error_category") if _LAST_OAUTH_ERROR else None),
        "is_readonly": bool(is_readonly_only),
        "verified_authorized": bool(status.get("authorized")),
        "granted_scopes": granted,
        "required_scopes": list(SCOPES),
        "missing_scopes": missing_scopes,
        "can_upload": bool(can_upload),
        "can_read": bool(can_read),
        "can_remote_schedule": bool(can_force_ssl_effective),
        "reauth_required": reauth_required,
        "reauth_required_for_remote": reauth_required_for_remote,
    })
    return status


def check_remote_schedule_capability(
    expected_channel_id: Optional[str] = None,
    oauth_status: Optional[Dict[str, Any]] = None,
) -> Tuple[bool, Optional[Dict[str, Any]]]:
    """
    Verifies without side effects whether remote YouTube schedule modification
    (videos.update with youtube.force-ssl) is currently authorized.
    """
    st = oauth_status if oauth_status is not None else get_oauth_status()
    if not st.get("configured"):
        return False, {
            "error_code": "OAUTH_NOT_CONFIGURED",
            "message": "YouTube OAuth client_secret.json is not configured.",
            "auth_required": True,
        }
    if st.get("error_code") in ("OAUTH_INVALID_GRANT", "OAUTH_REFRESH_FAILED"):
        return False, {
            "error_code": st["error_code"],
            "message": st.get("error") or "OAuth token revoked or expired; explicit re-authorization required.",
            "auth_required": True,
        }
    if not st.get("authorized"):
        return False, {
            "error_code": "OAUTH_NOT_AUTHORIZED",
            "message": "YouTube account is not authorized. Please sign in cleanly via Settings -> Re-authorize.",
            "auth_required": True,
        }
    if not st.get("can_remote_schedule"):
        return False, {
            "error_code": "OAUTH_SCOPE_UPGRADE_REQUIRED",
            "message": "Remote YouTube schedule editing requires the 'youtube.force-ssl' permission. Re-authorize your YouTube account to upgrade permissions.",
            "missing_scopes": st.get("missing_scopes") or [YOUTUBE_FORCE_SSL_SCOPE],
            "auth_required": True,
        }
    cur_ch = st.get("channel_id")
    if expected_channel_id and cur_ch and expected_channel_id != cur_ch:
        return False, {
            "error_code": "CHANNEL_MISMATCH",
            "message": f"Video belongs to channel {expected_channel_id}, but active OAuth channel is {cur_ch}.",
            "auth_required": False,
        }
    return True, None


_CHANNEL_REFRESH_LOCK = threading.Lock()
_CHANNEL_REFRESH_IN_FLIGHT = False
_CHANNEL_REFRESH_LAST_ATTEMPT = 0.0
_CHANNEL_REFRESH_STATE: Optional[str] = None
_CHANNEL_REFRESH_COOLDOWN_SEC = 30.0
_CHANNEL_CACHE_TTL_SEC = 1800.0
_CHANNEL_REFRESH_SHUTDOWN = False
_CHANNEL_GENERATION = 0


def request_channel_shutdown() -> None:
    """Signals any background channel-status refresh threads to detach cleanly."""
    global _CHANNEL_REFRESH_SHUTDOWN, _CHANNEL_GENERATION
    with _CHANNEL_REFRESH_LOCK:
        _CHANNEL_REFRESH_SHUTDOWN = True
        _CHANNEL_GENERATION += 1


def invalidate_channel_cache() -> None:
    """Invalidates cached channel metadata, bumps account generation, and resets refresh cooldown."""
    global _CHANNEL_REFRESH_IN_FLIGHT, _CHANNEL_REFRESH_LAST_ATTEMPT, _CHANNEL_REFRESH_STATE, _CHANNEL_GENERATION
    with _CHANNEL_REFRESH_LOCK:
        _CHANNEL_GENERATION += 1
        _CHANNEL_REFRESH_IN_FLIGHT = False
        _CHANNEL_REFRESH_LAST_ATTEMPT = 0.0
        _CHANNEL_REFRESH_STATE = None
    try:
        cache_file = get_channel_cache_file()
        if cache_file.exists():
            cache_file.unlink()
    except Exception as _dbg_exc:
        logging.getLogger("ShortsUploader").debug("youtube_auth.py:%d ignored %s", 1624, type(_dbg_exc).__name__)


def _background_channel_refresh_worker(my_gen: int) -> None:
    """Single-flight background worker to fetch YouTube channel info with generation ownership check."""
    global _CHANNEL_REFRESH_IN_FLIGHT, _CHANNEL_REFRESH_LAST_ATTEMPT, _CHANNEL_REFRESH_STATE
    try:
        with _CHANNEL_REFRESH_LOCK:
            if _CHANNEL_REFRESH_SHUTDOWN or my_gen != _CHANNEL_GENERATION or _is_strict_dry_run_isolation():
                return
        yt = get_youtube_client(interactive=False)
        with _CHANNEL_REFRESH_LOCK:
            if _CHANNEL_REFRESH_SHUTDOWN or my_gen != _CHANNEL_GENERATION:
                return
        get_authorized_channel(yt, expected_generation=my_gen)
        with _CHANNEL_REFRESH_LOCK:
            if not _CHANNEL_REFRESH_SHUTDOWN and my_gen == _CHANNEL_GENERATION:
                _CHANNEL_REFRESH_STATE = "connected"
    except Exception as exc:
        err_l = str(exc).lower()
        new_state = (
            "authorization_required"
            if ("invalid_grant" in err_l or "re-auth" in err_l or "revoked" in err_l or "expired" in err_l)
            else "temporarily_unavailable"
        )
        with _CHANNEL_REFRESH_LOCK:
            if not _CHANNEL_REFRESH_SHUTDOWN and my_gen == _CHANNEL_GENERATION:
                _CHANNEL_REFRESH_STATE = new_state
                _CHANNEL_REFRESH_LAST_ATTEMPT = time.monotonic()
    finally:
        with _CHANNEL_REFRESH_LOCK:
            if my_gen == _CHANNEL_GENERATION:
                _CHANNEL_REFRESH_IN_FLIGHT = False


def get_nonblocking_channel_status(
    oauth_status: Optional[Dict[str, Any]] = None,
) -> Tuple[Dict[str, str], str]:
    """
    Non-blocking channel status resolver for /api/status.
    Never performs synchronous OAuth/YouTube API network calls on the request thread.
    Returns (channel_info_dict, youtube_status_state).
    """
    global _CHANNEL_REFRESH_IN_FLIGHT, _CHANNEL_REFRESH_LAST_ATTEMPT, _CHANNEL_REFRESH_STATE
    if oauth_status is None:
        oauth_status = get_oauth_status()

    if not oauth_status.get("configured") or (
        not oauth_status.get("stored_credentials") and not oauth_status.get("authorized")
    ):
        return (
            {
                "channel_title": oauth_status.get("channel_title") or "YouTube Channel",
                "channel_id": oauth_status.get("channel_id") or "",
            },
            "disconnected",
        )

    if oauth_status.get("error_code") in ("OAUTH_INVALID_GRANT", "OAUTH_REFRESH_FAILED") or (
        not oauth_status.get("authorized") and oauth_status.get("reauth_required")
    ):
        cached = get_cached_channel_info()
        info = dict(cached) if cached else {
            "channel_title": oauth_status.get("channel_title") or "YouTube Channel",
            "channel_id": oauth_status.get("channel_id") or "",
        }
        return info, "authorization_required"

    cache_file = get_channel_cache_file()
    has_disk_cache = cache_file.is_file()
    cached = get_cached_channel_info()
    is_cache_stale = False
    if cached and has_disk_cache:
        cached_at = cached.get("cached_at")
        if isinstance(cached_at, (int, float)) and (time.time() - float(cached_at)) > _CHANNEL_CACHE_TTL_SEC:
            is_cache_stale = True
        else:
            return dict(cached), "connected"

    fallback_info = dict(cached) if cached else {
        "channel_title": oauth_status.get("channel_title") or "Authorized",
        "channel_id": oauth_status.get("channel_id") or "Active",
    }

    if _is_strict_dry_run_isolation() or _CHANNEL_REFRESH_SHUTDOWN:
        return fallback_info, "connected" if oauth_status.get("authorized") else "disconnected"

    now = time.monotonic()
    should_spawn = False
    spawn_gen = 0
    state = "connected" if is_cache_stale else "checking"
    with _CHANNEL_REFRESH_LOCK:
        if _CHANNEL_REFRESH_IN_FLIGHT:
            state = "connected" if is_cache_stale else "checking"
        elif _CHANNEL_REFRESH_STATE == "temporarily_unavailable" and (now - _CHANNEL_REFRESH_LAST_ATTEMPT) < _CHANNEL_REFRESH_COOLDOWN_SEC:
            state = "temporarily_unavailable"
        elif _CHANNEL_REFRESH_STATE == "authorization_required" and (now - _CHANNEL_REFRESH_LAST_ATTEMPT) < _CHANNEL_REFRESH_COOLDOWN_SEC:
            state = "authorization_required"
        else:
            _CHANNEL_REFRESH_IN_FLIGHT = True
            _CHANNEL_REFRESH_LAST_ATTEMPT = now
            _CHANNEL_REFRESH_STATE = "connected" if is_cache_stale else "checking"
            should_spawn = True
            spawn_gen = _CHANNEL_GENERATION
            state = _CHANNEL_REFRESH_STATE

    if should_spawn:
        t = threading.Thread(
            target=_background_channel_refresh_worker,
            args=(spawn_gen,),
            daemon=True,
            name="yt-channel-refresh",
        )
        t.start()

    return fallback_info, state


if __name__ == "__main__":
    sys.exit(main())
