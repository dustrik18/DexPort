"""
logger.py - Centralized Logging for ShortsUploader with IST Timestamps

Logs to console and a rotating log file in D:\\YouTube\\ShortsUploader\\logs\\uploader.log.
All timestamps are rendered in Indian Standard Time (IST, UTC+05:30).
Automatically scrubs API keys, tokens, and secret strings from log messages.
"""

import logging
import os
import re
import sys
import tempfile
from datetime import datetime, timezone, timedelta
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Optional

IST = timezone(timedelta(hours=5, minutes=30), name="IST")
DEV_PROJECT_DIR = Path(r"D:\YouTube\ShortsUploader")


def _is_isolated_mode() -> bool:
    return (
        os.environ.get("SHORTSUPLOADER_ISOLATED_TEST") == "1"
        or os.environ.get("SHORTSUPLOADER_STRICT_ISOLATION") == "1"
    )


def _is_safe_isolated_dir(raw: str) -> Optional[Path]:
    cleaned = str(raw or "").strip()
    if not cleaned or ".." in cleaned.replace("/", "\\").split("\\"):
        return None
    p = Path(cleaned)
    if not p.is_absolute():
        return None
    cur = p
    seen = set()
    while str(cur) not in seen:
        seen.add(str(cur))
        try:
            st = os.lstat(str(cur))
            if cur.is_symlink() or (getattr(st, "st_file_attributes", 0) & 0x400):
                return None
        except FileNotFoundError:
            pass
        except OSError:
            return None
        if cur.parent == cur:
            break
        cur = cur.parent
    prod_canon = os.path.normcase(os.path.normpath(os.path.realpath(str(DEV_PROJECT_DIR))))
    canon = os.path.normcase(os.path.normpath(os.path.realpath(str(p))))
    if canon == prod_canon or canon.startswith(prod_canon + os.sep):
        return None
    return Path(os.path.realpath(str(p)))


def get_log_dir() -> Path:
    """Returns the persistent logs directory outside PyInstaller bundle.

    In isolated/strict-isolation mode, NEVER writes to D:\\YouTube\\ShortsUploader\\logs
    or the real host %LOCALAPPDATA%. Resolves inside SHORTSUPLOADER_DATA_DIR\\logs,
    the isolated DB parent\\logs, or a dedicated temp isolation directory.
    """
    if _is_isolated_mode():
        data_override = os.environ.get("SHORTSUPLOADER_DATA_DIR", "").strip()
        if data_override:
            safe_data = _is_safe_isolated_dir(data_override)
            if safe_data is None:
                raise RuntimeError("SHORTSUPLOADER_DATA_DIR is unsafe or points inside protected production directory.")
            log_dir = safe_data / "logs"
            log_dir.mkdir(parents=True, exist_ok=True)
            return log_dir
        db_override = os.environ.get("SHORTSUPLOADER_DB_PATH", "").strip()
        if db_override:
            safe_db_parent = _is_safe_isolated_dir(str(Path(db_override).parent))
            if safe_db_parent is None:
                raise RuntimeError("SHORTSUPLOADER_DB_PATH parent is unsafe or resolves inside protected production directory.")
            log_dir = safe_db_parent / "logs"
            log_dir.mkdir(parents=True, exist_ok=True)
            return log_dir
        raw_fallback = str(Path(tempfile.gettempdir()) / "DexPort_Isolated_Logs")
        safe_fallback = _is_safe_isolated_dir(raw_fallback)
        if safe_fallback is None:
            raise RuntimeError("Isolated fallback log directory is unsafe or resolves inside protected production directory.")
        safe_fallback.mkdir(parents=True, exist_ok=True)
        return safe_fallback

    # In development or if dev logs folder is accessible, log to D:\YouTube\ShortsUploader\logs
    dev_dir = DEV_PROJECT_DIR / "logs"
    if not getattr(sys, "frozen", False) and dev_dir.parent.is_dir():
        try:
            dev_dir.mkdir(parents=True, exist_ok=True)
            return dev_dir
        except Exception:
            pass

    # When packaged (frozen) or if dev_dir cannot be created, use AppData
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        appdata_log_dir = Path(local_app_data) / "DexPort" / "logs"
    else:
        appdata_log_dir = Path.home() / ".dexport" / "logs"

    try:
        appdata_log_dir.mkdir(parents=True, exist_ok=True)
        return appdata_log_dir
    except Exception:
        pass

    # Safe fallback to tempdir
    temp_log_dir = Path(tempfile.gettempdir()) / "ShortsUploader" / "logs"
    try:
        temp_log_dir.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    return temp_log_dir


LOG_DIR = get_log_dir()
LOG_FILE = LOG_DIR / "uploader.log"

# Patterns to redact from logs: (compiled_regex, replacement)
SENSITIVE_PATTERNS = [
    (re.compile(r"AIza[0-9A-Za-z\-_]{35,}"), "[REDACTED_SECRET]"),
    (re.compile(r"ya29\.[0-9A-Za-z\-_]+"), "[REDACTED_SECRET]"),
    (re.compile(r"1//[0-9A-Za-z\-_]{10,}"), "[REDACTED_SECRET]"),
    (re.compile(r"(?i)(Authorization\s*:\s*Bearer\s+)[^\s\"']+"), r"\1[REDACTED]"),
    (re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9\-._~+/]{12,}=*"), r"\1[REDACTED]"),
    (re.compile(r"(?i)(X-Goog-Api-Key\s*[:=]\s*)[^\s\"']+"), r"\1[REDACTED]"),
    (re.compile(r"(?i)([?&](?:key|api_key|access_token|refresh_token|client_secret|token|authorization)=)[^&\s\"'#]+"), r"\1[REDACTED]"),
    (re.compile(r'(?i)("(?:access_token|refresh_token|id_token|client_secret|client_id|api_key|gemini_api_key|secret|password|token|authorization|cookie)"\s*:\s*)"[^"]*"'), r'\1"[REDACTED]"'),
    (re.compile(r"(?i)(?<![?&])((?:GEMINI_API_KEY|YOUTUBE_API_KEY|OAUTH_TOKEN|ACCESS_TOKEN|REFRESH_TOKEN|CLIENT_SECRET)\s*[=:]\s*)[^\s\"']+"), r"\1[REDACTED]"),
    (re.compile(r"(?i)([A-Z]:[\\/]Users[\\/])[^\\/\"':\r\n]+"), r"\1[USER]"),
]


def redact_sensitive_info(message: str) -> str:
    """Scrubs API keys, OAuth tokens, auth headers, query params, JSON secrets, and user profile paths."""
    redacted = str(message)
    for pattern, repl in SENSITIVE_PATTERNS:
        redacted = pattern.sub(repl, redacted)
    return redacted


class ISTFormatter(logging.Formatter):
    """Custom logging formatter that renders timestamps in Indian Standard Time (IST)."""

    def formatTime(self, record, datefmt=None):
        dt = datetime.fromtimestamp(record.created, tz=timezone.utc).astimezone(IST)
        if datefmt:
            return dt.strftime(datefmt)
        return dt.strftime("%Y-%m-%d %H:%M:%S IST")

    def format(self, record):
        original = super().format(record)
        return redact_sensitive_info(original)


def setup_logger(name: str = "ShortsUploader", level: int = logging.INFO) -> logging.Logger:
    """Configures and returns the application logger."""
    logger = logging.getLogger(name)
    if logger.handlers:
        return logger

    logger.setLevel(level)

    formatter = ISTFormatter(
        fmt="[%(asctime)s] [%(levelname)s] [%(name)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S IST",
    )

    # 1. Console Handler
    console_handler = logging.StreamHandler()
    console_handler.setFormatter(formatter)
    console_handler.setLevel(level)
    logger.addHandler(console_handler)

    # 2. Rotating File Handler (5 MB max, 5 backup copies)
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(
            filename=str(LOG_FILE),
            maxBytes=5 * 1024 * 1024,
            backupCount=5,
            encoding="utf-8",
        )
        file_handler.setFormatter(formatter)
        file_handler.setLevel(level)
        logger.addHandler(file_handler)
    except (PermissionError, OSError):
        # Gracefully continue with console handler if log file cannot be opened (e.g., restricted or test environment)
        pass

    logger.propagate = False
    return logger


# Default application logger instance
logger = setup_logger()
