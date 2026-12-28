# DexPort — Third-Party Software Notices & License Inventory

> **Date:** 2026-12-25 · Full upstream license texts are bundled inside the application's `LICENSES/` folder and summarized in `THIRD_PARTY_NOTICES.txt`.

## 1. Core Packaged Components

| Component | Installed Version | Primary Purpose |
|---|---|---|
| `PySide6_Essentials` / `PySide6_Addons` | `6.12.0` | Native Qt desktop shell & WebView2 host (LGPL v3.0) |
| `Flask` / `Werkzeug` / `Jinja2` | `3.1.3` / `3.1.9` / `3.1.6` | Loopback HTTP backend & templating (BSD-3-Clause) |
| `google-genai` | `3.6.1` | Google Gemini metadata generation SDK (Apache-2.0) |
| `google-api-python-client` | `2.202.0` | YouTube Data API v3 client (Apache-2.0) |
| `google-auth` / `google-auth-oauthlib` | `2.63.0` / `1.5.0` | Google OAuth 2.0 flow & token refresh (Apache-2.0) |
| `cryptography` | `50.0.2` | Cryptographic primitives (Apache-2.0 / BSD-3-Clause) |
| `pydantic` | `2.14.4` | Structured validation (MIT) |
| `python-dotenv` | `1.2.4` | Local configuration loader (BSD-3-Clause) |
| `pyinstaller` | `6.22.3` | Windows x64 application bundling |
| `requests` / `urllib3` / `websockets` | `2.34.2` / `2.8.0` / `17.4` | HTTP & WebSocket transport |

## 2. Native Libraries, Fonts & Icons

| Component | Version / Source | Notes |
|---|---|---|
| OpenSSL (`libcrypto-3.dll`, `libssl-3.dll`) | `3.0.20` | Apache License 2.0 (`LICENSES/native/Apache-2.0-OpenSSL-3.0.txt`) |
| SQLite (`sqlite3.dll`) | `3.50.4.0` | Public Domain |
| CPython Runtime | `3.14.5` | PSF License (`LICENSES/runtime/CPython-3.14.5-LICENSE.txt`) |
| Inter / Outfit / Plus Jakarta Sans Fonts | Bundled WOFF2 | SIL Open Font License 1.1 |
| Lucide Icons | Bundled SVGs | ISC License |
| Inno Setup | `6.7.3` | Installer engine (`LICENSES/tools/InnoSetup-6.7.3-LICENSE.txt`) |
| FFmpeg | Not bundled | Optional external tool |

## 3. Excluded Components & Full License Texts

Unused `Qt6VirtualKeyboard.dll`, `qtvirtualkeyboardplugin.dll`, and `qtwebview_webengine.dll` are excluded from the DexPort distribution. Verbatim GNU LGPL v3.0, GNU GPL v3.0, and Apache License 2.0 texts are bundled inside `LICENSES/native/`.

*Note:* Provenance verification for `opengl32sw.dll` (software OpenGL fallback) and Microsoft VC++ runtime redistributables (`14.42` / `14.44`) remains open prior to public V1.0.0 release.
