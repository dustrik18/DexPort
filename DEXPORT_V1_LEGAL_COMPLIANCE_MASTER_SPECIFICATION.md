# DexPort V1 — Legal & Compliance Master Specification

**Record date:** 25 December 2026 (India)  
**Status:** Owner policy questionnaire complete; implementation and external compliance not certified.  
**Scope:** DexPort V1; RC11 preparation conditional on RC10-R2 native owner acceptance.  
**Budget:** ₹0 absolute expenditure authorization.  
**Official support/privacy/security contact:** dexport.support@gmail.com.

## 1. Authority, precedence and status

This is the consolidated record of the owner's 31 approved legal/compliance decisions (LC-01–LC-31), including their conditions, previous product requirements, design references and provisional recommendations. It is an engineering specification and internal policy record, not a published Privacy Policy, Terms of Service, EULA, legal opinion, or certification of compliance.

Read alongside the existing 42-decision V1 owner specification, design specification, implementation matrix, release gates, AGENTS.md, DEVELOPMENT_PROTOCOL.md, and current master handover. The original questionnaire and approved screenshots/designs remain the source of truth for exact wording and visual fidelity. Later explicit decisions supersede earlier conflicting proposals; all compatible earlier requirements remain binding. If evidence or references are missing, record the gap, do not invent a substitute or claim exact fidelity.

Use independent status fields for each requirement:
- **Policy:** APPROVED (all 31 below); provisional examples are not separately approved defaults.
- **Implementation:** VERIFIED / PARTIAL / NOT IMPLEMENTED / UNTESTED / BLOCKED, based on actual current source and runtime evidence.
- **External clearance:** VERIFIED WITH SOURCE/EVIDENCE / PENDING / BLOCKED / NOT APPLICABLE WITH REASON.
- **Owner acceptance:** explicit approval of the particular build or document revision, not inherited automatically from prior binaries.
- A passing test, a draft, a screenshot, or owner policy approval cannot establish legal clearance. Do not publish any draft as final.

## 2. Current engineering checkpoint and prerequisite

### RC10-R2 report received 25 December 2026

Antigravity reported the following; not independently reproduced here:
- Original RC10 visual acceptance checklist had 12/12 passes, followed by an owner-confirmed extreme-corner Close failure. RC10-R1 did not resolve it. RC10-R2 is built but awaits fresh owner native acceptance.
- Root cause reported for RC10-R1: header-right height 46px and centered alignment placed 44px button 1px below the top. Edge CDP hit header-right instead of Close; click entered header drag handling. R2 CSS makes the region 44px high, aligns at top, removes extra top/right padding and button margin; preserves other header alignment, 36×44 minimize/maximize, 40×44 Close, 112px group, red hover pill, resize exclusions and fixed 640×560 onboarding at tested viewport.
- 31/31 targeted tests passed in 1.120 s across tests.test_rc10_polish, tests.test_rc10_r2_close_hitbox and tests.test_installer_bridge_security; new tests/test_rc10_r2_close_hitbox.py contains five tests. This is **not** a combined 57+ test run. Earlier RC10/R1 baseline was 57/57 reported; older milestone versions produced reported version-specific assertion failures and must be classified, not indiscriminately removed or disregarded.
- Automated Edge CDP elementFromPoint probes hit Close at the extreme corner on six onboarding steps and maximized/restored main app; Win32 WM_NCHITTEST returned HTCLIENT at native corner at 125% DPI. Neither establishes physical hover or mouse-click delivery in native WebView2.
- Physical red hover and click at extreme top-right remain UNVERIFIED. Process/port cleanup reported DEXPORT_PROCS=0, PORT_5000=0, PORT_5098=0.
- Reported executable: `D:\YouTube\DexPort_RC3_Workspace\dist_rc10_r2\DexPort\DexPort.exe`, 12,843,262 bytes; reported bundle inventory 1,017 files.
- Reported executable SHA-256: `FCF3A62C5BA8FF435B16D56C8F2B67795EC324DF342F85B65922EE2969C28CC0`. Reverify actual file and full bundle manifest; executable hash alone is not bundle integrity.
- RC2-VIS10 production, RC10 and RC10-R1 hashes reported preserved. No legal text, website, installer, or production files modified in R2. Handover recorded LC-01–LC-07 documentation only, at the time LC-07 pending. **LC-07 is now approved and LC-08–LC-31 are approved.** This supersedes the old pending marker.
- Installer has not been synchronized with R2; no assumption of production installer acceptance.

### Mandatory Gate 0: RC10-R2 owner acceptance

Review launcher scripts for isolation, then use the reported commands separately, closing each test instance before the next:

```powershell
& "D:\YouTube\DexPort_RC3_Workspace\Launch_RC10_R2_Fresh_FirstRun.ps1" -Port 5108
& "D:\YouTube\DexPort_RC3_Workspace\Launch_RC10_R2_Compiled_Isolated.ps1" -Port 5107
```

Owner must physically verify red hover and click-to-close at top-right screen pixel when maximized and equivalent interactive corner when restored; all six onboarding screens and main application; minimize/maximize/restore; drag/resize at remaining edges; unchanged 640×560 geometry at reference viewport and stationary Back/Continue (adapt safely to smaller screens); preserved setup progress and clean shutdown. Confirm the exact artifact hash tested. If any fail, correct R2 separately and retest. Until acceptance is explicitly recorded, RC11 product changes, installer synchronization and RC11 compilation are locked; read-only research and documentation can proceed.

## 3. Immutable project boundaries

- Development: `D:\YouTube\DexPort_RC3_Workspace`.
- Protected production: `D:\YouTube\ShortsUploader` (RC2-VIS10). Do not modify its application, credentials, data, databases, logs, media, installed app, registry, environment, dependency environment or startup configuration. Do not access real secrets or real media during isolated work.
- Website repository (verify local path): `D:\DexPort Website\DexPort Website\site`. Local changes only within authorized RC11 scope after Gate 0; no deployment/push/public download.
- Preserve all prior source snapshots, compiled bundles, installers, manifests, evidence and acceptance history, including RC6, RC6-R1, RC7, RC8, RC9, RC10, RC10-R1 and RC10-R2. No destructive cleanup. Separate versioned RC11 paths and staged manifests.
- Follow AGENTS.md and project protocols (including the established Karpathy principles). Inspect first, reuse components, implement minimal testable changes. Do not change approved designs, introduce unrelated features, migrate production data or impose a new architecture without approval.
- No payments, purchases, paid services, paid signing/licensing, paid hosting, domain purchase or subscriptions. No public distribution, GitHub release/push, deployment, production promotion, live/API quota-consuming calls, real account authorization/revocation, live uploads, host installation, virtualization installation or financial activation without separate express owner approval. Free trials with financial commitments are not authorized.
- Working/test paths must be explicitly resolved and validated (case-insensitive Windows paths, traversal, symlinks/junctions/reparse points). Fail closed; no production fallbacks for OAuth credentials, cache/avatar, database, logs/temp, config, WebView2, PID, media, environment or diagnostics. Test mocks require both isolation flags and cannot be enabled in ordinary use. Use synthetic data, block external activity, avoid real credentials, avoid unrelated processes.

## 4. Approved LC-01 through LC-31

Every item is policy-approved; actual implementation and legal clearance are separate and must be verified against current code and primary sources.

### Stage 1 — Developer identity

#### LC-01 — Absolute zero-rupee budget
No expense is authorized. Use legitimate free tooling, research and eligible infrastructure only. If a requirement needs payment and no compatible free alternative exists, block that feature or release. Do not bypass requirements. Investigate free assistance, not a promise that legal review or signing can be obtained without cost.

#### LC-02 — Adult independent developer; brand-first public identity (B)
Owner confirmed age 18 or older. DexPort is the product brand of an independent developer, not a claimed registered company. Use brand first in app, installer, site and documents; disclose legal name only where legally/contractually required. No invented identity, registered office, address, grievance officer or corporate classification; no public private address without authorization. Verify mandatory disclosures, business/consumer/privacy obligations and provider agreements. Official contact: dexport.support@gmail.com.

### Stage 2 — Age eligibility

#### LC-03 — Intended 13+ eligibility (A)
Retain intended 13+ product audience, subject to applicable parental consent, child-data and third-party eligibility requirements. Do not change the long-term product policy to 18+. Private beta is adults-only. Block public access for minors until requirements are demonstrably satisfied within ₹0; do not assume a checkbox is sufficient. Verify legal age/capacity/parental authorization and Google/YouTube/Gemini age and regional terms independently. If 13–17 eligibility is not lawful or a feature is adult-only, block that access/feature and obtain owner decisions for any changed public eligibility or phased release. Do not collect or retain unnecessary sensitive age/identity documents.

### Stage 3 — Privacy Policy

#### LC-04 — Material-change notifications (C)
Notify within DexPort of significant privacy changes and obtain renewed informed consent where required; no interruptions for editorial corrections. Version disclosures and consent, allow withdrawal, no telemetry or new paid infrastructure. Reuse approved dialog style. Material changes must not silently authorize new processing. Report actual notification/update mechanism; not yet implemented according to R2 handover.

#### LC-05 — Configurable local retention (C)
Allow users to configure eligible local log/history retention and clear records. Provisional defaults only: application logs 30 days; detailed errors 30 days; upload history 90 days; exported diagnostics until manually deleted; preferences until reset; credentials until removed/disconnected; original media never auto-deleted. Verify Google/YouTube API data refresh, retention and deletion rules first, including different data categories. No assumption 90 days is valid for provider API data. Keep necessary duplicate prevention separately, minimize data and reconcile deletion rights. Implement safe bounded cleanup with tests, never delete original media, active/scheduled jobs or required records silently. Obtain approval for exact defaults; until then do not silently finalize them. R2 handover: not implemented.

#### LC-06 — Granular data removal (C)
Provide selective eligible upload history/log removal, YouTube disconnect and revocation, Gemini key removal and complete application reset. Existing Settings rather than separate sidebar tab; reuse canonical services. Confirm destructive actions, explain effects, preserve original videos, media folders, user files and safe scheduler state. Distinguish local deletion, third-party revocation and external data removal. Reset must not re-enable live uploads or silently accept consent. Provisional design: Privacy & Data section with rows Upload history—Clear, Application logs—Clear, YouTube account—Manage, Gemini credentials—Remove; divider and red Reset DexPort action; note original videos not deleted. R2 handover: not implemented.

#### LC-07 — Consent-based diagnostic reporting (C)
Generate reports locally, redact before saving, allow inspection and voluntary manual sharing; no automatic analytics, telemetry, crash reports or network submission. Include app version, Windows version, relevant hardware, sanitized errors/logs, queue/scheduler health, dependency/connectivity status. Exclude API keys, OAuth tokens, private account/channel/email identity, unredacted paths, original media/thumbnails, private titles/metadata and other sensitive data by design. Test nested structures, logs and synthetic secrets. Do not interrupt active operations. Integrate Settings → Diagnostics with included/excluded sections, Preview report and Export locally, “Nothing is transmitted automatically.” Existing feature has earlier owner acceptance; revalidate redaction and exact exported scope. This decision supersedes pending LC-07 in R2 handover.

#### LC-08 — Limited support data retention (C)
Keep voluntarily emailed diagnostic reports while investigating; delete within 30 days of issue resolution unless a longer legally required period applies. Honor earlier deletion requests as applicable; only anonymized technical findings may remain for bug prevention. No sale, DexPort AI training or publication without explicit consent; restrict developer access. Disclose Gmail processing/backup/deletion limitations; do not promise instant permanent deletion from Google systems. Document handling, deletion workflow and unresolved issues, without automatically accessing support mailbox.

#### LC-09 — Service-specific consent (C)
Obtain informed service authorization when enabling features, remember explicit preferences, permit withdrawal and request renewed consent where required. No preselected consent or processing before applicable authorization. Explain actual data flow: Google OAuth authorization/account info; YouTube videos, metadata and authorized account info; Gemini clips/audio/frames/instructions as actually used; GitHub update checks, Vercel website requests, Gmail voluntarily submitted support. Verify actual data and provider terms; distinguish operational necessity, authorization and legal basis, not a blanket consent for every service or website request. Use existing onboarding/Settings controls, maintain approved layouts. Local-first does not mean entirely offline.

### Stage 4 — Terms of Service & EULA

#### LC-10 — Personal and commercial software use (B)
Free proprietary compiled application, private original source. Allow personal, business and monetized content creation and sharing official download links. Restrict unauthorized resale, rebranding, redistribution and ownership misrepresentation of proprietary application; preserve statutory and third-party open-source rights, including applicable LGPL rights. User commercial use is not approval to charge for DexPort or proof of dependency/hosting eligibility.

#### LC-11 — Balanced limited liability (C)
Provide as-is, no guaranteed outcomes, AI accuracy, uptime, revenue, views, monetization or immunity from enforcement. Users responsible for content rights, their choices and reviewing generated metadata; developer responsible for applicable privacy/security obligations and reasonable defect investigation/correction efforts. Properly disclose third-party costs and authorization. Do not exclude non-excludable liability or statutory protections; validate enforceability before publication.

#### LC-12 — Responsible automation safeguards (C)
Preserve user-selectable manual/automated publishing, explicit live authorization, visible LIVE UPLOADS ENABLED indicator, simulation, caps, duplicate prevention, approval/editing, pause/cancellation. Prohibit unlawful use, infringement without appropriate rights/lawful basis, spam, misleading metadata, artificial engagement, stolen credentials, unauthorized accounts, quota circumvention and attacks. No intrusive automated content surveillance. Do not claim automatic copyright clearance; publicly visible streamer clips are not automatically authorized to republish. Verify actual YouTube policies and controls.

#### LC-13 — Reasonable maintenance, no lifetime guarantee (C)
Structured best-effort updates and security fixes, prioritize critical reports, communicate significant changes and discontinuation where feasible. User-controlled updates, no forced/silent installation or remote shutdown. No indefinite old-version compatibility or lifetime free maintenance promise. Preserve local data access where feasible and legally permitted. Future paid editions possible subject to separate terms/approval.

#### LC-14 — Indian law, amicable resolution first (C)
Proposed governing law India; voluntary direct resolution via support email, access to competent courts and statutory consumer remedies preserved. No mandatory paid arbitration and no arbitrary court/jurisdiction or invented residential/office address. Verify applicability and mandatory grievance deadlines/disclosures. This is not a guarantee of enforceability.

### Stage 5 — Google & Gemini compliance

#### LC-15 — Hybrid phased OAuth distribution (C)
Use user-provided credentials for controlled testing only where compliant; pursue centralized verified DexPort OAuth for simplified public connection, retain advanced BYO where permitted. No workaround for OAuth verification, quota or YouTube API compliance/audits. Separate OAuth verification, channel upload restrictions, quota extensions and API service requirements. Verify client type, approved domains, scopes, account eligibility, token rules and actual app usage; minimum functionality scopes (audit youtube.force-ssl/videos.update) under earlier decision. Centralized public connection remains conditional; no new backend without authorization.

#### LC-16 — Hybrid quota management (C)
Shared quota for standard users if approved; eligible BYO quota for advanced users; request official quota extensions as needed. Existing default 10 clips/day local publishing cap, respect configurable app limits; not a reliable per-user shared quota allocator. Safe quota exhaustion pause, preserve queue/metadata, bounded error-aware retries. No project rotation or paid quota services. Centralized enforcement vs local-first/₹0 unresolved; investigate provider-supported compliant options; no silent backend or promise of guaranteed quota.

#### LC-17 — Separate Google disconnection and revocation (C)
Expose local disconnection and full authorization revocation as clearly separate controls where permitted, mandatory provider revocation/deletion requirements prevail. Both prevent new authenticated operations, remove stored credentials as applicable, pause pending local uploads; no deletion of published videos or original clips. Warn that YouTube-side scheduled releases may still publish. Report external revocation failure accurately and support safe recovery; audit token/cache/derived API data removal, active operations and required provider deadlines. Actual revocation requires separate live-test authorization.

#### LC-18 — Cost-conscious Gemini defaults and user control (C)
BYO Gemini API key; no developer-funded/shared key or paid proxy. Verified compatible, economical default model with manual override, no silent expensive model switching. Potential charges disclosed before enabling analysis; configurable limits, bounded retries and duplicate-analysis prevention; manual metadata available without AI. Track clips vs attempts separately; estimates are not authoritative token/billing totals. Do not promise permanently free requests or hardcode unverified model/pricing. Verify age/region/data-use/retention terms for free vs paid, including remote file deletion behavior. Exact model and limits pending evidence and appropriate owner review.

#### LC-19 — Windows-protected persistent credentials (B)
Audit/reuse appropriate DPAPI or Credential Manager. Protect Gemini keys, OAuth credentials/tokens at rest; mask by default, allow replacement/removal. No plaintext fallback on security failure, logs/diagnostics/export/settings/build secrets, shared developer key or unsafe URLs. Secure HTTPS, preserve backwards-compatible paths and strict test isolation, no touching production credentials. Protection is not absolute against malware under same account. Do not migrate existing real credentials without authorization.

#### LC-20 — Intelligent bounded Gemini failure recovery (C)
Classify invalid credentials, quota, temporary network, unsupported model, corrupt video, invalid response, cancellation and other errors. Bounded backoff/retries only for recoverable errors; pause affected dependent work if authorization/quota fails; isolate bad clips, allow retry/manual editing/skip. Continue unaffected queue safely. Never silently publish failed/incomplete/misleading metadata or fabricate metadata; preserve progress animation and cancellation feedback. Exact retries/timeouts/backoff provisional, inspect validated existing behavior.

### Stage 6 — Third-party licensing

#### LC-21 — Proprietary-compatible zero-cost dependencies (C)
Retain dependencies only where intended distribution (including optional contributions/user commercial use/future monetization as relevant) is permitted without payment and actual obligations satisfied. Audit actual binaries, versions and provenance: PySide6/Qt and plugins, FFmpeg build flags, Inno Setup version-specific terms, MSVC runtime, Mesa/LLVMpipe/opengl32sw.dll, Python packages, OpenSSL, CPython, PyInstaller, fonts/icons/assets. Remove unnecessary incompatible components only after dependency/runtime verification; resolve LGPL requirements, source access and relinking/replacement arrangements. If required dependency unlicensed, incompatible or paid, block affected packaging/distribution or propose a compatible free alternative for approval; no silent architecture change.

#### LC-22 — Comprehensive dependency transparency (C)
Maintain in-app professional Third-Party Software Licenses viewer, complete actual license inventory, notices, verbatim applicable texts, source access/arrangements and other obligations. Deliver THIRD_PARTY_NOTICES.txt, LICENSES/, SOURCE_AVAILABILITY.md where required, SHA256SUMS.txt and RELEASE_NOTES.md (proposed structure); internal SBOM includes all actual bundled components. A link alone may be insufficient; provide required corresponding sources and replacement/relinking rights, ensure EULA does not conflict. Proprietary DexPort source stays private wherever legally permitted; no release until conflicts resolved.

### Stage 7 — Donations and hosting eligibility

#### LC-23 — Optional donations from day one (A)
Aim to enable contributions at public launch, not paid features, subscriptions, preferential treatment or required purchases. Conditional on verified hosting, installer/dependency licensing, banking and financial/tax requirements and explicit payment activation approval within ₹0. If incompatible, mark blocked and ask owner; do not silently defer permanently or claim donations are tax-free/charitable.

#### LC-24 — Direct UPI (A)
Voluntary Indian contributions via suitable direct UPI ID/QR, no paid gateway or direct payment handling in app; verify provider/bank terms, eligible recipient, privacy/name exposure, tax, cross-border implications and exact payment details. Never invent ID/QR, collect banking credentials or initiate payment; activation separately approved.

#### LC-25 — Subtle professional donation placement (B)
Support the Dev remains Settings → Diagnostics plus discreet website link only where eligible. No startup/upload/analysis interruptions, ads, guilt prompts, reminders, paywall or preferential support. Preserve previous approved concept: heart icon, heading Support the Dev, “Built independently. Made for creators.” / concise optional support copy, preset amount concept (₹29/49/99 illustrative only), custom amount concept, clear Support via UPI/Support DexPort action and optionality. Latest compact UPI-row preview is conceptual; reconcile with prior accepted RC8 dialog, do not replace design silently. Disabled when not activated. Reuse actual brand components.

#### LC-26 — Prioritize zero-cost hosting (B)
Retain Vercel if eligible; otherwise identify compliant free static hosting (Cloudflare Pages, Netlify or GitHub Pages are candidates only, unverified). Official website primary entry; GitHub Releases hosts installers separately from private source. Preserve design, routing, animations, mobile responsiveness and accessible legal pages. Free subdomain first, no purchase. Review noncommercial/commercial/donation terms, usage/bandwidth and Google authorized-domain/ownership requirements. Migration or deployment requires explicit approval; do not reintroduce Cloudflare configuration automatically.

### Stage 8 — Security and distribution

#### LC-27 — Phased code signing (C)
Unsigned builds permitted for controlled private beta subject to all applicable gates. Investigate legitimate free signing eligibility for proprietary independent Indian developer; public unsigned release requires separate explicit decision after security/reputation assessment. No purchases, untrusted root installation, Defender disabling or indiscriminate bypass of SmartScreen. Trusted code signing and SHA-256 are different; no guaranteed absence of warnings/malware.

#### LC-28 — Coordinated private vulnerability disclosure (C)
Create public SECURITY.md and private reporting path via support email; report privately, investigate and coordinate disclosure/advisories, optional credit with consent. No real credentials/media in reports, no unauthorized testing and no monetary bounty. Provisional best-effort targets: acknowledgment within 7 days; initial severity assessment within 14 days; critical issues prioritized; fixes as reasonably feasible. Not contractual deadlines; confirm targets and mandatory legal incident obligations before publication.

#### LC-29 — Professional release verification (C)
Official links, actual version/platform/size, SHA-256, accurate signing status, dated genuine security scan summary, release notes/known issues, required third-party notices and vulnerability reporting. Keep full regression/build/security details and SBOM internal by default (except required public disclosures); never expose source, secrets, personal paths or sensitive logs. Security scan does not prove absolute safety. Preserve minimal website popup: Version | Download size | Built for, Download installer/Download for Windows; compact collapsed secondary info for requirements, security/verification, release notes/known issues, licenses/legal information. Actual download disabled; prominent material unsigned/security warnings before live download; examples 1.0.0 and ~64 MB not actual release values.

#### LC-30 — Controlled withdrawal and emergency response (C)
Withdraw affected official downloads, issue advisories and existing opt-in/user-controlled update notices where available, prioritize corrected release. Security issues: investigate, advise credential revocation where relevant; unauthorized uploads: stop automation guidance; compromised installer: integrity warning/removal; data exposure: scope and applicable notification obligations. No remote kill switch or forced updates. Offline installed copies cannot be remotely disabled by withdrawing links. Verify incident reporting duties/deadlines, including applicable Indian requirements. External withdrawal/public advisories and actions require owner authorization.

### Stage 9 — Final clearance

#### LC-31 — Mandatory gates and explicit owner release authority (C)
Require actual technical/native acceptance, privacy and legally applicable compliance, licensing, API/eligibility approvals, compatibility/install/upgrade/uninstall, security verification, beta completion and explicit final owner release authorization. Neither AI assistant nor passing tests is release authority. Zero unresolved P0/P1 or mandatory compliance failures; minor P2 only with recorded owner acceptance. Public release, deployment, purchases and promotion are not authorized by this specification.

## 5. Earlier 42-decision specification — retained crosswalk

These are retained requirements, not a second questionnaire. The LC items above clarify or add conditions. Exact approved design references remain in original conversation/workspace.

| Original ID | Approved requirement | LC cross-reference / retained detail |
|---|---|---|
| 1 | Independent developer | LC-02 |
| 2 | Brand-first public identity | LC-02 |
| 3 | Free V1; optional donations; future monetization flexibility | LC-01, 23–25; no paid V1 locks |
| 4 | Local-first, no telemetry/analytics/automatic crash reporting | LC-04–09 |
| 5 | Intended 13+ | LC-03; adult beta, minor access blocked |
| 6 | Proprietary freeware/private source | LC-10, 21–22 |
| 7 | Strict acceptable use, user-controlled content | LC-12 |
| 8 | Uninstall user choice; clean removal selected by default | LC-06; protect all personal media, data vs authorization distinct |
| 9 | Hybrid OAuth | LC-15 |
| 10 | Hybrid quota | LC-16 |
| 11 | Minimum functional permissions | Audit exact scopes; no unrelated account access |
| 12 | User-controlled disconnect/revoke | LC-17 |
| 13 | User-selectable automation | LC-12 |
| 14 | Controlled private beta | LC-03, 15, 31 |
| 15 | BYO Gemini key | LC-18 |
| 16 | Cost-conscious compatible default, override | LC-18 |
| 17 | Persistent informed revocable AI consent | LC-09, 18 |
| 18 | Windows protected credentials | LC-19 |
| 19 | Intelligent failure recovery | LC-20 |
| 20 | Configurable AI usage safeguards | LC-18, 20 |
| 21 | ₹0 signing budget | LC-01, 27 |
| 22 | Unsigned private beta first | LC-27 |
| 23 | Professional release verification | LC-29 |
| 24 | Balanced hardware target | 8GB minimum target; 16GB recommended; no dedicated GPU; modern entry-level CPU; proposed 1GB/2GB application storage excluding media; not verified specs |
| 25 | Windows 10/11 x64 | Windows 11 primary; Windows 10 22H2 best-effort with lifecycle disclosure; no x86/ARM64/macOS/Linux/legacy Windows official support |
| 26 | Per-user install, no admin normally | Separate binaries, app data, media; verify actual paths and migration |
| 27 | Update notifications, user-controlled installation | GitHub Releases proposed source; no forced installs, verify authenticity not checksum alone, no interruption, safe recovery, inactive until verified |
| 28 | Balanced performance with user override | Preserve visuals; lightweight/reduced motion where existing/approved, no changes to security or processing quality |
| 29 | Structured private beta | 5–10 trusted adults, approximately 7 days, varied laptops; no deadline-driven release |
| 30 | Official website + GitHub Releases | LC-26 |
| 31 | Free subdomain initially, custom later | LC-01, 26; no purchase |
| 32 | Minimal landing + separate supporting pages | /privacy, /terms, /license, /support, /releases, /security (existing routes; verify) |
| 33 | Minimal download confirmation | LC-29; Download DexPort replaces Explore entirely |
| 34 | India-first without geolocation tracking | Not strict geoblock; public access abroad possible; verify regional obligations |
| 35 | Email + GitHub Issues | Private sensitive/security reports; public non-sensitive bug/feature reports; Diagnostics, not new sidebar tab |
| 36 | Redacted local diagnostics, user review | LC-07, 08 |
| 37 | Optional UPI | LC-23–25 |
| 38 | Structured best-effort support | LC-13, 28; P0 critical, P1 high, P2 minor, P3 enhancement; legal deadlines prevail |
| 39 | Controlled phased release | RC11 → private beta → final RC → V1.0.0 only on approval |
| 40 | Production-grade acceptance | LC-31 |
| 41 | Semantic versioning | One stable channel initially; MAJOR/MINOR/PATCH, RCs separate; verified migration/rollback; no untested downgrade promise |
| 42 | Controlled engineering autonomy | Approved work only; stop for architecture/design changes, payment, legal publication, live APIs, deployment, production or public release |

## 6. Design and functional preservation

Mandatory: everything must feel like DexPort; actual approved components/design tokens take precedence over illustrative previews. No generic templates or silent substitutions. Keep near-black/charcoal and restrained red identity, two-level/consistent typography, existing icon family, card radius and spacing, aligned buttons, green only for genuine positive states, no emoji/excessive gradients/glow/flicker. Lightweight motion, respect reduced motion, accessible keyboard focus, consistent 5% zoom steps and scroll reachability. Exact screenshots/reference comparison where available; otherwise mark owner review pending.

- Desktop: approved Overview, Upload Queue, Planner, Connections, Settings/Diagnostics; existing red active row, sidebar auto-expand/collapse logic, dropdown auto-close, simulation labels, queue pause/delete/clear completed, thumbnail/progress/retry/cancel feedback, Instant Upload where approved, system tray/start-with-Windows and clean shutdown; preserve default 5s folder scan without overlapping scans; no unintended live upload. Scheduling anchor Option B: future automatic schedules prioritize preferred time, next eligible slot, preserve manual/approved schedules, existing intervals/caps, IST semantics and no past slots.
- Onboarding: six screens (Welcome, Media Workspace, Connect YouTube, Gemini AI, Publishing Preferences, Completion); official logo, fixed header/progress/footer, stable dimensions/navigation at same viewport, responsive internal scroll, actual persistence, accurate states, separate consent/deferral, model verification vs storage, safe folder picker, native controls at extreme top-right; no exposure of temporary test paths in normal install. RC10-R2 native corner acceptance required.
- Installer: 12 approved screens, red random waves continuously left-to-right, existing branding, reduced-motion/pause, shortcut/startup choice, per-user options, one coherent window/no duplicate title bar, no preview controls in actual mode; preview cannot install. Preserve payload validation/tamper rejection; actual installation/upgrade/uninstall still unverified.
- Diagnostics: Health Check, Export Diagnostics, Report a Bug, Help & Support, Support the Dev within Settings. Preserve privacy preview design, user review/export, no telemetry. Granular Privacy & Data controls use existing Settings style; irreversible actions need explicit confirmation. Legal viewer: top-right cross only for informational popups, compact top-aligned contents and main reading pane, proper semantic Markdown tables, accessible safe links, scroll-spy red highlight follows right-pane headings, actual status labels, no redundant bottom Close; no alteration of legal meaning to polish. Outside-click/Escape close dismissible overlays only; never bypass consent or trigger destructive/live actions.
- Website: approved headerless/footerless Vite landing, signature dark reveal with three red speed trails, logo/wordmark → motto “Your content, on autopilot!” → curves → CTA/scroll indicator; preserve backgrounds and masked showcases, magnifying lens (Overview/Upload Queue), mobile alignment, private screenshots excluded. Download DexPort replaces Explore (no leftover Explore CTA); existing compact modal with essential metadata, collapsed details, verified warnings, disabled actual download. Supporting pages inherit existing design; accessible links without bulky navigation/footer.
- New notification, consent, retention, reset and support controls: use accepted dialog patterns with actual text and states, no duplicate controls or unapproved settings tabs. Capture native and browser screenshots separately; no exact fidelity claim without reference.
- V2 only: Web Companion, additional themes, remote sync and unrelated new functionality deferred.

## 7. Provisional values and decisions requiring follow-up

| Item | Proposed, not automatically binding |
|---|---|
| Local retention | 30d logs/errors, 90d upload history, manual exports/preferences/credentials as LC-05; provider rules take priority |
| Security report targets | 7d acknowledgment, 14d initial assessment; non-contractual |
| Gemini default model, caps, timeouts and retries | Determine compatible current model and existing mechanisms; no arbitrary defaults, costly fallback or fabricated usage |
| Contribution amounts | ₹29/49/99/custom concept; no actual UPI identity or QR approved |
| Hardware/storage | 8 GB target, 16 GB recommended, 1GB/2GB storage target excluding media; representative test evidence required |
| Reference performance | Cold startup <3s, idle full process-tree working set <600MB, idle CPU <3% one-core normalization, shutdown <2s; not guarantees |
| Legal identity/contact/jurisdiction | Verify mandatory disclosures; owner input where necessary, no invention/public private info |
| Specific provider hosting/signing | Eligibility not verified; no provider change, spend, activation or public release automatically |
| Version | RC11 candidate proposed, e.g. 0.12.8-rc11 subject to existing versioning convention; not V1.0.0 |
| Website release metadata | Actual approved artifact version, size, signing and checksum; placeholders must not be shown as facts |

## 8. Required external verification and blockers

Research primary, current official sources; record URLs, exact versions, effective dates, applicability reasoning, evidence and unresolved questions. This specification does not independently verify legal claims, and no external compliance conclusion may be inferred from it.

| Gate | Required evidence / blocker |
|---|---|
| Indian privacy/consumer/contract/legal identity | Applicable DPDP Act/rules and commencement, child-data duties and verifiable parental authorization, privacy rights/grievance, operator disclosures, retention/security/incident notification requirements; distinguish effective vs future provisions and exceptions. Review enforceability of EULA/disputes. No legal certification; qualified free review where available or block unresolved mandatory requirements. |
| Google OAuth / YouTube | Actual project/client configuration, least necessary scopes, consent screen, authorized domain ownership, verification, publishing/testing restrictions, token expiry, required audits and quota process; BYO is not exemption. Required API data retention/refresh/deletion/revocation, policies for scheduling/automation and transparency. Obtain official approvals; live test requires owner consent. |
| Gemini | Current API terms including age and regional eligibility, data use/retention across free/paid tiers, media transmission/remote files, model access and quota/billing, consent behavior; real API test only separately authorized. |
| Third-party licensing | Exact packaged binaries and source/license provenance; Qt LGPL/source/replacement, GPL-only plugins, FFmpeg flags, Inno Setup version-specific commercial/free terms, Mesa/VC++/OpenSSL and all actual deps. Unresolved terms block affected packaging/distribution. |
| UPI/financial | Provider eligibility/fees/identity exposure/tax obligations, donations impact on licensing/hosting; payment ID/QR and activation approved separately. |
| Hosting/domain | Vercel free-plan eligibility including donation/business usage, other candidate terms, GitHub Releases limits, OAuth domain verification. No deployment. |
| Trust/security | Legitimate free signing eligibility; separate unsigned public decision; actual final artifact scans/checksums/supply-chain and responsible disclosure. Never upload private binaries to public scanning services without approval. |
| Installation and compatibility | Disposable Windows 10/11 x64, per-user non-admin, clean install/upgrade/uninstall/reinstall, cancellation, insufficient space, Unicode/space paths, WebView2 absence, data preservation, registry/shortcut cleanup. Real 8 GB/AMD testing; no VM equivalence to physical GPU. No host installation/virtualization changes authorized. |
| Native & performance | Gate 0, then RC11 native UI acceptance. 5.02% RC10 idle CPU reportedly exceeded 3% target; benchmark repeated and ≥5min idle with whole process tree, investigate confirmed issues only. Record UI-ready vs backend-ready times. |
| Private beta | 5–10 trusted adult testers, approximately seven days after prerequisites; varied hardware and workflow tests; no public distribution or recruitment without approval. |
| Final owner release | Signed-off policy/legal document revisions, actual implementation and external approvals, no P0/P1, accepted P2, release checksums, installer and website verification; explicit authorization per LC-31. |

## 9. Required deliverables and traceability

Maintain within development workspace (existing equivalent names take precedence):
- Owner specification containing all 42 product decisions and this LC-01–31 record, design reference register, verified implementation matrix, release gates, master handover and consolidated progress/defect backlog.
- Draft Privacy Policy; Terms of Service & EULA; acceptable-use, Gemini/YouTube disclosures, data removal/revocation, installer notices; support retention/workflow, donation conditions, SECURITY.md, incident/withdrawal procedure, license inventory/NOTICE/source arrangements, release notes/known issues.
- Primary-source compliance evidence register with date/version, claim, link, applicable feature, actual implementation, owner actions, external clearance and budget impacts.
- Regression inventory reconciling historical/milestone vs current tests; exact commands and counts, exclusions with reasons; native test checklist, screenshots, synthetic fixtures, runtime/performance evidence.
- Separate RC11 staged manifests: source inputs, app bundle, installer payload, host inputs (embedded payload hash), final installer and sanitized evidence. Preserve accepted originals. Security scans and file inventory; never include private data, notes or secret scan contents in distribution.
- Owner actions list that does not reask settled policy choices; provisional settings, required identities, legal review/approvals and permissions clearly separated.

## 10. Release gates and handoff rules

Gate 0: explicit RC10-R2 native owner acceptance (currently pending).  
Gate 1: RC11 source changes within approved scope; applicable tests, safe isolation, no critical or high defects; exact version/manifest; no licensing barrier to affected private build.  
Gate 2: RC11 compiled application + synchronized installer/preview integrity; native verification and owner acceptance; actual installation/upgrade/uninstall and hardware checks independently tracked.  
Gate 3: mandatory legal, privacy, API, third-party, financial/hosting and signing/distribution requirements externally verified; explicit approval on finalized legal text, payment status and public unsigned decision if relevant.  
Gate 4: approved adult private beta after its applicable security/licensing/privacy/API gates; actual installation/hardware/workflow evidence, corrections and reacceptance.  
Gate 5: final release artifact, zero P0/P1, documented accepted minor defects, actual scans and checksums, explicit owner authorization; only then consider promotion/deployment/public release as separately approved actions.

No gate may be bypassed for speed or budget. If a workstream is blocked, continue independent permitted work and record why. **Public distribution, purchases, deployment and production promotion remain unauthorized.**

## 11. Provenance and limitations

Source: DexPort project planning conversation and 42-decision questionnaire, subsequent LC-01–31 clearance questionnaire, owner RC8 and RC10 checklists, and latest supplied RC10-R2 Antigravity report screenshots. This is a comprehensive structured record, not a verbatim chat archive or exact screenshot replica. The local Windows repository and binaries were not independently inspected for this document. The earlier LC-07 pending note is superseded by the owner's subsequent Option C confirmation. Statutory/provider/license requirements need current primary-source verification; no professional legal clearance is claimed.
