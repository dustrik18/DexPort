"""DexPort RC9 (v0.12.8-rc9) — Complete hardening + MD-RC8-001..004 refinement tests.

Ports all non-version-pinned checks from RC6-R1/RC7/RC8 and adds focused checks for:
- MD-RC8-001: Structured legal document viewer (ToC, scroll-spy, safe links, Draft badge)
- MD-RC8-002: Safe outside-click dismissal & focus restoration (safety exceptions preserved)
- MD-RC8-003: Native onboarding window controls wired to frameless desktop bridge
- MD-RC8-004: Minimal professional website download confirmation (3-col meta, 4 accordions)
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


class TestRC9Refinements(unittest.TestCase):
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
        with tempfile.TemporaryDirectory(prefix="dxp_rc9_ok_") as raw:
            td = Path(raw)
            with mock.patch.dict(os.environ, self._base_env(td), clear=False):
                cdir = youtube_auth.get_credentials_dir()
                gdir = settings_service.get_gemini_credential_dir()
                expected = Path(os.path.realpath(str(td / "creds")))
                self.assertEqual(cdir, expected)
                self.assertEqual(gdir, expected)
                self.assertTrue(youtube_auth.is_dpapi_token_mode_enabled())

    def test_02_missing_credential_override_fails_closed(self):
        with tempfile.TemporaryDirectory(prefix="dxp_rc9_miss_") as raw:
            td = Path(raw)
            env = self._base_env(td)
            env.pop("SHORTSUPLOADER_CREDENTIAL_DIR")
            with mock.patch.dict(os.environ, env, clear=False):
                os.environ.pop("SHORTSUPLOADER_CREDENTIAL_DIR", None)
                with self.assertRaises(RuntimeError):
                    youtube_auth.get_credentials_dir()

    def test_03_production_traversal_and_relative_credential_paths_rejected(self):
        for bad in (
            r"D:\YouTube\ShortsUploader\credentials",
            r"C:\Temp\..\YouTube\ShortsUploader\creds",
            r"relative\creds",
            "C:\\",
        ):
            with self.subTest(bad=bad):
                with mock.patch.dict(
                    os.environ,
                    {"SHORTSUPLOADER_ISOLATED_TEST": "1", "SHORTSUPLOADER_STRICT_ISOLATION": "1", "SHORTSUPLOADER_CREDENTIAL_DIR": bad},
                    clear=False,
                ):
                    with self.assertRaises(RuntimeError):
                        youtube_auth.get_credentials_dir()

    def test_04_database_isolation_valid_and_fail_closed(self):
        with tempfile.TemporaryDirectory(prefix="dxp_rc9_db_") as raw:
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
        with tempfile.TemporaryDirectory(prefix="dxp_rc9_log_") as raw:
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
        with tempfile.TemporaryDirectory(prefix="dxp_rc9_noniso_") as raw:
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

    def test_09_rc9_version_sync_allowlist_and_packaging_exclusions(self):
        self.assertEqual(app_mod.BUILD_VERSION, "0.12.8-rc9")
        doc = diagnostics_service.load_bundled_doc("release_notes")
        self.assertIsNotNone(doc)
        self.assertIn("v0.12.8-rc9", doc["title"])
        terms = diagnostics_service.load_bundled_doc("terms")
        self.assertIn("reverse engineering solely to the extent required to debug modifications to those LGPL libraries", terms["content"])
        for bad_key in ("dpdp", "migration_runbook", "../app.py", "privacy/../../app.py"):
            self.assertIsNone(diagnostics_service.load_bundled_doc(bad_key))
        ws = Path(__file__).resolve().parent.parent
        self.assertIn("'ProductVersion', '0.12.8-rc9'", (ws / "dexport_version_info.txt").read_text(encoding="utf-8"))
        self.assertIn("Version 0.12.8-rc9", (ws / "installer" / "frontend_refined" / "app.js").read_text(encoding="utf-8"))
        spec_txt = (ws / "DexPort.spec").read_text(encoding="utf-8")
        for excl in ("qt6virtualkeyboard.dll", "qtvirtualkeyboardplugin.dll", "qtwebview_webengine.dll"):
            self.assertIn(excl, spec_txt.lower())
        self.assertIn("release_prep_rc9", spec_txt)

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
            report = diagnostics_service.build_sanitized_diagnostic_report(build_version="0.12.8-rc9", user_note=f"{canary_api} {canary_email} {canary_path}")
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
        self.assertEqual(html.count("getElementById('btn-export-diagnostics')"), 1)
        iss = (ws / "installer" / "DexPort_InnoSetup.iss").read_text(encoding="utf-8")
        self.assertIn("Pending/Uploaded/Failed/Rejected folders were NOT touched", iss)
        self.assertIn("dist_rc9", iss)

    def test_13_malformed_setting_rejected_safely(self):
        val, err = settings_service.validate_setting_value("max_uploads_per_day", "not-a-number")
        self.assertIsNone(val)
        self.assertIsNotNone(err)

    # --- RC9 MD-RC8-001..004 focused assertions ---

    def test_14_md_rc8_001_legal_document_viewer_structure(self):
        ws = Path(__file__).resolve().parent.parent
        html = (ws / "templates" / "index.html").read_text(encoding="utf-8")
        for needle in (
            'id="dexport-legal-modal"',
            'id="dxp-legal-toc"',
            'id="dxp-legal-content"',
            'id="dxp-legal-badge"',
            'id="dxp-legal-close-btn"',
            "Legal &amp; Privacy",
            "function openLegalDoc(",
            "function _renderLegalMarkdown(",
            "/^(https?:\\/\\/|mailto:)/i",
        ):
            self.assertIn(needle, html)

    def test_15_md_rc8_002_outside_click_dismissal_and_safety_exceptions(self):
        ws = Path(__file__).resolve().parent.parent
        html = (ws / "templates" / "index.html").read_text(encoding="utf-8")
        self.assertIn("if (ev.target === supModal) closeSup(false)", html)
        self.assertIn("if (ev.target === legalModal) closeLegalDoc()", html)
        # Onboarding dialog must NOT dismiss on backdrop click
        self.assertNotIn("if (ev.target === obModal)", html)
        self.assertNotIn("if (ev.target === ob)", html)

    def test_16_md_rc8_003_native_onboarding_window_controls(self):
        ws = Path(__file__).resolve().parent.parent
        html = (ws / "templates" / "index.html").read_text(encoding="utf-8")
        for needle in (
            'id="ob-win-controls"',
            'id="ob-btn-win-minimize"',
            'id="ob-btn-win-maximize"',
            'id="ob-btn-win-close"',
            "window.__suSendWindowAction = sendWindowAction;",
            "document.getElementById('ob-btn-win-maximize')",
        ):
            self.assertIn(needle, html)

    def test_17_md_rc8_004_minimal_website_download_modal(self):
        web = Path(r"D:\DexPort Website\DexPort Website\site")
        if not web.is_dir():
            self.skipTest("Website repo not present")
        html = (web / "index.html").read_text(encoding="utf-8")
        self.assertNotIn("Explore the app", html)
        for needle in (
            "Ready for autopilot?",
            "dxp-dl-meta-grid",
            "Download size",
            "Built for",
            "System requirements",
            "Release notes",
            "Security &amp; verification",
            "Additional information",
            "disabled aria-disabled=\"true\"",
        ):
            self.assertIn(needle, html)
        self.assertEqual(html.count('class="dxp-dl-acc"'), 4)
        self.assertNotIn("64.34 MB", html)
        self.assertIn("restoreFocus", (web / "src" / "download-modal.js").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
