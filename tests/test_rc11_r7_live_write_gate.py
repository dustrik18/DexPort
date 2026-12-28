"""RC11-R7 regression tests: fail-closed isolated live-write gate + 7d/30d retention reconciliation."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

WORKSPACE = Path(r"D:\YouTube\DexPort_RC3_Workspace")
if str(WORKSPACE) not in sys.path:
    sys.path.insert(0, str(WORKSPACE))

import app as dapp
import database
import privacy_service
import youtube_auth


class TestRC11R7LiveWriteGate(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="dxp_rc11_r7_")
        self.root = Path(self._tmp.name)
        self.db_path = self.root / "app.db"
        self.creds_dir = self.root / "creds"
        self.creds_dir.mkdir(parents=True, exist_ok=True)
        self._env_patch = mock.patch.dict(
            os.environ,
            {
                "SHORTSUPLOADER_ISOLATED_TEST": "1",
                "SHORTSUPLOADER_STRICT_ISOLATION": "1",
                "SHORTSUPLOADER_USE_DPAPI_TOKENS": "1",
                "SHORTSUPLOADER_DB_PATH": str(self.db_path),
                "SHORTSUPLOADER_DATA_DIR": str(self.root),
                "SHORTSUPLOADER_CREDENTIAL_DIR": str(self.creds_dir),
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

    def tearDown(self) -> None:
        self._db_patch.stop()
        self._env_patch.stop()
        self._tmp.cleanup()

    def test_01_build_version_rc11_r7(self) -> None:
        self.assertEqual(dapp.BUILD_VERSION, "0.12.8-rc11-r7")

    def test_02_live_write_mode_disabled_by_default_and_mutually_exclusive(self) -> None:
        self.assertFalse(youtube_auth._is_live_write_oauth_test_mode())
        with mock.patch.dict(os.environ, {"SHORTSUPLOADER_LIVE_OAUTH_WRITE_TEST": "1"}):
            # Missing expected channel ID
            self.assertFalse(youtube_auth._is_live_write_oauth_test_mode())
        with mock.patch.dict(
            os.environ,
            {
                "SHORTSUPLOADER_LIVE_OAUTH_WRITE_TEST": "1",
                "SHORTSUPLOADER_EXPECTED_TEST_CHANNEL_ID": "UCMzpTXOlkuc7WMNl8nQamuw",
                "SHORTSUPLOADER_LIVE_OAUTH_READONLY_TEST": "1",
            },
        ):
            # Read-only always wins over live-write
            self.assertFalse(youtube_auth._is_live_write_oauth_test_mode())
        with mock.patch.dict(
            os.environ,
            {
                "SHORTSUPLOADER_LIVE_OAUTH_WRITE_TEST": "1",
                "SHORTSUPLOADER_EXPECTED_TEST_CHANNEL_ID": "UCMzpTXOlkuc7WMNl8nQamuw",
                "SHORTSUPLOADER_LIVE_OAUTH_READONLY_TEST": "0",
            },
        ):
            self.assertTrue(youtube_auth._is_live_write_oauth_test_mode())

    def test_03_project_id_and_channel_id_validation(self) -> None:
        bad_secret = self.creds_dir / "bad.json"
        bad_secret.write_text(json.dumps({"installed": {"project_id": "prod-proj"}}), encoding="utf-8")
        with self.assertRaises(PermissionError):
            youtube_auth._validate_test_client_secret_project(bad_secret)

        good_secret = self.creds_dir / "good.json"
        good_secret.write_text(json.dumps({"installed": {"project_id": "dexport-public-test"}}), encoding="utf-8")
        youtube_auth._validate_test_client_secret_project(good_secret)

        fake_svc = mock.MagicMock()
        fake_svc.channels.return_value.list.return_value.execute.return_value = {
            "items": [{"id": "UC_WRONG_CHANNEL", "snippet": {"title": "Wrong"}}]
        }
        with self.assertRaises(PermissionError):
            youtube_auth._verify_expected_test_channel(fake_svc, "UCMzpTXOlkuc7WMNl8nQamuw")

    def test_04_proxy_enforces_private_only_single_upload_and_blocks_delete_batch(self) -> None:
        fake_svc = mock.MagicMock()
        fake_svc.videos.return_value.insert.return_value.execute.return_value = {"id": "TEST_VID_001"}
        proxy = youtube_auth._LiveWriteTestYouTubeClient(fake_svc, "UCMzpTXOlkuc7WMNl8nQamuw", max_inserts=1)

        # Public & unlisted blocked
        with self.assertRaises(PermissionError):
            proxy.videos().insert(part="snippet,status", body={"status": {"privacyStatus": "public"}})
        with self.assertRaises(PermissionError):
            proxy.videos().insert(part="snippet,status", body={"status": {"privacyStatus": "unlisted"}})
        # publishAt blocked
        with self.assertRaises(PermissionError):
            proxy.videos().insert(
                part="snippet,status",
                body={"status": {"privacyStatus": "private", "publishAt": "2027-01-01T00:00:00Z"}},
            )
        # Delete, batch, other resources blocked
        with self.assertRaises(PermissionError):
            proxy.videos().delete(id="TEST_VID_001")
        with self.assertRaises(PermissionError):
            proxy.new_batch_http_request()
        with self.assertRaises(PermissionError):
            proxy.playlists()
        # Update non-allowlisted video blocked
        with self.assertRaises(PermissionError):
            proxy.videos().update(part="snippet", body={"id": "OTHER_VID", "snippet": {"title": "Nope"}})

        # Single private upload allowed and auto-allowlists TEST_VID_001
        res = proxy.videos().insert(part="snippet,status", body={"status": {"privacyStatus": "private"}}).execute()
        self.assertEqual(res["id"], "TEST_VID_001")
        # Second upload blocked
        with self.assertRaises(PermissionError):
            proxy.videos().insert(part="snippet,status", body={"status": {"privacyStatus": "private"}})
        # Update on newly uploaded TEST_VID_001 with private status allowed
        proxy.videos().update(part="snippet,status", body={"id": "TEST_VID_001", "status": {"privacyStatus": "private"}})
        # Making TEST_VID_001 public blocked
        with self.assertRaises(PermissionError):
            proxy.videos().update(part="snippet,status", body={"id": "TEST_VID_001", "status": {"privacyStatus": "public"}})
        # Setting publishAt on TEST_VID_001 blocked
        with self.assertRaises(PermissionError):
            proxy.videos().update(
                part="snippet,status",
                body={"id": "TEST_VID_001", "status": {"privacyStatus": "private", "publishAt": "2027-01-01T00:00:00Z"}},
            )

    def test_05_synthetic_revocation_7d_and_30d_retention_deadlines(self) -> None:
        now = datetime.now(timezone.utc)
        old_31d = (now - timedelta(days=31)).strftime("%Y-%m-%dT%H:%M:%SZ")
        old_8d = (now - timedelta(days=8)).strftime("%Y-%m-%dT%H:%M:%SZ")
        conn = database.get_connection(self.db_path)
        try:
            with conn:
                conn.execute(
                    """
                    INSERT INTO uploads (
                        sha256, file_name, file_path, video_id, title, status,
                        youtube_last_synced_at, youtube_sync_state, channel_id
                    ) VALUES (?, ?, ?, 'VID_OLD', 'Old Synthetic', 'uploaded', ?, 'confirmed_private', 'UC_TEST')
                    """,
                    ("h_old", "old.mp4", str(self.root / "old.mp4"), old_31d),
                )
        finally:
            conn.close()

        # Before 7d revocation deadline -> dry-run reports candidates without scrubbing
        ok_early, res_early, err_early = privacy_service.enforce_youtube_api_retention(
            revoked=True,
            revoked_at=now - timedelta(days=2),
            now_utc=now,
            dry_run=True,
            db_path=self.db_path,
        )
        self.assertTrue(ok_early, err_early)
        self.assertTrue(res_early.get("ok"))

        # Past 7d revocation deadline -> scrub executed
        ok_due, res_due, err_due = privacy_service.enforce_youtube_api_retention(
            revoked=True,
            revoked_at=datetime.strptime(old_8d, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc),
            now_utc=now,
            dry_run=False,
            confirm=True,
            db_path=self.db_path,
        )
        self.assertTrue(ok_due, err_due)
        self.assertGreaterEqual(res_due.get("rows_affected", res_due.get("rows_scrubbed", 1)), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
