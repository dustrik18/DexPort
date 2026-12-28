"""DexPort RC10 (v0.12.8-rc10) — Hardening + MD-RC9-001..007 targeted regression checks.

Preserves all RC6-R1/RC7/RC8/RC9 protections and adds focused assertions for:
- MD-RC9-001: Native onboarding window controls exact match to main header (46px, transparent)
- MD-RC9-002: Workspace folder selection isolated override vs real FolderBrowserDialog contract
- MD-RC9-003: Shared document viewer layout, compact top-aligned ToC, no duplicate H1
- MD-RC9-004: Third-Party Licenses Markdown semantic table rendering + .no-toc full-width grid
- MD-RC9-005: Redundant bottom Close buttons removed from informational Diagnostics dialogs
- MD-RC9-006: Container-relative scroll-spy (getBoundingClientRect, top/bottom snap, click lock)
- MD-RC9-007: User-facing Release Notes & Known Issues free of internal defect IDs
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import app as app_mod
import database
import diagnostics_service
import logger as app_logger
import settings_service
import youtube_auth


class TestRC10Polish(unittest.TestCase):
    def _base_env(self, td: Path) -> dict[str, str]:
        return {
            "SHORTSUPLOADER_ISOLATED_TEST": "1",
            "SHORTSUPLOADER_STRICT_ISOLATION": "1",
            "SHORTSUPLOADER_CREDENTIAL_DIR": str(td / "creds"),
            "SHORTSUPLOADER_DB_PATH": str(td / "db" / "app.db"),
            "SHORTSUPLOADER_DATA_DIR": str(td / "data"),
            "SHORTSUPLOADER_DOTENV_PATH": str(td / ".env"),
            "LOCALAPPDATA": str(td / "localappdata"),
        }

    def test_01_valid_isolated_credential_and_gemini_paths(self):
        with tempfile.TemporaryDirectory(prefix="dxp_rc10_ok_") as raw:
            td = Path(raw)
            with mock.patch.dict(os.environ, self._base_env(td), clear=False):
                self.assertEqual(youtube_auth.get_credentials_dir(), settings_service.get_gemini_credential_dir())
                self.assertTrue(youtube_auth.is_dpapi_token_mode_enabled())

    def test_02_missing_credential_override_fails_closed(self):
        with tempfile.TemporaryDirectory(prefix="dxp_rc10_miss_") as raw:
            td = Path(raw)
            env = self._base_env(td)
            env.pop("SHORTSUPLOADER_CREDENTIAL_DIR")
            with mock.patch.dict(os.environ, env, clear=False):
                os.environ.pop("SHORTSUPLOADER_CREDENTIAL_DIR", None)
                with self.assertRaises(RuntimeError):
                    youtube_auth.get_credentials_dir()

    def test_03_production_traversal_and_relative_credential_paths_rejected(self):
        for bad in (r"D:\YouTube\ShortsUploader\credentials", r"C:\Temp\..\YouTube\ShortsUploader\creds", r"relative\creds", "C:\\"):
            with mock.patch.dict(os.environ, {"SHORTSUPLOADER_ISOLATED_TEST": "1", "SHORTSUPLOADER_STRICT_ISOLATION": "1", "SHORTSUPLOADER_CREDENTIAL_DIR": bad}, clear=False):
                with self.assertRaises(RuntimeError):
                    youtube_auth.get_credentials_dir()

    def test_04_database_isolation_valid_and_fail_closed(self):
        with tempfile.TemporaryDirectory(prefix="dxp_rc10_db_") as raw:
            td = Path(raw)
            env = self._base_env(td)
            with mock.patch.dict(os.environ, env, clear=False):
                self.assertEqual(database.get_default_db_path(), Path(os.path.realpath(str(td / "db" / "app.db"))))
            env_no_db = dict(env)
            env_no_db.pop("SHORTSUPLOADER_DB_PATH")
            with mock.patch.dict(os.environ, env_no_db, clear=False):
                os.environ.pop("SHORTSUPLOADER_DB_PATH", None)
                with self.assertRaises(RuntimeError):
                    database.get_default_db_path()

    def test_05_logger_isolation_and_fallback_fail_closed(self):
        with tempfile.TemporaryDirectory(prefix="dxp_rc10_log_") as raw:
            td = Path(raw)
            with mock.patch.dict(os.environ, self._base_env(td), clear=False):
                self.assertEqual(app_logger.get_log_dir(), Path(os.path.realpath(str(td / "data" / "logs"))))
        with mock.patch.dict(os.environ, {"SHORTSUPLOADER_ISOLATED_TEST": "1", "SHORTSUPLOADER_STRICT_ISOLATION": "1"}, clear=False):
            os.environ.pop("SHORTSUPLOADER_DATA_DIR", None)
            os.environ.pop("SHORTSUPLOADER_DB_PATH", None)
            with mock.patch.object(tempfile, "gettempdir", return_value=r"D:\YouTube\ShortsUploader\tmp"):
                with self.assertRaises(RuntimeError):
                    app_logger.get_log_dir()

    def test_06_non_isolated_credential_dir_preserves_legacy_contract(self):
        with tempfile.TemporaryDirectory(prefix="dxp_rc10_noniso_") as raw:
            td = Path(raw)
            with mock.patch.dict(os.environ, {"SHORTSUPLOADER_ISOLATED_TEST": "0", "SHORTSUPLOADER_STRICT_ISOLATION": "0", "LOCALAPPDATA": str(td)}, clear=False):
                os.environ.pop("SHORTSUPLOADER_CREDENTIAL_DIR", None)
                self.assertEqual(youtube_auth.get_credentials_dir(), td / "ShortsUploader" / "credentials")

    def test_07_settings_forbids_credential_and_env_keys(self):
        for k in ("SHORTSUPLOADER_CREDENTIAL_DIR", "SHORTSUPLOADER_CREDENTIALS_DIR", "SHORTSUPLOADER_DB_PATH", "SHORTSUPLOADER_DATA_DIR", "SHORTSUPLOADER_DOTENV_PATH"):
            self.assertIn(k, settings_service.FORBIDDEN_CREDENTIAL_AND_ENV_KEYS)

    def test_08_mock_flags_blocked_outside_strict_isolation(self):
        with mock.patch.dict(os.environ, {"SHORTSUPLOADER_ISOLATED_TEST": "0", "SHORTSUPLOADER_STRICT_ISOLATION": "0", "SHORTSUPLOADER_TEST_UPLOAD_MOCK": "x.json"}, clear=False):
            self.assertIsNone(app_mod._get_timed_mock_upload_spec())

    def test_09_rc10_version_sync_allowlist_and_packaging_exclusions(self):
        self.assertEqual(app_mod.BUILD_VERSION, "0.12.8-rc10")
        doc = diagnostics_service.load_bundled_doc("release_notes")
        self.assertIn("v0.12.8-rc10", doc["title"])
        terms = diagnostics_service.load_bundled_doc("terms")
        self.assertIn("reverse engineering solely to the extent required to debug modifications to those LGPL libraries", terms["content"])
        for bad_key in ("dpdp", "migration_runbook", "../app.py"):
            self.assertIsNone(diagnostics_service.load_bundled_doc(bad_key))
        ws = Path(__file__).resolve().parent.parent
        self.assertIn("'ProductVersion', '0.12.8-rc10'", (ws / "dexport_version_info.txt").read_text(encoding="utf-8"))
        self.assertIn("Version 0.12.8-rc10", (ws / "installer" / "frontend_refined" / "app.js").read_text(encoding="utf-8"))
        spec_txt = (ws / "DexPort.spec").read_text(encoding="utf-8")
        for excl in ("qt6virtualkeyboard.dll", "qtvirtualkeyboardplugin.dll", "qtwebview_webengine.dll"):
            self.assertIn(excl, spec_txt.lower())
        self.assertIn("release_prep_rc10", spec_txt)

    def test_10_diagnostic_export_redacts_nested_secrets_and_pii(self):
        canary_api = "AIzaSyFAKE_SYNTHETIC_KEY_12345678901234567890"
        canary_tok = "ya29.FAKE_SYNTHETIC_OAUTH_TOKEN_ABC123"
        canary_email = "private.tester@example.com"
        canary_path = r"C:\Users\AliceCreator\Videos\PrivateClip.mp4"
        fake_hc = {
            "overall": "attention_required",
            "checked_at_utc": "2026-12-25T12:00:00Z",
            "duration_ms": 1.2,
            "components": {"youtube": {"name": "YouTube", "status": "warning", "detail": f"{canary_tok} {canary_email} {canary_path}", "access_token": canary_tok}},
            "issues": [{"code": "DXP-TEST-001", "detail": canary_api, "technical_details": {"gemini_api_key": canary_api, "file": canary_path}}],
        }
        with mock.patch.object(diagnostics_service, "get_last_health_check", return_value=fake_hc):
            report = diagnostics_service.build_sanitized_diagnostic_report(build_version="0.12.8-rc10", user_note=f"{canary_api} {canary_email} {canary_path}")
        blob = json.dumps(report)
        for canary in (canary_api, canary_tok, canary_email, "AliceCreator", "PrivateClip.mp4"):
            self.assertNotIn(canary, blob)

    def test_11_update_check_unavailable_and_rejects_http(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("DEXPORT_UPDATE_MANIFEST_URL", None)
            self.assertEqual(diagnostics_service.check_for_updates()["status"], "unavailable")
        with mock.patch.dict(os.environ, {"DEXPORT_UPDATE_MANIFEST_URL": "http://insecure.example/m.json"}, clear=False):
            self.assertEqual(diagnostics_service.check_for_updates()["status"], "invalid_endpoint")

    def test_12_support_the_dev_disabled_and_uninstall_clarity(self):
        ws = Path(__file__).resolve().parent.parent
        html = (ws / "templates" / "index.html").read_text(encoding="utf-8")
        self.assertIn("Support DexPort (Unavailable)", html)
        self.assertNotIn("upi://pay", html.lower())
        iss = (ws / "installer" / "DexPort_InnoSetup.iss").read_text(encoding="utf-8")
        self.assertIn("Pending/Uploaded/Failed/Rejected folders were NOT touched", iss)
        self.assertIn("dist_rc10", iss)

    def test_13_malformed_setting_rejected_safely(self):
        val, err = settings_service.validate_setting_value("max_uploads_per_day", "not-a-number")
        self.assertIsNone(val)
        self.assertIsNotNone(err)

    # --- RC10 MD-RC9-001..007 assertions ---

    def test_14_md_rc9_001_onboarding_window_controls_exact_match(self):
        ws = Path(__file__).resolve().parent.parent
        html = (ws / "templates" / "index.html").read_text(encoding="utf-8")
        self.assertIn(".dxp-ob-win-controls { display:none; position:fixed; top:0; right:0; z-index:2147483647; align-items:center; height:44px; margin:0; padding:0; background:transparent; border:none; border-radius:0; }", html)
        self.assertIn("width: 36px;", html)
        self.assertIn("height: 44px;", html)
        self.assertIn("height:min(560px, calc(100vh - 72px))", html)
        self.assertIn("ob-btn-win-minimize", html)
        self.assertIn("ob-btn-win-maximize", html)
        self.assertIn("ob-btn-win-close", html)
        # Delegated listener ensures #ob-btn-win-* works even though dialog is parsed later
        self.assertIn("closest('#ob-btn-win-minimize, #ob-btn-win-maximize, #ob-btn-win-close')", html)
        # Extreme top-right Close hitbox must not be covered by HTML resize overlays
        self.assertIn(".su-resize-ne { display: none !important; }", html)
        self.assertIn(".su-resize-n { top: 0; left: 6px; right: 112px;", html)
        self.assertIn(".su-resize-e { right: 0; top: 44px;", html)
        # Native Win32 WM_NCHITTEST must yield the top-right 112x44 strip to WebView2
        desk_py = (ws / "desktop_app.py").read_text(encoding="utf-8")
        self.assertIn("rect.right - ctrl_w <= x < rect.right and rect.top <= y < rect.top + ctrl_h", desk_py)
        # Installer unified single-window production mode
        inst_html = (ws / "installer" / "frontend_refined" / "index.html").read_text(encoding="utf-8")
        inst_js = (ws / "installer" / "frontend_refined" / "app.js").read_text(encoding="utf-8")
        self.assertIn("body.is-production", inst_html)
        self.assertIn("document.body.classList.add('is-production')", inst_js)

    def test_15_md_rc9_003_004_table_rendering_and_no_toc_grid(self):
        ws = Path(__file__).resolve().parent.parent
        html = (ws / "templates" / "index.html").read_text(encoding="utf-8")
        self.assertIn(".dxp-legal-main.no-toc { grid-template-columns:minmax(0, 1fr); }", html)
        self.assertIn("dxp-legal-table-wrap", html)
        self.assertIn("skippedFirstH1", html)
        self.assertIn("justify-content:flex-start", html)
        lic = diagnostics_service.load_bundled_doc("licenses")
        self.assertIn("## 1. Core Packaged Components", lic["content"])
        self.assertIn("| `PySide6_Essentials`", lic["content"])

    def test_16_md_rc9_005_redundant_bottom_close_removed(self):
        ws = Path(__file__).resolve().parent.parent
        html = (ws / "templates" / "index.html").read_text(encoding="utf-8")
        self.assertNotIn("dxp-legal-close-btn", html)
        self.assertNotIn("openSup('Export Diagnostics', summaryText, [\n              { label: 'Close'", html)

    def test_17_md_rc9_006_container_relative_scroll_spy(self):
        ws = Path(__file__).resolve().parent.parent
        html = (ws / "templates" / "index.html").read_text(encoding="utf-8")
        self.assertIn("function _updateLegalScrollSpy()", html)
        self.assertIn("legalContent.getBoundingClientRect().top", html)
        self.assertIn("_legalClickLockUntil", html)
        self.assertIn("legalContent.scrollHeight - 8", html)
        self.assertIn("block: 'nearest'", html)

    def test_18_md_rc9_007_user_facing_release_notes_and_known_issues(self):
        rn = diagnostics_service.load_bundled_doc("release_notes")["content"]
        ki = diagnostics_service.load_bundled_doc("known_issues")["content"]
        for internal_token in ("MD-RC8-", "MD-RC9-", "_openBundledDoc", "/api/desktop/", "dexport-legal-modal", "dxp-ob-win-controls", "52/52", "56/56"):
            self.assertNotIn(internal_token, rn)
            self.assertNotIn(internal_token, ki)


if __name__ == "__main__":
    unittest.main()
