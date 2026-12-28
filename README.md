<div align="center">

<img src="docs/DexPort_Logo_HighRes.png" alt="DexPort" width="420">

**Desktop YouTube upload & workflow manager for Windows**

![Version](https://img.shields.io/badge/version-1.0.1-blue?style=flat-square)
![Codename](https://img.shields.io/badge/codename-Apple%20Pie-orange?style=flat-square)
![Platform](https://img.shields.io/badge/platform-Windows%20x64-0078D6?style=flat-square&logo=windows)
![Python](https://img.shields.io/badge/python-3.14.5-3776AB?style=flat-square&logo=python&logoColor=white)
![Status](https://img.shields.io/badge/status-active-brightgreen?style=flat-square)

</div>

---

## Overview

**DexPort** is a Windows desktop application built with Python, Flask, and PySide6 (WebView2) for managing YouTube uploads, workspaces, and diagnostics from a clean native interface. Each user account maintains isolated local data and OAuth credentials so environments stay separated and secure.

**Current Release:** `v1.0.1` — *Apple Pie*

---

## Key Features

- **Native Desktop Shell:** Built with PySide6 and bundled WebView2 runtime (`qtwebview_webview2.dll`) for a responsive, self-contained Windows experience.
- **Branded Installer & Uninstaller:** Custom Inno Setup installer (`DexPort-Setup-v1.0.1-x64.exe`) and uninstaller with reliable foreground window focus management (`AttachThreadInput` cleanup and `HWND_NOTOPMOST` handling).
- **Per-User Data Isolation:** Stores local application databases and state under `%LOCALAPPDATA%\DexPort\`.
- **Built-in Diagnostics:** Dedicated Settings → Diagnostics view for quick environment and release-note checks.
- **Security-First Defaults:** Strict `.gitignore` boundaries keep OAuth credentials, `.env` files, tokens, and SQLite databases out of version control.

---

## Release Downloads & Verification

The latest release (`v1.0.1` — *Apple Pie*) is built locally as a standalone Windows x64 installer:

| Artifact | Size | SHA-256 |
| :--- | :--- | :--- |
| `DexPort-Setup-v1.0.1-x64.exe` | `147,738,953` bytes | `80E53CB1AC9785EB3B60590C8BD81EEEDD95C208D02F8CAC7157F6D9630E2ECF` |

To verify the installer checksum in PowerShell:

```powershell
Get-FileHash .\DexPort-Setup-v1.0.1-x64.exe -Algorithm SHA256
```