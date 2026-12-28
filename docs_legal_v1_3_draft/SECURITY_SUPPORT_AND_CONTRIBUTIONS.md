# DexPort Security, Installer Verification & Optional Contributions

> **DRAFT — PENDING OWNER REVIEW AND APPLICABLE LEGAL/COMPLIANCE VERIFICATION**  
> **Document Version:** `1.3-draft` · **Private Security Contact:** `dexport.support@gmail.com`

---

## 1. Private Vulnerability Reporting & Coordinated Disclosure

Report suspected security vulnerabilities privately to **`dexport.support@gmail.com`**. Do not attach real OAuth tokens, Gemini API keys, passwords, or private video files, and do not perform unauthorized testing against other users or third-party platforms.

- **Provisional best-effort response targets** (non-contractual; mandatory legal deadlines prevail): acknowledgment within **7 days**, initial severity assessment within **14 days**.
- Critical issues are prioritized; coordinated public advisories follow remediation where feasible, with optional reporter credit upon consent. No monetary bug bounty is offered.

---

## 2. Incident Response & Release Withdrawal

For confirmed critical vulnerabilities, compromised installers, or unintended publishing defects: affected official download links are withdrawn, advisories and user-controlled update notices are issued through official channels, and users receive clear guidance to pause automation and revoke credentials via [Google Account Security Permissions](https://security.google.com/settings/security/permissions) where appropriate.

DexPort includes **no remote kill switch** and cannot force updates onto offline computers. Already downloaded copies remain under user control. Applicable statutory breach/incident notification duties are evaluated and followed where legally required.

---

## 3. Official Releases, Verification & Signing Status

Official releases are distributed only through authorized DexPort channels (official website and GitHub Releases once enabled). Each release lists exact version, Windows platform (`x64`), file size, **SHA-256 checksum**, actual code-signing status, dated genuine scan summary (where performed), release notes, and known issues.

- **Current signing status:** Controlled private beta builds are **unsigned**. A **SHA-256 checksum verifies file integrity only—it is not trusted publisher authentication** and does not replace a code-signing certificate.
- **Windows security warnings:** Unsigned executables may trigger Windows Defender SmartScreen warnings. DexPort **never** instructs users to disable Windows Defender, bypass OS security protections, or install untrusted root certificates.

---

## 4. Installer, Uninstaller & Third-Party Notices

- **Per-user installation:** Installs into your Windows user profile and normally does not require Administrator privileges.
- **Clean removal default:** Uninstallation removes application files and eligible application data by default unless you choose to preserve local data. **Original video files and personal media folders are always protected.**
- **External authorization:** Removing DexPort locally does not revoke Google/YouTube permissions or delete published YouTube videos.
- **Third-party licenses:** Bundled component notices (including dynamically linked Qt/PySide6 LGPLv3 libraries, Mesa/LLVM software rasterizer notices, OpenSSL, CPython, PyInstaller exception, and Inno Setup) are included for review and will be finalized—along with any required source-availability or relinking arrangements—prior to public distribution.

---

## 5. Optional Contributions Objective

The entire DexPort V1 feature set remains **free**, with no ads, subscriptions, paywalls, forced prompts, or preferential support tiers.

- Voluntary direct **UPI contributions** (for users in India) remain a **conditional launch objective**, to be enabled only once applicable banking, tax, hosting, licensing, and explicit owner activation requirements are satisfied.
- **Current status:** Contributions are **not active**. No live UPI ID, QR code, or payment flow exists in the application or website.
