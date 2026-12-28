<div align="center">
 
<img src="docs/DexPort_Logo_HighRes.png" alt="DexPort logo" width="420">
 
**Your content, on autopilot.**<br>
A desktop YouTube upload and workflow manager for Windows.
 
[![Release](https://img.shields.io/badge/release-v1.0.1%20Apple%20Pie-orange?style=flat-square)](https://github.com/dustrik18/DexPort/releases/latest)
![Platform](https://img.shields.io/badge/platform-Windows%20x64-0078D6?style=flat-square)
![Python](https://img.shields.io/badge/python-3.14-3776AB?style=flat-square&logo=python&logoColor=white)
 
[**Download for Windows**](https://github.com/dustrik18/DexPort/releases/latest) · [Release notes](https://github.com/dustrik18/DexPort/releases) · [Report a bug](https://github.com/dustrik18/DexPort/issues)
 
</div>
 
<p align="center">
  <img src="docs/screenshot.png" alt="DexPort dashboard" width="800">
</p>

## Overview
 
DexPort lets you manage YouTube uploads, workspaces and diagnostics from one native desktop window. Each user account keeps its own local data and OAuth credentials.
 
**Current release:** `v1.0.1` – *Apple Pie*
 
## Features
 
- **YouTube workflow management:** handle uploads and workspaces in one place.
- **Native desktop app:** built with PySide6, with the WebView2 runtime bundled.
- **Per-user data isolation:** databases and app state stay in `%LOCALAPPDATA%\DexPort\`.
- **Built-in diagnostics:** check your environment and release notes under Settings → Diagnostics.
- **Installer included:** install and uninstall with DexPort's own branded setup.
 
## Installation
 
1. Download `DexPort-Setup-v1.0.1-x64.exe` from the [latest release](https://github.com/dustrik18/DexPort/releases/latest).
2. Run the installer and follow the prompts.
3. Launch DexPort.
 
### Verify your download
 
```powershell
Get-FileHash .\DexPort-Setup-v1.0.1-x64.exe -Algorithm SHA256
```
 
The hash should match:
 
```
80E53CB1AC9785EB3B60590C8BD81EEEDD95C208D02F8CAC7157F6D9630E2ECF
```
 
## Tech Stack
 
Python · Flask · PySide6 · WebView2 · SQLite · Inno Setup
 
## Security
 
OAuth credentials, `.env` files, tokens and SQLite databases are excluded from version control through `.gitignore`.
 
## Author
 
**Dustrik** · [GitHub](https://github.com/dustrik18)
 
