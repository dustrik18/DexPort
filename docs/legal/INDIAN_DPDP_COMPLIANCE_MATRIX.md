# DexPort — Indian DPDP Act Readiness Matrix (DRAFT — Not Legal Advice)

> **Status:** Engineering checklist only — **requires qualified legal review** before public India launch.

| DPDP Principle | Current DexPort Engineering Posture | Gap / Owner Action |
|---|---|---|
| Notice & Consent | Explicit unchecked Gemini video-processing consent checkbox in onboarding. | Finalize legal wording & link Privacy Policy. |
| Purpose Limitation | Scopes restricted to `youtube.upload`, `youtube.readonly`, `youtube.force-ssl`. | Verify scope justification for Google OAuth review. |
| Data Minimization | No telemetry/tracking; local-first storage; sanitized diagnostic preview. | Confirm website collects zero unnecessary data. |
| Withdrawal & Deletion | Users can revoke OAuth, remove DPAPI Gemini key, and delete local app data on uninstall. | Document SLA for support email requests. |
| Security Safeguards | DPAPI by default for fresh installs; loopback + Host/Origin/CSRF protections. | Complete production `token.json` DPAPI migration (separate approval). |
| Grievance Contact | Official email: `dexport.support@gmail.com`. | Legal entity / grievance officer identity TBD. |
| Children's Data | Mandatory explicit **Made for Kids** selection on uploads. | Legal review of age-related obligations. |
| Cross-Border Processing | MP4 videos sent to Google Gemini API when user invokes AI metadata. | Disclose clearly in Privacy Policy & first-run consent. |
