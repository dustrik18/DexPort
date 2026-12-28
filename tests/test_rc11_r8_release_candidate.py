"""RC11-R8 release candidate verification tests."""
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


class TestRC11R8ReleaseCandidate(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="dxp_rc11_r8_")
        self.root = Path(self._tmp.name)
        self.db_path = self.root / "app.db"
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
        (self.root / "creds").mkdir(parents=True, exist_ok=True)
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

    def test_01_build_version_rc11_r9(self) -> None:
        self.assertEqual(dapp.BUILD_VERSION, "0.12.8-rc11-r9")

    def test_02_revocation_vs_transient_expiry_distinction(self) -> None:
        (self.root / "creds" / "client_secret.json").write_text('{"installed":{"project_id":"dexport-public-test"}}', encoding="utf-8")
        # 1. Transient refresh failure -> NOT confirmed revocation, no revoked_at persisted
        youtube_auth.record_oauth_error("OAUTH_REFRESH_FAILED", "Temporary refresh failure.")
        st_tr = youtube_auth.get_oauth_status(verify_refresh=False)
        self.assertFalse(st_tr["revocation_confirmed"])
        self.assertEqual(st_tr["oauth_error_category"], "transient_failure")
        self.assertEqual(database.get_setting("youtube_auth_revoked_at", default="", db_path=self.db_path), "")

        # 2. Ambiguous invalid_grant -> reauth required, NOT falsely claimed as confirmed user revocation
        youtube_auth.record_oauth_error("OAUTH_INVALID_GRANT", "invalid_grant returned by Google.")
        st_ig = youtube_auth.get_oauth_status(verify_refresh=False)
        self.assertFalse(st_ig["revocation_confirmed"])
        self.assertEqual(st_ig["oauth_error_category"], "ambiguous_invalid_grant")
        self.assertTrue(st_ig["reauth_required"])
        self.assertEqual(database.get_setting("youtube_auth_revoked_at", default="", db_path=self.db_path), "")
        self.assertTrue(bool(database.get_setting("youtube_auth_invalid_grant_at", default="", db_path=self.db_path)))

        # 3. Confirmed user revocation -> persists youtube_auth_revoked_at for 7-day scrub
        youtube_auth.record_oauth_error("OAUTH_USER_REVOKED", "User explicitly revoked access.")
        st_rev = youtube_auth.get_oauth_status(verify_refresh=False)
        self.assertTrue(st_rev["revocation_confirmed"])
        self.assertEqual(st_rev["oauth_error_category"], "confirmed_revocation")
        self.assertTrue(bool(database.get_setting("youtube_auth_revoked_at", default="", db_path=self.db_path)))

    def test_03_test_modes_disabled_by_default(self) -> None:
        self.assertFalse(youtube_auth._is_readonly_oauth_test_mode())
        self.assertFalse(youtube_auth._is_live_write_oauth_test_mode())

    def test_04_spec_excludes_gpl_qt_and_internal_docs(self) -> None:
        spec = (WORKSPACE / "DexPort.spec").read_text(encoding="utf-8")
        for excluded in ("qt6virtualkeyboard.dll", "qtvirtualkeyboardplugin.dll", "qtwebview_webengine.dll"):
            self.assertIn(excluded, spec)
        self.assertNotIn("Launch_RC11_", spec)
        self.assertNotIn("run_rc11_", spec)

    def test_05_v1_2_preserved_and_v1_3_draft_present(self) -> None:
        self.assertTrue((WORKSPACE / "docs_legal_v1_2_draft" / "PRIVACY_POLICY.md").is_file())
        self.assertTrue((WORKSPACE / "docs_legal_v1_3_draft" / "PRIVACY_POLICY.md").is_file())


if __name__ == "__main__":
    unittest.main(verbosity=2)
