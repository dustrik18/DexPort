# DexPort V1.2 Legal Draft Reconciliation & Traceability Record

> **Internal Engineering & Owner Review Record** (NOT for public display)  
> **Date:** 25 December 2026 (India) · **Budget:** ₹0  
> **Status:** **V1.3 REVISED DRAFT (2026-12-26) — UNPUBLISHED. NOT LEGAL ADVICE OR CERTIFICATION.**  
> **Preserved prior drafts:** `docs_legal_rc11_r2\` · `docs_legal_v1_1_draft\` · `docs_legal_v1_2_draft\` (frozen)

## 0. Three V1.2 Wording Corrections — COMPLETED in `v1.3-draft`
1. **Gemini professional/business-use restrictions:** Updated `PRIVACY_POLICY.md` §4 to state explicitly that outputs must not be used for medical, legal, financial, clinical, or safety-critical professional advice and that business users must verify their own Gemini tier and regional eligibility.
2. **Data-management & export claims:** Updated `PRIVACY_POLICY.md` §6 to distinguish implemented JSON diagnostics export from non-implemented one-click full SQLite archive export.
3. **Retention requirements vs. offline enforcement limitations:** Updated `PRIVACY_POLICY.md` §3 to separate mandatory provider deadlines (7d / 30d) from local-first offline execution limits and to document `OAUTH_INVALID_GRANT` revocation detection triggering the 7-day scrub clock.

## 0.1 Dependency Redistribution Reconciliation (Qt / PySide6 / Mesa / LLVM / VC++)
- **PySide6 / Qt 6.12.0:** Dynamically linked LGPLv3 DLLs (`Qt6Core.dll`, `Qt6Gui.dll`, `Qt6Widgets.dll`, `Qt6Network.dll`, `Qt6Svg.dll`, `qtwebview_webview2.dll`); unused GPLv3-only `Qt6VirtualKeyboard.dll`, `qtvirtualkeyboardplugin.dll`, and `qtwebview_webengine.dll` excluded by `DexPort.spec`.
- **Mesa / LLVMpipe (`opengl32sw.dll`):** Redistributed as bundled by Qt `6.12.0` (`20,639,544 B`); exact upstream Qt 6.12.0 source tag & third-party notices remain queued for final pre-public legal review.
- **Microsoft VC++ Runtime (`VCRUNTIME140*.dll`, `MSVCP140*.dll`):** Version `14.42.34438.0` / `14.44.35211.0`; subject to Microsoft Visual C++ Redistributable terms.

## 1. Paragraph-Level Changes vs. `v1.1-draft`
- **`PRIVACY_POLICY.md` §1:** Corrected inaccurate "does not upload videos" wording → accurately describes direct authorized YouTube uploads, optional Gemini clip uploads, **zero developer-operated cloud storage**, local original-media protection, and website/GitHub/update/email external flows.
- **`PRIVACY_POLICY.md` §3:** Added explicit channel/avatar cache cleanup, startup + periodic (6-hour) runtime enforcement, and clear offline-PC limitation note.
- **`PRIVACY_POLICY.md` §4:** Verified actual Gemini pipeline (`client.files.upload()` full MP4 including frames + audio → `client.models.generate_content()` → `client.files.delete()`, 48h TTL backstop). Added EEA/UK/Switzerland **paid-services requirement**, **professional/business-use restrictions**, **complete application-level age restriction** ("directed toward, or likely to be accessed by, users under 18"), and honest statement that DexPort **cannot** automatically scan video content for sensitive/confidential/personal information.
- **`PRIVACY_POLICY.md` §6–8:** Reconciled inspect/edit/export/remove claims with actual controls; preserved conditional `13+` long-term policy while keeping minors blocked.
- **`TERMS_AND_EULA.md` §1–2, §6:** Clarified **entire V1 feature set** is free; added explicit **YouTube Terms of Service agreement statement** directly in DexPort's own Terms; clarified clean removal of application files and eligible application data by default with optional preservation and media protection.
- **`SECURITY_SUPPORT_AND_CONTRIBUTIONS.md` §4–5:** Removed premature claim that all third-party source availability/licensing obligations are already finalized; reframed optional UPI contributions as a **conditional launch objective** (not a permanent deferral).

## 2. Internal LC-01–LC-31 Traceability
All 31 LC policies and 42 earlier product decisions remain preserved across `DEXPORT_V1_LEGAL_COMPLIANCE_MASTER_SPECIFICATION.md` and `RC11_IMPLEMENTATION_MATRIX.md`. Public-facing `v1.2-draft` documents omit internal LC IDs, RC build labels, and ₹0 budget references.

## 3. Gemini Pipeline Feasibility & Unresolved Gaps
- **Transmitted payload:** Full MP4 via `client.files.upload(file=str(video_path))` (frames + audio) + prompt/context metadata; `client.files.delete()` called post-analysis.
- **Unpaid-tier sensitive-content enforcement:** **NOT technically enforceable automatically** without local ML content scanning (cannot reliably detect private faces, voices, addresses, or secrets inside arbitrary MP4s). Mitigation: explicit disclosure, user consent, manual metadata editing option, and BYO paid-tier option.

## 4. Remaining External Blockers
- Qualified legal review of `docs_legal_v1_2_draft\` before public release.
- Mandatory legal-name / operator / grievance disclosures under Indian law.
- DPDP Act §9 / Rule 10 (target 13 May 2027) & Gemini `18+` minor-access compliance.
- External revocation detection on `security.google.com` during live OAuth token-refresh errors.
- Qt LGPLv3 / Mesa/LLVM exact upstream Qt 6.12.0 source tag & VC++ redistributable public wording.
- Public code-signing / unsigned-release decision, Vercel Hobby eligibility, and UPI tax/banking review.
