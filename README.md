<div align="center">

<img src="docs/DexPort_Logo_HighRes.png" alt="DexPort logo" width="420">

**Your content, on autopilot.**<br>
A Windows x64 desktop YouTube upload and workflow manager built with Python, Flask, and PySide6 (WebView2).

![Release](https://img.shields.io/badge/release-v1.0.2%20Apple%20Pie-orange?style=flat-square)
![Platform](https://img.shields.io/badge/platform-Windows%20x64-0078D6?style=flat-square)
![Python](https://img.shields.io/badge/python-3.14-3776AB?style=flat-square&logo=python&logoColor=white)

[Releases](https://github.com/dustrik18/DexPort/releases) · [Changelog](CHANGELOG.md) · [Security](SECURITY.md) · [Report a bug](https://github.com/dustrik18/DexPort/issues)

</div>

<p align="center">
  <img src="docs/screenshot.png" alt="DexPort dashboard" width="800">
</p>

## Overview

DexPort lets you prepare, schedule, and manage YouTube Shorts uploads, media workspaces, and diagnostics from one native Windows desktop window. Each Windows user keeps isolated local data and DPAPI-protected OAuth credentials under `%LOCALAPPDATA%\DexPort\`.

**Current release:** `v1.0.2` — *Apple Pie* (Patch 2) *(currently staged as a draft GitHub Release)*

## Features

- **YouTube Shorts workflow management:** manage upload queues, metadata, scheduling, and workspace folders in one place.
- **Native desktop shell:** PySide6 window with bundled WebView2 integration (`qtwebview_webview2.dll`) and reliable foreground focus handling.
- **Per-user data isolation:** SQLite database, PID file, thumbnail cache, and logs stay under `%LOCALAPPDATA%\DexPort\`.
- **DPAPI credential protection:** fresh installs store YouTube OAuth tokens in Windows DPAPI-protected `token.dpapi` (no silent plaintext fallback).
- **Safe external link launcher:** `POST /api/system/open-external-url` strictly allowlists HTTPS Google endpoints and blocks `mailto:`, `javascript:`, `file:`, and `authuser` parameters.
- **Built-in diagnostics:** inspect local environment health, logs, and bundled legal/license notices under **Settings → Diagnostics**.
- **Branded Windows setup & uninstall:** custom Inno Setup installer and frameless WebView2 uninstaller.

## Installation

> **Note:** `v1.0.2` is currently staged as a **draft** release on GitHub (`dustrik18/DexPort`). Once published, download from the [Releases](https://github.com/dustrik18/DexPort/releases) page.

1. Download `DexPort-Setup-v1.0.2-x64.exe` (`147,737,474` bytes).
2. *(Recommended)* Verify the SHA-256 checksum before running (see below).
3. Run the installer and follow the prompts.
4. Launch **DexPort** (requires Windows 10/11 64-bit and Microsoft Edge WebView2 Runtime).

### Verify your download

```powershell
Get-FileHash .\DexPort-Setup-v1.0.2-x64.exe -Algorithm SHA256
```

Expected SHA-256 hash:

```text
EE3AD03B95E78688D743111B979F0ACA53EF9EE5ECFE22691CE6ACD17AFF8912
```

## Developer Setup

```powershell
# 1. Create and activate a Python 3.14 virtual environment
py -3.14 -m venv .venv
.\.venv\Scripts\Activate.ps1

# 2. Install pinned dependencies
python -m pip install -r requirements_freeze.txt

# 3. Run headless unit tests (no live API calls)
$env:PYTHONPATH = (Get-Location).Path
python tests\test_installer_bridge_security.py
python tests\test_workspace_browse_and_reminder.py
python tests\test_open_external_url.py

# 4. Syntax check core modules
python -m py_compile app.py database.py youtube_auth.py youtube_upload.py shutdown.py
```

*Packaging (`PyInstaller` + `Inno Setup 6`) uses `DexPort.spec`, `DexPort_Installer_v1.0.2.spec`, `DexPort_Uninstaller_v1.0.2.spec`, and `installer/DexPort_InnoSetup_v1.0.2.iss`.*

## Tech Stack

Python · Flask · PySide6 (QtWebView / WebView2) · SQLite (WAL) · Google API Client · Google GenAI SDK · PyInstaller · Inno Setup

## Security & Support

- OAuth credentials, `.env` files, DPAPI tokens, and SQLite databases are excluded from version control via `.gitignore`.
- Report security issues privately following [SECURITY.md](SECURITY.md) — **do not open public issues for vulnerabilities**.
- General support: `dexport.support@gmail.com`

## Author

**Dustrik** · [GitHub](https://github.com/dustrik18)
