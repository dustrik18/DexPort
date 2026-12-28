"""RC11-R10 hardening regression tests."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

WORKSPACE = Path(r"D:\YouTube\DexPort_RC3_Workspace")
if str(WORKSPACE) not in sys.path:
    sys.path.insert(0, str(WORKSPACE))

import app as dapp
import database
import youtube_auth


class TestRC11R10Hardening(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="dxp_rc11_r10_")
        self.root = Path(self._tmp.name)
        self.db_path = self.root / "app.db"
        (self.root / "creds").mkdir(parents=True, exist_ok=True)
        (self.root / "creds" / "client_secret.json").write_text(
            '{"installed":{"project_id":"dexport-public-test"}}', encoding="utf-8"
        )
        self._env_patch = mock.patch.dict(
            os.environ,
            {
                "SHORTSUPLOADER_ISOLATED_TEST": "1",
                "SHORTSUPLOADER_STRICT_ISOLATION": "1",
                "SHORTSUPLOADER_USE_DPAPI_TOKENS": "1",
                "SHORTSUPLOADER_DB_PATH": str(self.db_path),
                "SHORTSUPLOADER_DATA_DIR": str(self.root),
                "SHORTSUPLOADER_CREDENTIAL_DIR": str(self.root / "creds"),
                "SHORTSUPLOADER_DOTENV_PATH": str(self.root / ".env"),
                "SHORTSUPLOADER_PENDING_DIR": str(self.root),
                "SHORTSUPLOADER_APPROVED_DIR": str(self.root),
                "SHORTSUPLOADER_UPLOADED_DIR": str(self.root),
                "SHORTSUPLOADER_REJECTED_DIR": str(self.root),
            },
            clear=False,
        )
        self._env_patch.start()
        self._db_patch = mock.patch.object(database, "DEFAULT_DB_PATH", self.db_path)
        self._db_patch.start()
        conn = database.get_connection(self.db_path)
        try:
            database.init_db(conn)
        finally:
            conn.close()
        youtube_auth.clear_oauth_error()

    def tearDown(self) -> None:
        youtube_auth.clear_oauth_error()
        self._db_patch.stop()
        self._env_patch.stop()
        self._tmp.cleanup()

    def test_01_build_version_rc11_r10(self) -> None:
        self.assertEqual(dapp.BUILD_VERSION, "0.12.8-rc11-r10")

    def test_02_idle_cpu_guards_in_frontend(self) -> None:
        html = (WORKSPACE / "templates" / "index.html").read_text(encoding="utf-8")
        self.assertIn("let _suIstClockFormatter = null;", html)
        self.assertIn("window._s11_lastCountdownKey === '__EMPTY__'", html)

    def test_03_explicit_webview2_teardown_in_confirm_and_quit(self) -> None:
        src = (WORKSPACE / "desktop_app.py").read_text(encoding="utf-8")
        self.assertIn("self.web_view.setParent(None)", src)
        self.assertIn("self.web_view.deleteLater()", src)

    def test_04_oauth_four_state_classification(self) -> None:
        youtube_auth.record_oauth_error("OAUTH_REFRESH_FAILED", "Temporary timeout.")
        st = youtube_auth.get_oauth_status()
        self.assertFalse(st["revocation_confirmed"])
        self.assertEqual(st["oauth_error_category"], "transient_failure")
        self.assertEqual(database.get_setting("youtube_auth_revoked_at", default="", db_path=self.db_path), "")

        youtube_auth.record_oauth_error("OAUTH_INVALID_GRANT", "Ambiguous invalid_grant.")
        st = youtube_auth.get_oauth_status()
        self.assertFalse(st["revocation_confirmed"])
        self.assertEqual(st["oauth_error_category"], "ambiguous_invalid_grant")
        self.assertTrue(st["reauth_required"])
        self.assertEqual(database.get_setting("youtube_auth_revoked_at", default="", db_path=self.db_path), "")
        self.assertTrue(bool(database.get_setting("youtube_auth_invalid_grant_at", default="", db_path=self.db_path)))

        youtube_auth.record_oauth_error("OAUTH_USER_REVOKED", "User revoked access.")
        st = youtube_auth.get_oauth_status()
        self.assertTrue(st["revocation_confirmed"])
        self.assertEqual(st["oauth_error_category"], "confirmed_revocation")
        self.assertTrue(bool(database.get_setting("youtube_auth_revoked_at", default="", db_path=self.db_path)))

    def test_05_test_modes_disabled_by_default(self) -> None:
        self.assertFalse(youtube_auth._is_readonly_oauth_test_mode())
        self.assertFalse(youtube_auth._is_live_write_oauth_test_mode())


if __name__ == "__main__":
    unittest.main(verbosity=2)
