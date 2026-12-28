# DexPort V1 — Design Specification (`v0.12.8-rc8`)

> **Visual Baseline:** Owner-accepted `RC6-R1` Classic UI (`11/11` native PASS), owner-approved 6-screen onboarding, owner-approved 12-screen animated installer (`54`-strand waves), and existing cinematic website (`D:\DexPort Website\DexPort Website\`).

## 1. Shared Design System Tokens
- **Palette:** Near-black `#0a0a0c` / `#0b0b0d` canvas, dark charcoal `#141417` / `#19191d` surfaces, `#e50914` / `#d90d17` crimson primary accents, muted borders `#29272b` / `#40383c`, `#22c55e` green reserved exclusively for genuine healthy/success states.
- **Typography:** Desktop uses bundled offline `Outfit`, `Plus Jakarta Sans`, `Inter` (`static/`); Website uses `Inter Variable` with `Segoe UI Variable` / `Segoe UI` system fallback.
- **Icons:** Bundled Lucide SVG family (ISC). Zero external CDN icon dependencies in desktop app.
- **Motion:** Respects `prefers-reduced-motion`, `body.reduced-motion` (`low_resource`), and `body.su-window-hidden`.

## 2. Modified Interfaces in RC8
### A. Settings → Diagnostics → Export Diagnostics Modal (Decision 36)
- Uses existing `supModal` shell (no new design system).
- Structure: `Export Diagnostics` heading · *Review information before sharing.* · *Nothing is transmitted automatically.* · Included information list · Excluded information list · Actions: `Close`, `Preview report`, `Export locally`.
- Removes duplicate legacy direct-download listener.

### B. Settings → Diagnostics → Support the Dev Card (Decision 37)
- Existing `.dxp-support-details` expandable card with inline red heart icon.
- Heading: `Support the Dev` · Tagline: `Built independently. Made for creators.`
- Badge: `Payments disabled (preview)`.
- Displays disabled conceptual reference chips (`₹29`, `₹49`, `₹99`, `Custom amount`) and disabled `Support DexPort (Unavailable)` button with clear disclaimer.

### C. Gemini Upload Consent Dialog (Decision 17)
- Uses existing `showConfirmDialog` shell.
- Adds concise disclosure for remote Files API temporary retention (deleted post-analysis; up to 48h if cleanup fails), free-tier vs paid-tier Google data-processing differences, and revocability in **Settings → AI & Metadata**.

### D. Website Compact Download Confirmation Modal (Decision 33)
- Built in `site/src/styles/release-pages.css` + `site/src/download-modal.js` using exact existing website CSS variables (`--canvas`, `--panel`, `--panel-deep`, `--line`, `--frame-line`, `--red`, `--red-light`, `--text`, `--muted`).
- Zero inline styles/scripts — 100% compliant with strict CSP (`site/_headers`).
- Contains: DexPort branding, `Ready for autopilot?`, real status (`Unpublished (pending approval)`), Windows x64, `Pending approved release` size, Free pricing, `Unsigned private candidate`, disabled `Download for Windows (Unavailable)` CTA, platform-mismatch warning, and links to Requirements / Verify download / Release notes.

### E. Website Supporting Pages & Minimal Navigation (Decision 32)
- Preserves headerless & footerless landing page, cinematic reveal, trails, product showcases, and magnifying-lens effects intact.
- Adds single discreet `.closing-links` strip (`Privacy · Terms · License · Support · Releases · Security`) inside `.closing`.
- Clean supporting pages: `/privacy`, `/terms`, `/license`, `/support`, `/releases`, `/security`.

## 3. Unavailable External Visual References
- Historical external ChatGPT preview URLs referenced in prior stages are **not** stored inside the local workspace. Exact pixel-by-pixel comparison against those external previews is therefore marked **pending owner review** — never assumed complete.
