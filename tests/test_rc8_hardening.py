"""DexPort RC8 (v0.12.8-rc8) — Consolidated isolation, security, privacy, support,
versioning, and packaging regression checks.

Ports all non-version-pinned protections from tests/test_rc6_isolation_and_version.py
and tests/test_rc7_hardening.py without deleting historical tests, and adds RC8-specific
verification for diagnostic nested PII/secret redaction, Support the Dev disabled state,
update-manifest trust validation, and malformed config handling.

Uses disposable temporary sentinel directories and synthetic canaries only.
Never accesses production data, credentials, media, or live APIs.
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


class TestRC8Hardening(unittest.TestCase):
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

    # --- Ported RC6-R1 isolation & fail-closed protections ---

    def test_01_valid_isolated_credential_and_gemini_paths(self):
        with tempfile.TemporaryDirectory(prefix="dxp_rc8_ok_") as raw:
            td = Path(raw)
            with mock.patch.dict(os.environ, self._base_env(td), clear=False):
                cdir = youtube_auth.get_credentials_dir()
                gdir = settings_service.get_gemini_credential_dir()
                expected = Path(os.path.realpath(str(td / "creds")))
                self.assertEqual(cdir, expected)
                self.assertEqual(gdir, expected)
                self.assertTrue(cdir.is_dir())
                self.assertEqual(youtube_auth.get_channel_cache_file().parent, expected)
                self.assertEqual(youtube_auth.get_channel_avatar_file().parent, expected.parent)
                self.assertTrue(youtube_auth.is_dpapi_token_mode_enabled())

    def test_02_missing_credential_override_fails_closed(self):
        with tempfile.TemporaryDirectory(prefix="dxp_rc8_miss_") as raw:
            td = Path(raw)
            env = self._base_env(td)
            env.pop("SHORTSUPLOADER_CREDENTIAL_DIR")
            with mock.patch.dict(os.environ, env, clear=False):
                os.environ.pop("SHORTSUPLOADER_CREDENTIAL_DIR", None)
                with self.assertRaises(RuntimeError):
                    youtube_auth.get_credentials_dir()

    def test_03_production_traversal_and_relative_credential_paths_rejected(self):
        bad_values = [
            r"D:\YouTube\ShortsUploader\credentials",
            r"d:\youtube\shortsuploader\sub\creds",
            r"C:\Temp\..\YouTube\ShortsUploader\creds",
            r"relative\creds",
            "C:\\",
        ]
        for bad in bad_values:
            with self.subTest(bad=bad):
                with mock.patch.dict(
                    os.environ,
                    {
                        "SHORTSUPLOADER_ISOLATED_TEST": "1",
                        "SHORTSUPLOADER_STRICT_ISOLATION": "1",
                        "SHORTSUPLOADER_CREDENTIAL_DIR": bad,
                    },
                    clear=False,
                ):
                    with self.assertRaises(RuntimeError):
                        youtube_auth.get_credentials_dir()

    def test_04_database_isolation_valid_and_fail_closed(self):
        with tempfile.TemporaryDirectory(prefix="dxp_rc8_db_") as raw:
            td = Path(raw)
            env = self._base_env(td)
            with mock.patch.dict(os.environ, env, clear=False):
                db_p = database.get_default_db_path()
                self.assertEqual(db_p, Path(os.path.realpath(str(td / "db" / "app.db"))))
                self.assertTrue(db_p.parent.is_dir())

            env_no_db = dict(env)
            env_no_db.pop("SHORTSUPLOADER_DB_PATH")
            with mock.patch.dict(os.environ, env_no_db, clear=False):
                os.environ.pop("SHORTSUPLOADER_DB_PATH", None)
                with self.assertRaises(RuntimeError):
                    database.get_default_db_path()

            for bad_db in (
                r"D:\YouTube\ShortsUploader\uploads.db",
                r"d:\youtube\shortsuploader\nested\x.db",
                r"relative.db",
                r"C:\temp\..\temp\x.db",
            ):
                with self.subTest(bad_db=bad_db):
                    with mock.patch.dict(
                        os.environ,
                        {"SHORTSUPLOADER_ISOLATED_TEST": "1", "SHORTSUPLOADER_DB_PATH": bad_db},
                        clear=False,
                    ):
                        with self.assertRaises(RuntimeError):
                            database.get_default_db_path()

    def test_05_logger_isolation_and_fallback_fail_closed(self):
        with tempfile.TemporaryDirectory(prefix="dxp_rc8_log_") as raw:
            td = Path(raw)
            with mock.patch.dict(os.environ, self._base_env(td), clear=False):
                ld = app_logger.get_log_dir()
                self.assertEqual(ld, Path(os.path.realpath(str(td / "data" / "logs"))))
                self.assertNotIn("shortsuploader", str(ld).lower())

            with mock.patch.dict(
                os.environ,
                {
                    "SHORTSUPLOADER_ISOLATED_TEST": "1",
                    "SHORTSUPLOADER_DATA_DIR": r"D:\YouTube\ShortsUploader\logs",
                },
                clear=False,
            ):
                with self.assertRaises(RuntimeError):
                    app_logger.get_log_dir()

            with mock.patch.dict(
                os.environ,
                {
                    "SHORTSUPLOADER_ISOLATED_TEST": "1",
                    "SHORTSUPLOADER_STRICT_ISOLATION": "1",
                    "SHORTSUPLOADER_DB_PATH": r"D:\YouTube\ShortsUploader\uploads.db",
                },
                clear=False,
            ):
                os.environ.pop("SHORTSUPLOADER_DATA_DIR", None)
                with self.assertRaises(RuntimeError):
                    app_logger.get_log_dir()

            with mock.patch.dict(
                os.environ,
                {"SHORTSUPLOADER_ISOLATED_TEST": "1", "SHORTSUPLOADER_STRICT_ISOLATION": "1"},
                clear=False,
            ):
                os.environ.pop("SHORTSUPLOADER_DATA_DIR", None)
                os.environ.pop("SHORTSUPLOADER_DB_PATH", None)
                with mock.patch.object(tempfile, "gettempdir", return_value=r"D:\YouTube\ShortsUploader\tmp"):
                    with self.assertRaises(RuntimeError):
                        app_logger.get_log_dir()

    def test_06_non_isolated_credential_dir_preserves_legacy_contract(self):
        with tempfile.TemporaryDirectory(prefix="dxp_rc8_noniso_") as raw:
            td = Path(raw)
            clean_env = {
                "SHORTSUPLOADER_ISOLATED_TEST": "0",
                "SHORTSUPLOADER_STRICT_ISOLATION": "0",
                "LOCALAPPDATA": str(td),
            }
            with mock.patch.dict(os.environ, clean_env, clear=False):
                os.environ.pop("SHORTSUPLOADER_CREDENTIAL_DIR", None)
                cdir = youtube_auth.get_credentials_dir()
                self.assertEqual(cdir, td / "ShortsUploader" / "credentials")

    def test_07_settings_forbids_credential_and_env_keys(self):
        for k in (
            "SHORTSUPLOADER_CREDENTIAL_DIR",
            "SHORTSUPLOADER_CREDENTIALS_DIR",
            "SHORTSUPLOADER_DB_PATH",
            "SHORTSUPLOADER_DATA_DIR",
            "SHORTSUPLOADER_DOTENV_PATH",
        ):
            self.assertIn(k, settings_service.FORBIDDEN_CREDENTIAL_AND_ENV_KEYS)
        if hasattr(settings_service, "update_setting"):
            ok, _ = settings_service.update_setting("SHORTSUPLOADER_CREDENTIAL_DIR", r"C:\evil")
            self.assertFalse(ok)

    # --- RC7 mock-gate protection ---

    def test_08_mock_flags_blocked_outside_strict_isolation(self):
        with mock.patch.dict(
            os.environ,
            {
                "SHORTSUPLOADER_ISOLATED_TEST": "0",
                "SHORTSUPLOADER_STRICT_ISOLATION": "0",
                "SHORTSUPLOADER_TEST_UPLOAD_MOCK": "dummy.json",
                "SHORTSUPLOADER_TEST_GEMINI_MOCK": "dummy.json",
            },
            clear=False,
        ):
            self.assertIsNone(app_mod._get_timed_mock_upload_spec())
            with app_mod.app.test_client() as client:
                with mock.patch("google.genai.Client", side_effect=OSError("no net")):
                    r = client.post(
                        "/api/settings/gemini-key/verify",
                        json={"api_key": "SYNTH_TEST_KEY"},
                        headers={"Origin": "http://127.0.0.1:5000", "Host": "127.0.0.1:5000"},
                        environ_base={"REMOTE_ADDR": "127.0.0.1"},
                    )
                    self.assertNotEqual(r.status_code, 200)

    # --- RC8 version sync, doc allowlist & spec exclusions ---

    def test_09_rc8_version_sync_allowlist_and_packaging_exclusions(self):
        self.assertEqual(app_mod.BUILD_VERSION, "0.12.8-rc8")
        doc = diagnostics_service.load_bundled_doc("release_notes")
        self.assertIsNotNone(doc)
        self.assertIn("v0.12.8-rc8", doc["title"])
        terms = diagnostics_service.load_bundled_doc("terms")
        self.assertIsNotNone(terms)
        self.assertIn("reverse engineering solely to the extent required to debug modifications to those LGPL libraries", terms["content"])

        # Internal docs & traversal MUST be rejected
        for bad_key in ("dpdp", "migration_runbook", "../app.py", "..\\app.py", "privacy/../../app.py"):
            self.assertIsNone(diagnostics_service.load_bundled_doc(bad_key))

        ws = Path(__file__).resolve().parent.parent
        vi = (ws / "dexport_version_info.txt").read_text(encoding="utf-8")
        self.assertIn("filevers=(0, 12, 8, 0)", vi)
        self.assertIn("'FileVersion', '0.12.8.0'", vi)
        self.assertIn("'ProductVersion', '0.12.8-rc8'", vi)

        inst_js = (ws / "installer" / "frontend_refined" / "app.js").read_text(encoding="utf-8")
        self.assertIn("Version 0.12.8-rc8", inst_js)
        self.assertNotIn("Version 0.12.8-rc7", inst_js)

        spec_txt = (ws / "DexPort.spec").read_text(encoding="utf-8")
        for excl in ("qt6virtualkeyboard.dll", "qtvirtualkeyboardplugin.dll", "qtwebview_webengine.dll"):
            self.assertIn(excl, spec_txt.lower())
        self.assertIn("release_prep_rc8", spec_txt)
        list_block = spec_txt.split("_PUBLIC_LEGAL_DOCS = [", 1)[1].split("]", 1)[0]
        self.assertNotIn("INDIAN_DPDP_COMPLIANCE_MATRIX.md", list_block)
        self.assertNotIn("PRODUCTION_DPAPI_MIGRATION_RUNBOOK.md", list_block)

    # --- RC8 new privacy, support, update, and malformed-config checks ---

    def test_10_diagnostic_export_redacts_nested_secrets_and_pii(self):
        canary_api = "AIzaSyFAKE_SYNTHETIC_KEY_12345678901234567890"
        canary_tok = "ya29.FAKE_SYNTHETIC_OAUTH_TOKEN_ABC123"
        canary_email = "private.tester@example.com"
        canary_path = r"C:\Users\AliceCreator\Videos\PrivateClip.mp4"
        fake_hc = {
            "overall": "attention_required",
            "checked_at_utc": "2026-12-25T12:00:00Z",
            "duration_ms": 1.2,
            "components": {
                "youtube": {
                    "name": "YouTube",
                    "status": "warning",
                    "detail": f"token={canary_tok} user={canary_email} path={canary_path}",
                    "access_token": canary_tok,
                }
            },
            "issues": [
                {
                    "code": "DXP-TEST-001",
                    "detail": f"api_key={canary_api} contact {canary_email}",
                    "technical_details": {"gemini_api_key": canary_api, "file": canary_path},
                }
            ],
        }
        with mock.patch.object(diagnostics_service, "get_last_health_check", return_value=fake_hc):
            report = diagnostics_service.build_sanitized_diagnostic_report(
                build_version="0.12.8-rc8",
                user_note=f"Error with {canary_api}, {canary_tok}, {canary_email}, {canary_path}",
            )
        blob = json.dumps(report)
        for canary in (canary_api, canary_tok, canary_email, "AliceCreator", "PrivateClip.mp4"):
            self.assertNotIn(canary, blob)
        self.assertIn("dexport.support@gmail.com", blob)
        self.assertIn("Nothing is transmitted automatically", report["privacy_notice"])
        self.assertTrue(report["included_categories"])
        self.assertTrue(report["excluded_categories"])

    def test_11_update_check_unavailable_and_rejects_http(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("DEXPORT_UPDATE_MANIFEST_URL", None)
            res = diagnostics_service.check_for_updates()
            self.assertTrue(res["ok"])
            self.assertEqual(res["status"], "unavailable")
            self.assertFalse(res["update_available"])

        with mock.patch.dict(os.environ, {"DEXPORT_UPDATE_MANIFEST_URL": "http://insecure.example/manifest.json"}, clear=False):
            res = diagnostics_service.check_for_updates()
            self.assertFalse(res["ok"])
            self.assertEqual(res["status"], "invalid_endpoint")

    def test_12_support_the_dev_disabled_and_uninstall_clarity(self):
        ws = Path(__file__).resolve().parent.parent
        html = (ws / "templates" / "index.html").read_text(encoding="utf-8")
        self.assertIn("Support the Dev", html)
        self.assertIn("Built independently. Made for creators.", html)
        self.assertIn("Support DexPort (Unavailable)", html)
        self.assertNotIn("upi://pay", html.lower())
        # Ensure stale duplicate Export Diagnostics listener was removed
        self.assertEqual(html.count("getElementById('btn-export-diagnostics')"), 1)
        self.assertIn("Nothing is transmitted automatically", html)

        iss = (ws / "installer" / "DexPort_InnoSetup.iss").read_text(encoding="utf-8")
        self.assertIn("Pending/Uploaded/Failed/Rejected folders were NOT touched", iss)
        self.assertIn("does NOT revoke Google/YouTube authorization", iss)
        self.assertIn("PrivilegesRequired=lowest", iss)
        self.assertIn("dist_rc8", iss)

    def test_13_malformed_setting_rejected_safely(self):
        val, err = settings_service.validate_setting_value("max_uploads_per_day", "not-a-number")
        self.assertIsNone(val)
        self.assertIsNotNone(err)
        val2, err2 = settings_service.validate_setting_value("nonexistent_evil_key", "boom")
        self.assertIsNone(val2)
        self.assertIsNotNone(err2)


if __name__ == "__main__":
    unittest.main()
