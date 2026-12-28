# DexPort Privacy Policy

> **DRAFT — PENDING OWNER REVIEW AND APPLICABLE LEGAL/COMPLIANCE VERIFICATION**  
> **Document Version:** `1.3-draft` · **Effective Date:** Pending public release · **Contact:** `dexport.support@gmail.com`  
> **Operator:** DexPort (independent software developer; legal name and additional statutory disclosures will be supplied only where legally required prior to public release).

---

## 1. Local-First Architecture & Media Handling

DexPort is a Windows desktop application that manages your video queue, schedules, upload history, preferences, and application logs **locally on your computer**.

- **No developer-operated cloud storage:** DexPort does not operate developer-hosted servers to store your videos, credentials, or personal data.
- **Direct authorized transfers only:** When you enable optional integrations, DexPort transmits selected video files directly from your computer to **YouTube** (for uploads and scheduling you approve) or to **Google's Gemini API** (when you request optional AI metadata analysis).
- **Zero telemetry:** DexPort does not run automatic analytics, behavioral tracking, advertising trackers, or background crash reporting.
- **Original local media protected:** Your original video files and media folders remain on your PC and are never automatically deleted by DexPort.
- **Other external interactions:** Visiting the official DexPort website, downloading releases from GitHub Releases, voluntary update checks (only when configured), and voluntarily emailing `dexport.support@gmail.com` involve those respective third-party services under their own terms and privacy policies.

---

## 2. Data Categories, Purposes & Storage

| Category | Examples | Storage Location | Purpose |
| --- | --- | --- | --- |
| **User-provided data** | Manual titles, descriptions, creator/game tags, preferred release times, media folder paths | Local SQLite database | Organize and prepare your publishing workflow |
| **Local operational records** | Queue states, schedules, activity events, application logs | Local database & log folder | Operate scheduling, progress tracking, and local troubleshooting |
| **Local duplicate-prevention hashes** | Locally computed SHA-256 fingerprint of imported video files | Local database (separate from API data) | Help prevent accidental duplicate uploads |
| **Google/YouTube API-derived data** | Authorized channel identity, cached avatar, remote upload/publishing status, synchronization timestamps, remote schedule errors | Local database & cache | Display accurate channel/upload status and verify scheduled releases |
| **Credentials & tokens** | Google OAuth tokens/client configuration, Gemini API key | Windows DPAPI-protected local storage | Authenticate requests you authorize |
| **Optional diagnostic exports** | Sanitized system summary, error codes, queue health counts | Local file created only when you export | Voluntary troubleshooting shared manually by you |

---

## 3. Google & YouTube API Services Disclosures

DexPort connects to YouTube API Services only after you explicitly authorize your Google account.

- **YouTube Terms of Service:** By using DexPort's YouTube API features, you agree to be bound by the [YouTube Terms of Service](https://www.youtube.com/t/terms).
- **Google Privacy Policy:** Google's collection and processing of your data is governed by the [Google Privacy Policy](https://policies.google.com/privacy).
- **Manage or Revoke Permissions:** You may review or revoke DexPort's access at any time via [Google Account Security Permissions](https://security.google.com/settings/security/permissions).

### Access, Use, Storage, Sharing & Deletion
- **What is accessed:** Authorized channel identity and the upload/management permissions required to upload, schedule, and reconcile videos you approve.
- **How it is used:** Exclusively for publishing, scheduling, and status-verification actions you authorize inside DexPort. DexPort does not sell Google user data, use it for advertising, or transfer it to unrelated third parties.
- **Local deletion vs. YouTube data:** Clearing local history, disconnecting locally, or uninstalling DexPort **does not delete published videos or data stored on YouTube**. Manage or delete YouTube videos directly in YouTube Studio.
- **Scheduled releases warning:** Disconnecting locally or revoking access does **not** automatically cancel releases already scheduled on YouTube's servers; those releases may still publish unless changed in YouTube Studio.

### API Data Retention & Revocation Deadlines
Consistent with YouTube API Services Developer Policies (Sections III.D and III.E):
- **Client-initiated revocation or direct user deletion request:** Stored user-authorized API data is deleted as soon as reasonably practicable and **no later than 7 calendar days**.
- **External revocation (via Google security settings) or expired access:** Stored API data is deleted **within 30 calendar days**.
- **Normal API data refresh/deletion:** Cached or stored YouTube API-derived data is refreshed or deleted **within 30 calendar days**.
- **How DexPort enforces this (provider deadlines vs. offline limitations):** DexPort runs automatic retention checks at startup and periodically (every 6 hours) while running to scrub expired or revoked API-derived fields and channel/avatar caches, while preserving locally generated duplicate-prevention hashes and user-edited local fields. Local provisional retention preferences do not override these deadlines. **Offline enforcement limitation:** Because DexPort is a local-first desktop application with no developer-run background servers, automated checks cannot execute while your computer is powered off or DexPort is closed; overdue checks run automatically the next time DexPort launches. **Revocation vs. ambiguous `invalid_grant`:** Only confirmed user revocation (`OAUTH_USER_REVOKED`) triggers the 7-day retention scrub clock; an ambiguous `invalid_grant` error from Google (which may also result from Testing-mode expiry, password change, or token limits) triggers reauthorization without falsely marking confirmed user revocation, and the 30-day expiry/refresh rule applies safely.

---

## 4. Google Gemini AI Disclosures (Bring-Your-Own Key)

AI metadata generation is **optional** and requires your own Gemini API key and explicit consent. Manual metadata editing remains available without AI.

- **Official Terms & Policies:** Review the [Gemini API Additional Terms of Service](https://ai.google.dev/gemini-api/terms), [Gemini Files API Documentation](https://ai.google.dev/gemini-api/docs/files), and [Gemini API Usage Policies](https://ai.google.dev/gemini-api/docs/usage-policies).
- **What is transmitted:** When you request metadata preparation or regeneration, DexPort uploads the selected video file (including visual frames and audio) via the Gemini Files API, sends your prompts/context instructions and relevant metadata to Google's Gemini API, and requests deletion of the temporary remote file after analysis completes.
- **Identifiable content & sensitive data:** Videos may contain identifiable faces, voices, usernames, or other personal information. **Do not submit sensitive, confidential, or personal information to unpaid Gemini services.** DexPort cannot automatically verify whether a user-supplied video contains personal or confidential content; you are responsible for ensuring lawful rights and tier suitability.
- **Unpaid vs. Paid Services:**
  - **Unpaid services:** Google may use prompts, uploaded files, and outputs to improve Google products and services, including review by human annotators (disconnected from accounts/keys prior to review).
  - **EEA, UK, and Switzerland:** Under Google's terms, API clients made available to users in the European Economic Area, United Kingdom, or Switzerland must use **paid services** (or otherwise meet Google's applicable regional requirements); those regions are subject to paid-tier data-protection terms where eligible.
  - **Paid services:** Google states inputs and outputs are not used to train models, though prompts, context, and outputs may still be retained for **up to 55 days** for safety, abuse monitoring, and legal compliance.
- **File storage & deletion:** Google automatically deletes Files API uploads after **48 hours** (unless deleted sooner by DexPort or you).
- **Age & professional/business-use restrictions:** Under Google's Gemini API Additional Terms of Service, users must be **18 years of age or older**, and API clients must not be directed toward or likely to be accessed by users under 18. Gemini outputs are AI-generated suggestions and **must not be used for medical, legal, financial, clinical, or safety-critical professional advice or automated high-stakes decisions**. Business or commercial users remain independently responsible for ensuring their Gemini API billing tier, data-processing terms, and regional eligibility comply with Google's current terms. Consent inside DexPort **cannot override** Google's terms.
- **Billing & quotas:** API usage, quotas, and potential charges are billed directly to your own Google API account. DexPort provides no shared or developer-funded keys and cannot guarantee free-tier access.
- **Withdrawing consent:** Withdrawing consent in **Settings → Storage & Data → Privacy & Data** immediately blocks new, queued, and background Gemini requests in DexPort. It **cannot recall** data already transmitted to Google prior to withdrawal.
- **Failure handling:** If AI analysis fails, is rate-limited, or returns invalid output, DexPort isolates the affected clip for retry, manual editing, or skipping and does not silently publish failed or fabricated metadata.

---

## 5. Diagnostics & Support Email Handling

- **Local generation & redaction:** Diagnostic reports are generated only when you request them, redacted locally before saving, and available for inspection before export. **Nothing is transmitted automatically.**
- **Included:** Application version, Windows version, basic runtime/dependency status, sanitized error codes, and queue/scheduler health counts.
- **Excluded by design:** OAuth tokens, Gemini API keys, personal email addresses (other than the official support address), unredacted personal file paths, original videos, thumbnails, and private titles or metadata.
- **Voluntary support emails:** Emails or reports sent to `dexport.support@gmail.com` are accessed solely by the developer for troubleshooting, deleted **within 30 days of issue resolution** unless longer retention is legally required (earlier deletion requests are honored where applicable), never sold/published/used for DexPort AI training without explicit consent, and retain only anonymized technical findings where appropriate. Because support uses Gmail, processing and backup retention are also subject to Google's mail infrastructure policies.

---

## 6. Local Data Retention & Your Controls

Inside **Settings → Storage & Data → Privacy & Data**, you can:
- **Inspect & edit:** Inspect and update consent flags, preferred retention days, media folder paths, and manual video metadata directly inside DexPort.
- **Export (implemented controls only):** Export redacted diagnostic reports (`Settings → Diagnostics → Export Diagnostics`) locally as JSON for voluntary review and sharing. *(DexPort does not currently provide cloud data export or a one-click full SQLite archive export button; local database files remain directly accessible on your PC inside your application data directory.)*
- **Remove:** Clear terminal upload history (preserving scheduled jobs), clear application logs, disconnect YouTube locally (or request separate external revocation), remove your DPAPI-protected Gemini key, or perform a full local reset (disabling live uploads and preserving original video files).
- **Provisional local defaults (off until enabled):** Suggested defaults are 30 days for logs, 30 days for detailed errors, and 90 days for terminal local history (subject to YouTube's stricter 30-day rule for API-derived fields).

---

## 7. Your Rights, Grievance Contact & Indian Legal Framework

You may inspect, correct, export, or erase local DexPort data directly in the application, withdraw consent at any time, or contact **`dexport.support@gmail.com`** for support-data requests or privacy grievances.

- **Indian legal framework:** India's Digital Personal Data Protection (DPDP) Act, 2023 and Rules follow a **phased commencement schedule**. Certain obligations—including Section 9 children's data rules and verifiable parental consent (Rule 10)—are scheduled for later enforcement (targeted for **13 May 2027**). Future provisions are not represented as already commenced, and a simple checkbox does not satisfy verifiable parental consent.

---

## 8. Age Eligibility

DexPort is strictly for adults (**18 years of age or older**). Users under 18 are not permitted to use DexPort.

- **Age requirement:** Access to DexPort (including Gemini AI integration) is restricted to users aged **18 and older**. Disabling Gemini AI does not waive this age requirement.

---

## 9. Security, Material Changes & Version History

Sensitive credentials are protected locally using Windows DPAPI. If a confirmed security incident occurs, DexPort will investigate, issue user guidance (including revocation steps where relevant), and fulfill applicable notification obligations.

Material changes to this policy trigger an **in-app notification and renewed consent** where required; minor editorial corrections do not interrupt your workflow.

- **Version history:** `1.3-draft` (completed three V1.2 wording refinements — still unpublished and pending qualified legal review).
