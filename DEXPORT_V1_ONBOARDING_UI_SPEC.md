# DexPort V1 — Public-User Onboarding UI Specification

> **Date:** 2026-12-24  
> **Implementation:** `#dexport-onboarding-modal` in [templates/index.html](file:///D:/YouTube/ShortsUploader/templates/index.html) backed by [onboarding_service.py](file:///D:/YouTube/ShortsUploader/onboarding_service.py) (`/api/onboarding/status`, `/api/onboarding/setup`).

## 1. Five-Step Flow
1. **Welcome:** Official DexPort identity and motto *"Your content, on autopilot!"*. States clearly: free forever, no DexPort account, default upload visibility **Private**.
2. **Video Folders:** User-selected working folder; backend creates canonical **`Pending` / `Uploaded` / `Failed` / `Rejected`** subfolders and runs a temporary write-permission probe (cleanup guaranteed).
3. **YouTube Account:** Neutral unauthorized state (no `@tanishyaps` / `Tanish` fallback). Directs users to `Settings → Connections` for their own OAuth Desktop client & channel authorization.
4. **Gemini API (Optional):** Masked password input saved directly to DPAPI via `/api/settings/gemini-key` (never logged, never stored in plaintext, never consumes quota on view).
5. **Consent & Complete:** Explicit unchecked-by-default checkbox disclosing that selected MP4 files are sent to Google Gemini API only when metadata preparation/regeneration is initiated. Setup cannot be marked complete until consent is explicitly accepted.

## 2. Canonical Folder Mapping & Compatibility
- Canonical runtime directories preserved without renaming: `Pending`, `Uploaded`, `Failed`, `Rejected` (maps directly to `get_pending_dir()`, `get_uploaded_dir()`, `get_failed_dir()`, `get_rejected_dir()`).
- Installer handoff: Installer lays down binaries + shortcuts without developer credentials; desktop app handles first-run onboarding once on launch.
