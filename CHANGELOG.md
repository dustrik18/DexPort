# Changelog

All notable changes to **DexPort** are documented in this file.

## [1.0.2] — Apple Pie (Patch 2) *(Draft Release)*

### Changed
- Unified thumbnail cache paths in `thumbnail_service.py` to use `DexPort` / `.DexPort`.
- Updated user-facing CLI and log branding in `automation.py` and `batch_scheduler.py` from `ShortsUploader` to `DexPort`.
- Removed unnecessary `shell=True` from the static `netstat -ano` call in `shutdown.py`.
- Added defensive `refresh_token` preservation in `youtube_auth.py` during OAuth token refresh.
- Explicitly included `paidProductPlacementDetails` (`hasPaidProductPlacement: False` unless supplied) in `videos().insert` requests in `youtube_upload.py`.
- Replaced 31 silent `except Exception: pass` blocks across `youtube_auth.py`, `youtube_upload.py`, `database.py`, `automation.py`, and `scheduler.py` with safe `DEBUG` logging (exception type and line context only).
- Refurbished repository documentation (`README.md`, `CHANGELOG.md`, `SECURITY.md`, `CONTRIBUTING.md`), issue/PR templates, headless URL allowlist tests, and lightweight CI workflow.

## [1.0.1] — Apple Pie (Patch 1)

### Security & Reliability
- Hardened `POST /api/system/open-external-url` with `urllib.parse.urlparse()` validation (HTTPS only, exact hostname allowlist, no userinfo/non-standard ports, blocks `mailto:`, `javascript:`, `file:`, and `authuser` including URL-encoded variants).
- Declared explicit 64-bit-safe `ctypes` `argtypes`/`restype` (`wintypes.HWND` / `wintypes.DWORD`) and added a single-shot `cleared` flag in the installer and uninstaller foreground helpers.
- Unified frozen PID file (`%LOCALAPPDATA%\DexPort\dashboard.pid`) and tempdir fallback log directory to `DexPort`, and removed the retired legacy dev database fallback check.

## [1.0.0] — Apple Pie

- Initial official Windows x64 release with PySide6/WebView2 desktop shell, per-user `%LOCALAPPDATA%\DexPort\` isolation, DPAPI token storage, branded Inno Setup installer/uninstaller, and Diagnostics panel.
