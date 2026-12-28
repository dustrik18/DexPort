# DexPort Privacy Policy — DRAFT (Not Legally Reviewed)

> **Status:** DRAFT — Pending qualified legal review and owner identity details prior to public release. **Do not publish as final.**  
> **Brand:** DexPort (independently developed; not represented as a registered company)  
> **Official Contact & Privacy Email:** `dexport.support@gmail.com`  
> **Intended Minimum Age:** Strictly 18+ (adults only; DexPort is not intended for users under 18 years of age)  
> **Legal Entity / Postal Address / Jurisdiction / Grievance Officer:** *Pending owner completion (`OWNER_ACTIONS_REQUIRED.md`).*

## 1. Local-First Privacy Architecture
DexPort is a local-first Windows desktop application. DexPort operates **no** developer-run user database, **no** analytics, **no** tracking SDKs, **no** telemetry, and **no** automatic crash reporting.
- Upload queue, schedules, publishing planner templates, upload history, thumbnails, and rotating logs remain strictly local (`uploads.db`, configured media folders, `%LOCALAPPDATA%\DexPort\logs`).
- OAuth tokens (`token.dpapi` on fresh installs) and user-provided Gemini API keys (`gemini_key.dpapi`) are encrypted locally with Windows DPAPI for the current Windows user account. (Note: DPAPI protects against casual file inspection and other Windows users, **not** against malware or compromised Windows user accounts.)

## 2. Authorized Third-Party Interactions
DexPort transmits data only when you explicitly initiate the corresponding action:
- **YouTube Data API v3 (OAuth 2.0):** Uses minimum functional scopes (`youtube.upload`, `youtube.readonly`, `youtube.force-ssl` for remote rescheduling/unscheduling) to verify channel identity, upload videos, set visibility/scheduling/audience, and reconcile status.
- **Google Gemini API (user-provided API key):** When you grant consent and initiate metadata preparation/regeneration, the selected **MP4 video file** (plus audio, frames, and creator/game context) is uploaded to Google Gemini. No shared developer key or developer-operated proxy is used.
  - **Temporary File Cleanup & Retention:** DexPort requests immediate deletion of uploaded Files API files once analysis completes or exhausts retries (bounded 5-second timeout). If deletion fails due to network interruption, Google may retain uploaded Files API copies for up to 48 hours per Google's API lifecycle.
  - **Free-Tier vs Paid-Tier Terms:** Free-tier and paid-tier Google Gemini API accounts are subject to different Google data-processing and training terms. Review Google's current Gemini API terms before enabling consent.
  - **Revocable Consent:** You may disable Gemini upload consent anytime in **Settings → AI & Metadata**; manual metadata entry continues to work locally.
- **Distribution & Website Hosting:** Approved releases and the DexPort website are served separately via static hosting and GitHub Releases; standard web-server request logs on those hosts are governed by their respective providers' privacy policies.

## 3. Manual Diagnostics & Support
- Diagnostic JSON exports are generated locally, strictly redacted (OAuth tokens, API keys, personal emails, private metadata, videos, and unredacted personal paths excluded), and previewable before saving. **Nothing is transmitted automatically.**
- Emails to `dexport.support@gmail.com` or public GitHub Issues contain only information you voluntarily submit.

## 4. Disconnection, Revocation & Deletion
- **Local disconnect** removes local tokens and stops pending local uploads. It does **not** delete published videos and does **not** cancel videos already scheduled on YouTube's servers.
- **Full revocation:** Revoke DexPort's access separately in **Google Account → Security → Third-party apps & services**.
- **Uninstall & local data removal:** Uninstalling removes application binaries and prompts whether to keep (recommended) or delete `%LOCALAPPDATA%\DexPort` (settings, queue, history, logs, and local credentials). **Original videos and user-managed Pending/Uploaded/Failed/Rejected folders are never deleted.**
- Provider-side retention is governed by Google's Privacy Policy and YouTube API Services Terms.
