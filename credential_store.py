"""DexPort V1 Workstream A — Windows DPAPI Credential Storage Prototype.

Provides user-scoped encryption for sensitive local credentials (e.g. OAuth
access/refresh tokens) using native Win32 CryptProtectData / CryptUnprotectData
via ctypes, with zero external dependencies and atomic file writes.

IMPORTANT:
- This module is an isolated prototype & helper for V1 Workstream A.
- It NEVER touches, migrates, deletes, or overwrites production credentials
  unless explicitly invoked with a caller-supplied path.
- Threat model note: DPAPI protects credentials at rest against other Windows
  user accounts and offline disk inspection, NOT against arbitrary malware
  already executing with the same Windows user's privileges.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import json
import os
import tempfile
from pathlib import Path
from typing import Any, Dict, Tuple

DPAPI_UI_FORBIDDEN = 0x01
DPAPI_DESCRIPTION = "DexPortOAuthToken"
MAGIC_HEADER = b"DXPT_DPAPI_V1\n"


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [
        ("cbData", wt.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_char)),
    ]


def is_dpapi_available() -> bool:
    return os.name == "nt" and hasattr(ctypes, "windll") and hasattr(ctypes.windll, "crypt32")


def protect_bytes(raw_bytes: bytes, description: str = DPAPI_DESCRIPTION) -> bytes:
    """Encrypts bytes using Windows DPAPI scoped to the current Windows user."""
    if not isinstance(raw_bytes, (bytes, bytearray)):
        raise TypeError("raw_bytes must be bytes")
    if not is_dpapi_available():
        raise OSError("Windows DPAPI is not available on this platform.")
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32

    src = bytes(raw_bytes)
    buf = ctypes.create_string_buffer(src, len(src))
    in_blob = _DATA_BLOB(len(src), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    out_blob = _DATA_BLOB()
    if not crypt32.CryptProtectData(
        ctypes.byref(in_blob),
        description,
        None,
        None,
        None,
        DPAPI_UI_FORBIDDEN,
        ctypes.byref(out_blob),
    ):
        raise OSError(ctypes.get_last_error() or kernel32.GetLastError(), "CryptProtectData failed")
    try:
        return MAGIC_HEADER + ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


def unprotect_bytes(enc_bytes: bytes) -> bytes:
    """Decrypts bytes previously produced by protect_bytes()."""
    if not isinstance(enc_bytes, (bytes, bytearray)):
        raise TypeError("enc_bytes must be bytes")
    if not is_dpapi_available():
        raise OSError("Windows DPAPI is not available on this platform.")
    payload = bytes(enc_bytes)
    if payload.startswith(MAGIC_HEADER):
        payload = payload[len(MAGIC_HEADER) :]
    if not payload:
        raise ValueError("Empty encrypted payload")

    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32

    buf = ctypes.create_string_buffer(payload, len(payload))
    in_blob = _DATA_BLOB(len(payload), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    out_blob = _DATA_BLOB()
    if not crypt32.CryptUnprotectData(
        ctypes.byref(in_blob),
        None,
        None,
        None,
        None,
        DPAPI_UI_FORBIDDEN,
        ctypes.byref(out_blob),
    ):
        raise OSError(ctypes.get_last_error() or kernel32.GetLastError(), "CryptUnprotectData failed")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


def atomic_write_bytes(target_path: Path, data: bytes) -> None:
    """Writes bytes atomically in the same directory using temp file + os.replace()."""
    target = Path(target_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, str(target))
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def save_json_protected(target_path: Path, obj: Dict[str, Any]) -> None:
    raw = json.dumps(obj, separators=(",", ":"), sort_keys=True).encode("utf-8")
    enc = protect_bytes(raw)
    atomic_write_bytes(Path(target_path), enc)


def load_json_protected(target_path: Path) -> Dict[str, Any]:
    data = Path(target_path).read_bytes()
    dec = unprotect_bytes(data)
    parsed = json.loads(dec.decode("utf-8"))
    if not isinstance(parsed, dict):
        raise ValueError("Protected credential payload is not a JSON object.")
    return parsed


def migrate_plaintext_json_to_dpapi(
    src_plaintext: Path,
    dst_protected: Path,
    *,
    remove_legacy: bool = False,
) -> Tuple[bool, str]:
    """Idempotent, recoverable migration from plaintext JSON to DPAPI-protected file.

    1. If dst_protected already exists and decrypts cleanly, returns success without overwriting.
    2. Reads & validates src_plaintext JSON.
    3. Writes dst_protected atomically using DPAPI.
    4. Verifies decrypt roundtrip matches original JSON before optional legacy removal.
    5. Defaults remove_legacy=False so callers must explicitly opt into removing plaintext source.
    """
    src = Path(src_plaintext)
    dst = Path(dst_protected)

    if dst.is_file():
        try:
            load_json_protected(dst)
            return True, "already_migrated"
        except Exception as exc:
            return False, f"existing_protected_corrupt: {exc}"

    if not src.is_file():
        return False, "source_missing"

    try:
        original = json.loads(src.read_text(encoding="utf-8"))
        if not isinstance(original, dict):
            return False, "source_invalid_json_object"
    except Exception as exc:
        return False, f"source_unreadable: {exc}"

    try:
        save_json_protected(dst, original)
        verified = load_json_protected(dst)
        if verified != original:
            try:
                dst.unlink(missing_ok=True)
            except OSError:
                pass
            return False, "roundtrip_verification_mismatch"
    except Exception as exc:
        return False, f"dpapi_write_failed: {exc}"

    if remove_legacy:
        try:
            src.unlink(missing_ok=True)
        except OSError as exc:
            return True, f"migrated_but_legacy_removal_failed: {exc}"

    return True, "migrated_verified"
