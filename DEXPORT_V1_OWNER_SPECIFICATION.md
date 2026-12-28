# DexPort V1 — Authoritative Owner Specification (All 42 Approved Decisions)

> **Status:** Authoritative owner planning baseline captured 2026-12-25 (`v0.12.8-rc8` private candidate).  
> **Scope:** Development and isolated verification ONLY — **NOT** authorization for public release, live API calls, payments, or deployment.  
> **Official Support & Privacy Contact:** `dexport.support@gmail.com`

This document preserves every one of the 42 approved decisions across Stages 1–8 verbatim in intent, explicitly distinguishing **approved decisions** from *illustrative design references*, *conceptual layouts*, and *unresolved technical/legal items*.

## Stage 1 — Legal and Privacy (Decisions 1–8)
1. **Independent developer:** DexPort is independently developed and is not represented as a registered company. No invented company, registration number, legal identity, or business address.
2. **Brand-first identity:** Use DexPort branding publicly; disclose legal identity only where legally required. Never publish a personal residential address without explicit authorization.
3. **Free software with optional contributions:** All V1 functionality remains free (no ads, subscriptions, premium locks, or forced donations). Optional contributions permitted only after payment and legal verification. Preserve future monetization flexibility. Distinguish third-party API charges from DexPort charges.
4. **Local-first privacy:** No developer-operated user database, analytics, telemetry, or automatic crash reporting. Local data storage only, plus authorized Google/YouTube/Gemini/distribution interactions. Privacy-conscious user-controlled diagnostics. Disclose website hosting separately.
5. **Intended minimum age 13+:** Subject to platform eligibility, parental consent, and legal requirements. Simple age checkbox is NOT assumed sufficient for Indian child-data laws (under 18 review required). Private beta prioritizes adults.
6. **Proprietary freeware:** Source code remains private; public distribution uses compiled installers. Third-party open-source rights preserved; no EULA terms conflicting with LGPL or dependency licenses.
7. **Responsible content use:** Users must hold rights/permissions; unlawful use, copyright infringement, spam, and policy violations prohibited. No unapproved automated moderation; no copyright/monetization/accuracy/enforcement guarantees.
8. **User-controlled uninstallation:** Clear choice between preserving app data and clean removal. Clean removal must **never** delete original videos or user-managed Pending/Uploaded/Failed/Rejected folders. Distinguish app removal, local credential removal, and third-party Google OAuth revocation.

## Stage 2 — Google OAuth and YouTube API (Decisions 9–14)
9. **Hybrid OAuth architecture:** BYO `client_secret.json` for controlled testing; prepare future centralized verified OAuth client while keeping advanced BYO support. No embedded developer secrets; no false claim of completed verification.
10. **Hybrid quota strategy:** Future centralized allowances + BYO advanced quota + official quota extensions. Today's Cap is local scheduling only. Architectural conflict between centralized per-user quota, ₹0 infra, and local-first privacy is explicitly flagged (no backend silently added).
11. **Minimum functional permissions:** Audit exact scopes against API calls (`youtube.upload`, `youtube.readonly`, `youtube.force-ssl` for `videos().update`). No scope expansion for convenience.
12. **User-controlled disconnect & revocation:** Distinguish local disconnect from full Google revocation. Stop pending local uploads on disconnect; published videos unaffected; already-scheduled YouTube-side releases may still publish; never delete original media; report revocation failures accurately.
13. **User-controlled publishing:** Manual and automated modes; informed authorization before live automation; preserve simulation, caps, duplicate prevention, pause, cancel, and `LIVE UPLOADS` indicator. Never silently enable live publishing.
14. **Controlled private beta:** Prepare private testing alongside platform compliance/quota approvals. BYO credentials do not automatically exempt DexPort from platform policies.

## Stage 3 — Gemini Integration (Decisions 15–20)
15. **User-provided Gemini API key:** No shared developer key, no proxy. Preserve onboarding verify and defer options.
16. **Compatible cost-efficient default model:** Recommend verified compatible cost-efficient model (`gemini-3.5-flash-lite`) with manual override; never silently switch to pricier model; no invented pricing or fabricated metadata.
17. **Informed and revocable Gemini consent:** Explicit, persistent, revocable consent before transmitting media. Stopping consent halts new requests while keeping manual entry working. Disclose transmitted MP4/audio/frames/metadata, remote temp file cleanup/48h retention, free-tier vs paid-tier differences.
18. **Windows-protected credentials:** Audit DPAPI (`token.dpapi`, `gemini_key.dpapi`), mask keys, support replace/remove, zero secrets in logs/diagnostics/installers/evidence. No absolute-immunity claims against malware/compromised accounts.
19. **Bounded analysis retries:** Retry recoverable errors within limits (`MAX_ATTEMPTS_PER_MODEL=3`), manual retry/edit/skip, continue eligible clips, prevent infinite loops/fabricated metadata/silent publish after failure.
20. **Configurable analysis limits:** Practical local counters/limits preventing duplicate analysis; distinguish clip counts, API attempts, and token/billing consumption; warn about third-party charges. **No invented fixed default (e.g., `20`) without separate approval.**

## Stage 4 — Code Signing (Decisions 21–23)
21. **Initial signing budget ₹0:** Research legitimate free signing eligibility for independent Indian proprietary freeware. No purchases, no misrepresented eligibility.
22. **Unsigned private beta first:** Permit unsigned isolated private testing. Public unsigned distribution requires separate explicit owner decision. Never disable Defender, bypass SmartScreen, install untrusted roots, or equate self-signing with trusted signing.
23. **Professional release verification:** Official download links, versions, release notes, SHA-256 checksums, signing status, scan evidence (only if actually run), third-party notices, known issues, vulnerability reporting, internal SBOM.

## Stage 5 — Installation and Compatibility (Decisions 24–29)
24. **Hardware targets:** Target 8 GB RAM, recommend 16 GB RAM, integrated graphics, modern entry-level CPUs; storage target ~1 GB min / ~2 GB recommended (excl. media). Targets, not guarantees.
25. **Windows compatibility:** Windows 11 x64 primary; Windows 10 22H2 x64 best-effort; no initial 32-bit, ARM64, macOS, Linux, Win 7, or Win 8.1 support.
26. **Per-user installation:** Non-admin install/run (`PrivilegesRequired=lowest`, `{localappdata}\Programs\DexPort`). Separate binaries, app data (`{localappdata}\ShortsUploader`), and user media. No silent migration.
27. **User-controlled updates:** GitHub Releases proposed source; user-controlled notify/download/install; no silent/forced updates; never interrupt active uploads; authenticate metadata/artifacts; disabled until hosted/verified.
28. **Balanced performance:** Reference targets: Idle WS < 600 MB, Idle CPU < 3% of 1 logical core, Cold startup < 3s, Clean shutdown < 2s (targets, not guarantees).
29. **Structured private beta:** ~5–10 trusted adult testers over ~7 days across varied hardware/workflows; zero P0/P1 defects; no unauthorized recruitment or distribution.

## Stage 6 — Website and Distribution (Decisions 30–34)
30. **Official distribution infrastructure:** Free static website + GitHub Releases (note: repo documents **Cloudflare Pages Free**, while questionnaire specifies **Vercel Free** — flagged for owner confirmation). Source private; ₹0 recurring target; verify hosting terms for optional contributions.
31. **Domain strategy:** Free assigned subdomain initially; custom domain later; verify Google authorized-domain requirements; do not buy domain.
32. **Website content architecture:** Preserve minimalist cinematic headerless/footerless landing page, reveal, curves, showcases, magnifying lens. Supporting routes: `/privacy`, `/terms`, `/license`, `/support`, `/releases`, `/security`.
33. **Minimal download confirmation:** Compact branded modal (*Ready for autopilot?*) with actual approved version, Windows x64, real size, free pricing, signing status, disabled/enabled button, Requirements / Verify download / Release notes links, unsupported platform handling. **No hardcoded `V1.0.0` or `65 MB`.**
34. **India-first availability:** Focus initial legal/support/testing on India without unnecessary geo-blocking; note public hosts are accessible internationally.

## Stage 7 — Support Infrastructure (Decisions 35–38)
35. **Email & GitHub Issues:** `dexport.support@gmail.com` (private account/privacy/security); GitHub Issues (non-sensitive bugs/features); integrated in **Settings → Diagnostics** (no new sidebar tab).
36. **Privacy-safe diagnostic export:** Local generation, nested secret/PII redaction, preview before save, included/excluded lists, zero auto transmission.
37. **Optional UPI contributions:** `Support the Dev` — *Built independently. Made for creators.* Illustrative presets `₹29`, `₹49`, `₹99`, `Custom amount` are **design references only**. Payment activation disabled; no live UPI/QR/link without owner verification.
38. **Structured best-effort support:** P0–P3 triage; no 24/7 or fixed-SLA promise (except mandatory legal deadlines).

## Stage 8 — Final Release Governance (Decisions 39–42)
39. **Controlled phased release:** Engineering → private beta → fixes → compliance → final RC → explicit owner approval.
40. **Production-grade acceptance:** Zero unresolved P0/P1; honest pass/fail/blocked/untested status; untested ≠ passed.
41. **Semantic versioning:** Single stable channel post-`V1.0.0`; separate dev RCs; preserve prior verified installers & checksums.
42. **Controlled engineering autonomy:** Execute safe authorized work independently; escalate consequential/live/financial/legal/public/production actions.

## Distinguishing Approved Decisions vs Illustrative / Unresolved Items
- **Illustrative Design References (NOT active settings):** `₹29`, `₹49`, `₹99`, `Custom amount` presets; historical `V1.0.0` / `65 MB` website mockup values (replaced with real status).
- **Unavailable Exact ChatGPT Visual Preview References:** Some historical external ChatGPT prototype URLs are not locally stored; visual comparisons against those exact external previews remain marked **pending owner review**.
- **Unresolved Technical / Legal Choices:** Cloudflare Pages vs Vercel confirmation; Inno Setup 6.7.3 monetization trigger; `opengl32sw.dll` provenance; VC++ redistributable terms; legal entity/jurisdiction/grievance officer/address; BYO vs shared public OAuth client; free code-signing eligibility; configurable analysis limit default (none invented).
