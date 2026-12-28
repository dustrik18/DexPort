# AGENTS.md — ShortsUploader / DexPort Engineering Guidelines

> **Scope:** `D:\YouTube\ShortsUploader`  
> **Baseline:** Stage 12.6B (`DexPort.exe`, Owner-Accepted Production Baseline `2026-12-15`, SHA-256 `5EDFC943D6B7EAFC529652045FFC3035F3BC1207AF12C7D6ECC33C0D42116622`, `BUILD_VERSION="11.3E.6.2"`)  
> **Handover Reference:** `docs/handover/DEXPORT_MASTER_HANDOVER.md`, `docs/handover/DEVELOPMENT_PROTOCOL.md`, `STAGE_11_3E_CLOSURE_REPORT.md`

These rules are mandatory for every AI assistant and contributor working in this repository.

---

## 1. Core Engineering Principles

Follow Andrej Karpathy's four principles on every task:

1. **Think Before Coding**
   - State assumptions explicitly before editing. If requirements or stage boundaries are ambiguous, stop and ask.
   - Inspect existing source code, schemas, and tests first; never guess symbol names, routes, or behavior.
2. **Simplicity First**
   - Write the minimum code needed to solve the problem cleanly. Avoid speculative abstractions, extra layers, or premature generalizations.
3. **Surgical Changes**
   - Touch only what the authorized task requires. Preserve unrelated comments, behavior, UI layouts, and passing tests.
4. **Goal-Driven Execution**
   - Define measurable success criteria upfront (exact tests, geometry/performance metrics, SHA-256 parity, isolated startup checks).
   - Claim completion only from observed tool output after the final edit.

---

## 2. Architecture Preservation

- **Preserve the Hybrid Desktop Stack:** PySide6 + Microsoft Edge WebView2 (`desktop_app.py`), threaded Flask/Werkzeug (`app.py`), single-file SPA (`templates/index.html`) with offline WOFF2 fonts & bundled Lucide SVGs (`static/`), and local SQLite `WAL` (`database.py`).
- **Reuse Existing Services:** Build on `database.py`, `settings_service.py`, `planner_service.py`, `activity_service.py`, `analytics_service.py`, `thumbnail_service.py`, `media_metadata.py`, `youtube_auth.py`, `youtube_upload.py`, `test_gemini.py`, and `folder_monitor.py`.
- **No Unnecessary Dependencies:** Do not introduce `psutil`, `Pillow`, `ffmpeg`, Node/npm toolchains, or external CDN assets.
- **No Duplicate Engines:** Never create parallel schedulers, upload workers, folder watchers, polling loops, or logging systems.
- **Backward Compatibility:** All SQLite schema changes must be additive and idempotent (`init_db`, `ensure_planner_schema`, `ensure_activity_schema`). Preserve all 27 `SETTING_SPECS` keys and existing user preferences.

---

## 3. Production Safety & Credential Protection

- **Protected Production Assets (Never Modify in Tests or Staging):**
  - `D:\YouTube\ShortsUploader\uploads.db` (`-wal`, `-shm`)
  - `D:\YouTube\ShortsUploader\.env` (`GEMINI_API_KEY`)
  - `D:\YouTube\ShortsUploader\client_secret.json`, `token.json`, and `%LOCALAPPDATA%\ShortsUploader\credentials\`
  - Media folders (`D:\YouTube\Pending`, `Uploaded`, `Failed`, `Rejected`) and `%LOCALAPPDATA%\ShortsUploader\window_state.ini`
- **Mandatory Test & Staging Isolation:**
  - Every test and staging launch must set `SHORTSUPLOADER_ISOLATED_TEST=1`, a temporary `SHORTSUPLOADER_DB_PATH`, temporary media/credential directories, a unique `SHORTSUPLOADER_SINGLE_INSTANCE_KEY`, and an ephemeral `SHORTSUPLOADER_PORT` (never `5000`).
  - Never detect tests using bare `"unittest" in sys.modules` (`googleapiclient` imports `unittest` at production runtime).
- **Secret Protection:**
  - Never print, log, commit, or export API keys, OAuth client secrets, access/refresh tokens, or `Authorization` headers. Maintain sanitization in `logger.py`, `activity_service.py`, and `settings_service.py` (`FORBIDDEN_CREDENTIAL_AND_ENV_KEYS`).
- **Explicit Owner Authorization Required For:**
  - Live Google OAuth flows, live YouTube uploads (`videos.insert`), rescheduling/unscheduling (`videos.update`), file deletions, or changing production `dry_run` / `auto_upload` settings.
- **Mandatory Security Review:**
  - Follow least-privilege principles and **never** silently expand OAuth permissions/scopes.
  - Any change involving OAuth authentication/authorization, credential/token storage, local Flask server exposure, API endpoints/external communications, file operations/input validation, or application packaging/distribution requires a dedicated security review.
  - **Pending Future Work:** A dedicated **pre-public-release security audit** is required before public distribution.
- **Backups & Safe Rollback:**
  - Create and retain a pre-deployment backup in `D:\YouTube\ShortsUploader\backups\` (prior `dist\ShortsUploader`, core source, online `sqlite3.Connection.backup()`, and SHA-256 manifest) before any deployment.
  - Rollbacks must restore **only** `dist\ShortsUploader` (`robocopy /MIR`). **Never** overwrite live `uploads.db`, credentials, or media folders during rollback.

---

## 4. Performance & Hardware Compatibility

- **Resource Discipline:** Target low CPU, RAM, GPU, and disk usage suitable for 8 GB RAM Windows laptops with integrated graphics (Intel Iris Xe / AMD Radeon), not only the owner's 16 GB i7-1355U.
- **No Wasteful Work:** Avoid continuous background polling, heavy CSS/SVG effects, unthrottled disk scans, or blocking operations on the GUI/Flask request threads.
- **Active Workload Responsiveness:** Preserve UI responsiveness, cancellation speed (`_safe_close_client()`), and upload/scheduler integrity under concurrent preparation and uploads.
- **Evidence-Based Claims:** Measure before/after CPU, RAM, startup time, or query latency before claiming improvements. Report untested hardware (e.g., 8 GB RAM, AMD/Radeon) honestly as untested.

---

## 5. Design Preservation

- **Freeze the Approved Classic UI:** Preserve the Stage 11.3D.5 Classic theme (`#0a0a0c` background, `#0e0e11` sidebar, `#141417` surfaces, `#e50914` bright-red accent, `#22c55e` green reserved for genuine healthy/success states), offline `Outfit` / `Plus Jakarta Sans` / `Inter` typography, Lucide icons, `20px` outer bottom spacing, `160ms` tab fade-in (`suTabPanelIn`), and the 8-column horizontal Settings navigation (`#settings-cat-nav`).
- **No Unauthorized Redesigns:** Do not alter approved tab layouts, introduce maroon/pink/purple accents, or enable `DexPort V2` (deferred to **Version 2**; requires explicit owner authorization).
- **Native WebView2 & Accessibility:** Verify visual changes in the **packaged native WebView2 staging executable** (not headless Chromium alone) across `100%`, `110%`, `125%`, and `150%` zoom and expanded/collapsed sidebar states.
- **Motion & Low Resource:** Respect `prefers-reduced-motion`, `reduced_motion`, `low_resource` mode (`body.reduced-motion`), and hidden/minimized window suspension (`body.su-window-hidden`).

---

## 6. Testing & Deployment Discipline

- **Regression Integrity:** Run all relevant regression and integration suites cleanly. Never weaken assertions, suppress exceptions, or bypass isolation guards to make tests pass.
- **Package & Identity Verification:**
  - Verify `ShortsUploader.exe`, `templates/index.html`, and `static/css/design-tokens.css` SHA-256 parity between release candidate and deployed bundle.
  - Verify `SENSITIVE_COUNT=0` (no `.env`, `token.json`, `client_secret.json`, or `uploads.db` in bundle).
  - Preserve `/api/health?detail=1` (`launch_id`, `build_version`) identity checks and `Cache-Control: no-store` on `GET /`.
- **Host Conflict Checks:** Verify `0` running `ShortsUploader*` processes and port `5000` free at the host level before and after builds, staging tests, and deployments.
- **5-Cycle Gate:** Run 5 consecutive isolated startup/shutdown cycles on every RC and deployed executable, confirming `exit_code == 0` and `port_5000_free == True`.
- **Three Separate Gates:** Keep **staging approval**, **production deployment**, and **manual owner production acceptance** strictly separate. Never launch the non-isolated production GUI from an agent runner.

---

## 7. Stage Management, Owner Approval Boundaries & Reporting

- **Owner Approval Boundaries:**
  - Roadmap inclusion does not constitute implementation approval.
  - Deferred features require explicit owner authorization.
  - Never automatically advance to subsequent stages.
  - Diagnosis and implementation must remain separate when the owner requests an investigation.
  - Never assume owner acceptance from automated test results.
- Work only within the explicitly authorized stage and substage; stop at the stage boundary.
- Keep `docs/handover/ROADMAP.md`, `docs/handover/HANDOVER.md`, `docs/handover/KNOWN_ISSUES.md`, and stage closure reports accurate.
- Every completion report must state: changed files, exact test/benchmark results, remaining risks/untested areas, exact PowerShell launch/staging commands, and next pending work.

---

## 8. Protected Roadmap

### VERSION 1

- **Stage 11.3E — Integration, Stability & Compatibility (Completed & Closed `2026-12-14`):**
  - Frozen pre-rebranding production baseline (`BUILD_VERSION="11.3E.6.2"`); physical 8 GB RAM / AMD hardware verification, separately authorized live YouTube mutations, 9 expired queue entries, final pre-public-release security audit, and post-rebranding cleanup inventory carried forward.
- **Stage 12 — Official DexPort Rebranding:**
  - Official textured logo and standalone application icon.
  - DexPort typography and product identity.
  - Motto: `"Your content, on autopilot!"`
  - Lightweight cinematic startup animation.
  - `DexPort.exe` and Windows identity migration.
  - Backward-compatible data and credential migration.
  - Preserve the approved **Classic** theme.

### VERSION 2 — Deferred

- Optional **DexPort V2** theme.
- **Stage 13 — Web Companion** (Desktop OAuth `http://localhost` via `InstalledAppFlow` must remain independent of any web companion).
- Future feature expansions.

> **Boundary:** Do **not** begin Version 2 planning or implementation until explicitly authorized by the owner.
