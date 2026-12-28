"""DexPort RC11-R2 — Technical Closure & Pre-Beta Engineering Regression Suite."""

from __future__ import annotations

import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

os.environ.setdefault("SHORTSUPLOADER_TEST_MODE", "1")
os.environ.setdefault("SHORTSUPLOADER_ISOLATED_TEST", "1")
os.environ.setdefault("SHORTSUPLOADER_STRICT_ISOLATION", "1")

_BOOT = Path(tempfile.mkdtemp(prefix="dexport_rc11r2_boot_"))
for _d in ("data", "creds", "Pending", "Uploaded", "Failed", "Rejected"):
    (_BOOT / _d).mkdir(parents=True, exist_ok=True)
(_BOOT / ".env").write_text("", encoding="utf-8")
os.environ.setdefault("SHORTSUPLOADER_DATA_DIR", str(_BOOT / "data"))
os.environ.setdefault("SHORTSUPLOADER_DB_PATH", str(_BOOT / "data" / "app.db"))
os.environ.setdefault("SHORTSUPLOADER_CREDENTIAL_DIR", str(_BOOT / "creds"))
os.environ.setdefault("SHORTSUPLOADER_DOTENV_PATH", str(_BOOT / ".env"))
os.environ.setdefault("SHORTSUPLOADER_PENDING_DIR", str(_BOOT / "Pending"))
os.environ.setdefault("SHORTSUPLOADER_UPLOADED_DIR", str(_BOOT / "Uploaded"))
os.environ.setdefault("SHORTSUPLOADER_FAILED_DIR", str(_BOOT / "Failed"))
os.environ.setdefault("SHORTSUPLOADER_REJECTED_DIR", str(_BOOT / "Rejected"))

import app as dex_app
import database
import privacy_service

ROOT = Path(__file__).resolve().parent.parent


class TestRC11R2Closure(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="dexport_rc11r2_test_")
        self.tmp = Path(self._tmp.name)
        self.db_path = self.tmp / "uploads.db"
        self.media = self.tmp / "Pending" / "clip.mp4"
        self.media.parent.mkdir(parents=True, exist_ok=True)
        self.media.write_bytes(b"synthetic-mp4")
        self._orig_db = database.DEFAULT_DB_PATH
        database.DEFAULT_DB_PATH = self.db_path
        with database.scoped_db_connection(self.db_path):
            database.init_db(database.get_connection(self.db_path))

    def tearDown(self):
        database.DEFAULT_DB_PATH = self._orig_db
        self._tmp.cleanup()

    def test_01_rc11_r2_version_sync(self):
        self.assertEqual(dex_app.BUILD_VERSION, "0.12.8-rc11-r2")
        self.assertIn("0.12.8-rc11-r2", (ROOT / "dexport_version_info.txt").read_text(encoding="utf-8"))
        self.assertIn("v0.12.8-rc11-r2", (ROOT / "templates" / "index.html").read_text(encoding="utf-8"))

    def test_02_youtube_30d_field_scrub_preserves_duplicate_hash_and_media(self):
        now = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)
        old_sync = (now - timedelta(days=35)).strftime("%Y-%m-%dT%H:%M:%SZ")
        fresh_sync = (now - timedelta(days=5)).strftime("%Y-%m-%dT%H:%M:%SZ")

        # Even if user sets local retention to 0 (manual) or 90 days, YouTube 30d rule applies!
        privacy_service.update_retention_policy({"upload_history_days": 90}, db_path=self.db_path)

        with database.scoped_db_connection(self.db_path):
            conn = database.get_connection(self.db_path)
            conn.execute(
                "INSERT INTO uploads (sha256, file_name, file_path, video_id, title, status, youtube_publish_at, youtube_sync_state, youtube_last_synced_at, channel_id, last_schedule_error) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("dup_old", "old.mp4", str(self.media), "v1", "User Title Old", "uploaded", old_sync, "synced", old_sync, "UC_OLD", "api err"),
            )
            conn.execute(
                "INSERT INTO uploads (sha256, file_name, file_path, video_id, title, status, youtube_publish_at, youtube_sync_state, youtube_last_synced_at, channel_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("dup_fresh", "new.mp4", str(self.media), "v2", "User Title New", "uploaded", fresh_sync, "synced", fresh_sync, "UC_NEW"),
            )
            conn.commit()

        # Dry run must not mutate DB
        ok_d, dry, _ = privacy_service.enforce_youtube_api_retention(now_utc=now, dry_run=True, db_path=self.db_path)
        self.assertTrue(ok_d)
        self.assertEqual(dry["affected_rows"], 1)
        self.assertTrue(dry["provider_policy_overrides_local_setting"])

        # Confirm=False must refuse
        ok_no, _, _ = privacy_service.enforce_youtube_api_retention(now_utc=now, dry_run=False, confirm=False, db_path=self.db_path)
        self.assertFalse(ok_no)

        # Actual scrub clears API fields ONLY on >30d row
        ok, res, _ = privacy_service.enforce_youtube_api_retention(now_utc=now, dry_run=False, confirm=True, db_path=self.db_path)
        self.assertTrue(ok)
        self.assertEqual(res["affected_rows"], 1)
        self.assertTrue(res["duplicate_hashes_preserved"])
        self.assertTrue(self.media.is_file())

        with database.scoped_db_connection(self.db_path):
            conn = database.get_connection(self.db_path)
            r_old = conn.execute("SELECT * FROM uploads WHERE sha256='dup_old'").fetchone()
            r_new = conn.execute("SELECT * FROM uploads WHERE sha256='dup_fresh'").fetchone()

        self.assertIsNone(r_old["youtube_publish_at"])
        self.assertIsNone(r_old["youtube_last_synced_at"])
        self.assertIsNone(r_old["channel_id"])
        self.assertIsNone(r_old["last_schedule_error"])
        self.assertEqual(r_old["youtube_sync_state"], "stale_unverified")
        self.assertEqual(r_old["title"], "User Title Old")  # user/local preserved
        self.assertEqual(r_old["sha256"], "dup_old")  # duplicate hash preserved
        # Fresh (<30d) row untouched
        self.assertEqual(r_new["channel_id"], "UC_NEW")
        self.assertEqual(r_new["youtube_sync_state"], "synced")

    def test_03_youtube_7d_revocation_purge_scrubs_all_api_fields(self):
        now = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)
        fresh = (now - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        with database.scoped_db_connection(self.db_path):
            conn = database.get_connection(self.db_path)
            conn.execute(
                "INSERT INTO uploads (sha256, file_name, file_path, video_id, title, status, youtube_publish_at, youtube_sync_state, youtube_last_synced_at, channel_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("dup_rev", "rev.mp4", str(self.media), "v9", "Keep Local Title", "scheduled", fresh, "synced", fresh, "UC_REV"),
            )
            conn.commit()

        # Before 7 days elapsed: nothing scrubbed
        ok_early, res_early, _ = privacy_service.enforce_youtube_api_retention(
            now_utc=now, revoked=True, revoked_at=now - timedelta(days=2), dry_run=False, confirm=True, db_path=self.db_path
        )
        self.assertTrue(ok_early)
        self.assertEqual(res_early["affected_rows"], 0)

        # After 7 days elapsed: API fields scrubbed even for active/scheduled row, hash & media preserved
        ok_due, res_due, _ = privacy_service.enforce_youtube_api_retention(
            now_utc=now, revoked=True, revoked_at=now - timedelta(days=8), dry_run=False, confirm=True, db_path=self.db_path
        )
        self.assertTrue(ok_due)
        self.assertEqual(res_due["mode"], "revocation_7d_purge")
        self.assertEqual(res_due["affected_rows"], 1)
        with database.scoped_db_connection(self.db_path):
            conn = database.get_connection(self.db_path)
            row = conn.execute("SELECT * FROM uploads WHERE sha256='dup_rev'").fetchone()
        self.assertIsNone(row["channel_id"])
        self.assertEqual(row["youtube_sync_state"], "unverified")
        self.assertEqual(row["sha256"], "dup_rev")
        self.assertEqual(row["title"], "Keep Local Title")
        self.assertTrue(self.media.is_file())

    def test_04_background_workers_block_when_consent_withdrawn(self):
        privacy_service.acknowledge_privacy_policy(accepted=False, db_path=self.db_path)
        self.assertTrue(privacy_service.is_consent_withdrawn(db_path=self.db_path))
        dex_app.task_manager.start_task("prepare_all", total_items=1, message="test", stage="file_preparation")
        gid = dex_app.task_manager.get_generation_id()
        dex_app.run_preparation_pipeline([{"sha256": "abc", "file_name": "a.mp4"}], generation_id=gid)
        st = dex_app.task_manager.get_status()
        self.assertFalse(st.get("running", False))
        self.assertIn("withdrawn", str(st.get("error", "")).lower())

    def test_05_legal_drafts_present_and_labeled_draft(self):
        legal_dir = ROOT / "docs_legal_rc11_r2"
        for name in ("PRIVACY_POLICY.md", "TERMS_AND_EULA.md", "SECURITY_SUPPORT_AND_CONTRIBUTIONS.md"):
            p = legal_dir / name
            self.assertTrue(p.is_file(), f"Missing {name}")
            txt = p.read_text(encoding="utf-8")
            self.assertIn("DRAFT — PENDING OWNER REVIEW AND APPLICABLE LEGAL/COMPLIANCE VERIFICATION", txt)
            self.assertIn("dexport.support@gmail.com", txt)

    def test_06_youtube_api_purge_endpoint_csrf_and_confirm(self):
        with dex_app.app.test_client() as c:
            r_no_csrf = c.post("/api/privacy/youtube-api-purge", json={"dry_run": True})
            self.assertIn(r_no_csrf.status_code, (403, 400))
            hdr = {"X-CSRF-Token": dex_app.CSRF_TOKEN}
            r_no_conf = c.post("/api/privacy/youtube-api-purge", headers=hdr, json={"dry_run": False, "confirm": False})
            self.assertEqual(r_no_conf.status_code, 400)
            r_dry = c.post("/api/privacy/youtube-api-purge", headers=hdr, json={"dry_run": True})
            self.assertEqual(r_dry.status_code, 200)
            self.assertTrue(r_dry.get_json().get("ok"))


if __name__ == "__main__":
    unittest.main()
