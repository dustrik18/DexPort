"""DexPort RC7 (v0.12.8-rc7) — Targeted hardening, isolation, version, and licensing checks."""
from __future__ import annotations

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


class TestRC7Hardening(unittest.TestCase):
    def test_01_logger_fallback_rejects_unsafe_tempdir(self):
        with mock.patch.dict(
            os.environ,
            {
                "SHORTSUPLOADER_ISOLATED_TEST": "1",
                "SHORTSUPLOADER_STRICT_ISOLATION": "1",
                "TEMP": r"D:\YouTube\ShortsUploader\tmp",
                "TMP": r"D:\YouTube\ShortsUploader\tmp",
            },
            clear=False,
        ):
            os.environ.pop("SHORTSUPLOADER_DATA_DIR", None)
            os.environ.pop("SHORTSUPLOADER_DB_PATH", None)
            with mock.patch.object(tempfile, "gettempdir", return_value=r"D:\YouTube\ShortsUploader\tmp"):
                with self.assertRaises(RuntimeError):
                    app_logger.get_log_dir()

    def test_02_logger_rejects_unsafe_db_parent_without_fallthrough(self):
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

    def test_03_logger_valid_isolated_data_dir(self):
        with tempfile.TemporaryDirectory(prefix="dxp_rc7_log_") as raw:
            td = Path(raw)
            with mock.patch.dict(
                os.environ,
                {
                    "SHORTSUPLOADER_ISOLATED_TEST": "1",
                    "SHORTSUPLOADER_STRICT_ISOLATION": "1",
                    "SHORTSUPLOADER_DATA_DIR": str(td / "data"),
                },
                clear=False,
            ):
                ld = app_logger.get_log_dir()
                self.assertEqual(ld, Path(os.path.realpath(str(td / "data" / "logs"))))
                self.assertTrue(ld.is_dir())

    def test_04_mock_flags_blocked_outside_strict_isolation(self):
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
            # Gemini verify mock also blocked when not isolated
            with app_mod.app.test_client() as client:
                with mock.patch("google.genai.Client", side_effect=OSError("no net")):
                    r = client.post(
                        "/api/settings/gemini-key/verify",
                        json={"api_key": "SYNTH_TEST_KEY"},
                        headers={"Origin": "http://127.0.0.1:5000", "Host": "127.0.0.1:5000"},
                        environ_base={"REMOTE_ADDR": "127.0.0.1"},
                    )
                    # Should hit real (mocked OSError) path -> 503 (or 403 CSRF), NEVER mock 200
                    self.assertNotEqual(r.status_code, 200)

    def test_05_rc7_version_sync_and_lgpl_eula_clause(self):
        self.assertEqual(app_mod.BUILD_VERSION, "0.12.8-rc7")
        doc = diagnostics_service.load_bundled_doc("release_notes")
        self.assertIsNotNone(doc)
        self.assertIn("v0.12.8-rc7", doc["title"])
        terms = diagnostics_service.load_bundled_doc("terms")
        self.assertIsNotNone(terms)
        self.assertIn("reverse engineering solely to the extent required to debug modifications to those LGPL libraries", terms["content"])

        ws = Path(__file__).resolve().parent.parent
        vi = (ws / "dexport_version_info.txt").read_text(encoding="utf-8")
        self.assertIn("'FileVersion', '0.12.8.0'", vi)
        self.assertIn("'ProductVersion', '0.12.8-rc7'", vi)
        inst_js = (ws / "installer" / "frontend_refined" / "app.js").read_text(encoding="utf-8")
        self.assertIn("Version 0.12.8-rc7", inst_js)
        self.assertNotIn("Version 0.12.8-rc6", inst_js)
        spec = (ws / "DexPort.spec").read_text(encoding="utf-8")
        for excl in ("qt6virtualkeyboard.dll", "qtvirtualkeyboardplugin.dll", "qtwebview_webengine.dll"):
            self.assertIn(excl, spec.lower())
        self.assertIn("THIRD_PARTY_NOTICES.txt", spec)

    def test_06_credentials_db_and_settings_remain_isolated(self):
        with tempfile.TemporaryDirectory(prefix="dxp_rc7_iso_") as raw:
            td = Path(raw)
            with mock.patch.dict(
                os.environ,
                {
                    "SHORTSUPLOADER_ISOLATED_TEST": "1",
                    "SHORTSUPLOADER_STRICT_ISOLATION": "1",
                    "SHORTSUPLOADER_CREDENTIAL_DIR": str(td / "creds"),
                    "SHORTSUPLOADER_DB_PATH": str(td / "db" / "app.db"),
                    "SHORTSUPLOADER_DATA_DIR": str(td / "data"),
                },
                clear=False,
            ):
                self.assertEqual(youtube_auth.get_credentials_dir(), settings_service.get_gemini_credential_dir())
                self.assertEqual(database.get_default_db_path(), Path(os.path.realpath(str(td / "db" / "app.db"))))
                self.assertIn("SHORTSUPLOADER_CREDENTIAL_DIR", settings_service.FORBIDDEN_CREDENTIAL_AND_ENV_KEYS)


if __name__ == "__main__":
    unittest.main()
