"""DexPort RC11 — Automated Compliance, Privacy, Retention & Isolation Regression Tests.

Covers LC-04, LC-05, LC-06, LC-07, LC-17, RC11 version sync, and strict isolation
using temporary synthetic databases and files (zero live API calls, zero production access).
"""

from __future__ import annotations

import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

os.environ.setdefault("SHORTSUPLOADER_TEST_MODE", "1")
os.environ.setdefault("SHORTSUPLOADER_ISOLATED_TEST", "1")
os.environ.setdefault("SHORTSUPLOADER_STRICT_ISOLATION", "1")

_BOOT_TMP = Path(tempfile.mkdtemp(prefix="dexport_rc11_boot_"))
(_BOOT_TMP / "data").mkdir(parents=True, exist_ok=True)
(_BOOT_TMP / "creds").mkdir(parents=True, exist_ok=True)
for _d in ("Pending", "Uploaded", "Failed", "Rejected"):
    (_BOOT_TMP / _d).mkdir(parents=True, exist_ok=True)
(_BOOT_TMP / ".env").write_text("", encoding="utf-8")
os.environ.setdefault("SHORTSUPLOADER_DATA_DIR", str(_BOOT_TMP / "data"))
os.environ.setdefault("SHORTSUPLOADER_DB_PATH", str(_BOOT_TMP / "data" / "app.db"))
os.environ.setdefault("SHORTSUPLOADER_CREDENTIAL_DIR", str(_BOOT_TMP / "creds"))
os.environ.setdefault("SHORTSUPLOADER_DOTENV_PATH", str(_BOOT_TMP / ".env"))
os.environ.setdefault("SHORTSUPLOADER_PENDING_DIR", str(_BOOT_TMP / "Pending"))
os.environ.setdefault("SHORTSUPLOADER_UPLOADED_DIR", str(_BOOT_TMP / "Uploaded"))
os.environ.setdefault("SHORTSUPLOADER_FAILED_DIR", str(_BOOT_TMP / "Failed"))
os.environ.setdefault("SHORTSUPLOADER_REJECTED_DIR", str(_BOOT_TMP / "Rejected"))

import app as dex_app
import database
import diagnostics_service
import privacy_service

ROOT = Path(__file__).resolve().parent.parent


class TestRC11Compliance(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="dexport_rc11_test_")
        self.tmp = Path(self._tmp.name)
        self.db_path = self.tmp / "uploads.db"
        self.log_file = self.tmp / "uploader.log"
        self.media_file = self.tmp / "Pending" / "sample_clip.mp4"
        self.media_file.parent.mkdir(parents=True, exist_ok=True)
        self.media_file.write_bytes(b"synthetic-mp4-data")
        self.log_file.write_text("2026-12-25 INFO sample log entry\n", encoding="utf-8")

        self._orig_db = database.DEFAULT_DB_PATH
        database.DEFAULT_DB_PATH = self.db_path
        with database.scoped_db_connection(self.db_path):
            database.init_db(database.get_connection(self.db_path))

    def tearDown(self):
        database.DEFAULT_DB_PATH = self._orig_db
        self._tmp.cleanup()

    def test_01_rc11_version_sync(self):
        self.assertEqual(dex_app.BUILD_VERSION, "0.12.8-rc11")
        vi = (ROOT / "dexport_version_info.txt").read_text(encoding="utf-8")
        self.assertIn("0.12.8-rc11", vi)
        html = (ROOT / "templates" / "index.html").read_text(encoding="utf-8")
        self.assertIn("v0.12.8-rc11", html)
        self.assertNotIn("v0.12.8-rc10", html)

    def test_02_lc04_material_vs_editorial_policy_notice(self):
        st0 = privacy_service.get_privacy_status(db_path=self.db_path)
        self.assertTrue(st0["material_update_pending"])
        self.assertFalse(st0["data_processing_consent"])

        st1 = privacy_service.acknowledge_privacy_policy(
            policy_version="1.0-draft-rc11",
            material_revision=1,
            accepted=True,
            db_path=self.db_path,
        )
        self.assertFalse(st1["material_update_pending"])
        self.assertTrue(st1["data_processing_consent"])

        # Editorial-only bump does NOT interrupt user
        st_ed = privacy_service.get_privacy_status(
            db_path=self.db_path,
            current_version="1.0.1-editorial",
            current_material_rev=1,
        )
        self.assertFalse(st_ed["material_update_pending"])
        self.assertTrue(st_ed["editorial_only_change"])

        # Material bump DOES trigger renewed notice
        st_mat = privacy_service.get_privacy_status(
            db_path=self.db_path,
            current_version="2.0-material",
            current_material_rev=2,
        )
        self.assertTrue(st_mat["material_update_pending"])

        # Withdrawal disables processing consent immediately
        st_wd = privacy_service.acknowledge_privacy_policy(accepted=False, db_path=self.db_path)
        self.assertTrue(st_wd["consent_withdrawn"])
        self.assertFalse(st_wd["data_processing_consent"])
        self.assertTrue(st_wd["material_update_pending"])

    def test_03_lc05_retention_validation_and_provisional_flag(self):
        ok, pol, err = privacy_service.update_retention_policy(
            {"app_logs_days": 30, "error_records_days": 30, "upload_history_days": 90},
            db_path=self.db_path,
        )
        self.assertTrue(ok, err)
        self.assertTrue(pol["provisional_only"])
        self.assertIn("30 calendar days", pol["youtube_api_retention_notice"])

        ok_bad, _, _ = privacy_service.update_retention_policy({"app_logs_days": -5}, db_path=self.db_path)
        self.assertFalse(ok_bad)
        ok_bool, _, _ = privacy_service.update_retention_policy({"app_logs_days": True}, db_path=self.db_path)
        self.assertFalse(ok_bool)

    def test_04_lc05_retention_preview_and_purge_protects_scheduled_and_media(self):
        now = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)
        old_ts = (now - timedelta(days=120)).strftime("%Y-%m-%dT%H:%M:%SZ")
        recent_ts = (now - timedelta(days=5)).strftime("%Y-%m-%dT%H:%M:%SZ")

        with database.scoped_db_connection(self.db_path):
            conn = database.get_connection(self.db_path)
            conn.execute(
                "INSERT INTO uploads (sha256, file_name, file_path, video_id, title, status, uploaded_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("h_old_pub", "old.mp4", str(self.tmp / "old.mp4"), "vid1", "Old Published", "published", old_ts),
            )
            conn.execute(
                "INSERT INTO uploads (sha256, file_name, file_path, video_id, title, status, publish_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("h_old_sched", "sched.mp4", str(self.tmp / "sched.mp4"), "vid2", "Scheduled Job", "scheduled", old_ts),
            )
            conn.execute(
                "INSERT INTO uploads (sha256, file_name, file_path, video_id, title, status, uploaded_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("h_recent", "new.mp4", str(self.tmp / "new.mp4"), "vid3", "Recent Upload", "uploaded", recent_ts),
            )
            conn.commit()

        pol = {"app_logs_days": 30, "error_records_days": 30, "upload_history_days": 90}
        prev = privacy_service.preview_retention_purge(policy=pol, now_utc=now, db_path=self.db_path)
        self.assertEqual(prev["upload_history_count"], 1)
        self.assertEqual(prev["active_or_scheduled_affected"], 0)
        self.assertEqual(prev["original_videos_affected"], 0)

        # Requires explicit confirm=True
        ok_no, _, _ = privacy_service.execute_retention_purge(confirm=False, policy=pol, now_utc=now, db_path=self.db_path)
        self.assertFalse(ok_no)

        ok, res, _ = privacy_service.execute_retention_purge(confirm=True, policy=pol, now_utc=now, db_path=self.db_path)
        self.assertTrue(ok)
        self.assertEqual(res["deleted_upload_history"], 1)
        self.assertTrue(self.media_file.is_file())

        # Verify idempotency + scheduled & recent rows preserved
        with database.scoped_db_connection(self.db_path):
            conn = database.get_connection(self.db_path)
            hashes = {r["sha256"] for r in conn.execute("SELECT sha256 FROM uploads").fetchall()}
        self.assertEqual(hashes, {"h_old_sched", "h_recent"})

        ok2, res2, _ = privacy_service.execute_retention_purge(confirm=True, policy=pol, now_utc=now, db_path=self.db_path)
        self.assertTrue(ok2)
        self.assertEqual(res2["deleted_upload_history"], 0)

    def test_05_lc06_granular_clear_and_reset_protect_media(self):
        # Clear history requires confirm=True
        ok_no, _, _ = privacy_service.clear_eligible_history(confirm=False, db_path=self.db_path)
        self.assertFalse(ok_no)

        # Clear logs truncates log file & protects media
        ok_l, res_l, _ = privacy_service.clear_application_logs(
            confirm=True,
            log_file=self.log_file,
            db_path=self.db_path,
        )
        self.assertTrue(ok_l)
        self.assertTrue(res_l["log_file_truncated"])
        self.assertEqual(self.log_file.read_text(encoding="utf-8"), "")
        self.assertTrue(self.media_file.is_file())

        # Full reset disables live uploads, clears consent, preserves original media
        database.set_settings_batch({"live_uploads_enabled": "1", "simulation_mode": "0", "data_processing_consent": "1"}, db_path=self.db_path)
        ok_r, res_r, _ = privacy_service.reset_dexport_local_state(
            confirm=True,
            log_file=self.log_file,
            db_path=self.db_path,
        )
        self.assertTrue(ok_r)
        self.assertFalse(res_r["live_uploads_enabled"])
        self.assertTrue(res_r["simulation_mode"])
        self.assertFalse(res_r["data_processing_consent"])
        self.assertTrue(self.media_file.is_file())

    def test_06_lc17_youtube_disconnect_vs_revoke_mocked(self):
        fake_tok = self.tmp / "token.dpapi"
        fake_tok.write_bytes(b"mock-token")

        def remove_fn():
            if fake_tok.is_file():
                fake_tok.unlink()
                return 1
            return 0

        ok, res, _ = privacy_service.disconnect_youtube_account(
            confirm=True,
            revoke_remote=True,
            revoke_fn=lambda: (False, "Simulated revocation timeout"),
            remove_local_tokens_fn=remove_fn,
        )
        self.assertTrue(ok)
        self.assertTrue(res["local_disconnected"])
        self.assertEqual(res["removed_token_files"], 1)
        self.assertEqual(res["remote_revocation_status"], "failed")
        self.assertIn("timeout", res["remote_revocation_error"])
        self.assertEqual(res["original_videos_deleted"], 0)
        self.assertTrue(self.media_file.is_file())

    def test_07_lc07_diagnostic_export_redacts_secrets(self):
        report = diagnostics_service.build_sanitized_diagnostic_report(
            build_version=dex_app.BUILD_VERSION,
            user_note=r"Path C:\Users\AliceCreator\secret.mp4 key=AIzaSyTEST1234567890",
        )
        raw = str(report)
        self.assertNotIn("AliceCreator", raw)
        self.assertNotIn("AIzaSyTEST1234567890", raw)

    def test_08_master_specs_present(self):
        self.assertTrue((ROOT / "DEXPORT_V1_LEGAL_COMPLIANCE_MASTER_SPECIFICATION.md").is_file())
        self.assertTrue((ROOT / "DEXPORT_RC11_ANTIGRAVITY_MEGA_PROMPT.md").is_file())

    def test_09_privacy_data_ui_integrated_without_new_sidebar_tab(self):
        html = (ROOT / "templates" / "index.html").read_text(encoding="utf-8")
        for el_id in (
            "dxp-privacy-data-card",
            "dxp-priv-notice-banner",
            "dxp-priv-btn-review",
            "dxp-priv-btn-consent",
            "dxp-priv-ret-logs",
            "dxp-priv-ret-errs",
            "dxp-priv-ret-hist",
            "dxp-priv-btn-ret-save",
            "dxp-priv-btn-ret-purge",
            "dxp-priv-btn-clear-history",
            "dxp-priv-btn-clear-logs",
            "dxp-priv-btn-yt-manage",
            "dxp-priv-btn-gemini-remove",
            "dxp-priv-btn-reset",
            "dxp-priv-feedback",
        ):
            self.assertIn(f'id="{el_id}"', html, f"Missing UI element {el_id}")
        # Must NOT add a separate top-level sidebar tab
        self.assertNotIn('data-tab="privacy"', html)
        # Reassure user original videos are never deleted
        self.assertIn("Your original video files and media folders are never deleted", html)

    def test_10_consent_withdrawal_blocks_all_gemini_entry_points(self):
        privacy_service.acknowledge_privacy_policy(accepted=False, db_path=self.db_path)
        self.assertTrue(privacy_service.is_consent_withdrawn(db_path=self.db_path))

        with dex_app.app.test_client() as c:
            tok = dex_app.CSRF_TOKEN
            hdr = {"X-CSRF-Token": tok}
            r1 = c.post("/api/queue/prepare-all", headers=hdr)
            self.assertEqual(r1.status_code, 403)
            self.assertIn("withdrawn", r1.get_json().get("error", "").lower())

            r2 = c.post("/api/queue/prepare/deadbeef", headers=hdr)
            self.assertEqual(r2.status_code, 403)

            res3, code3 = dex_app._enqueue_regeneration_requests([{"sha256": "deadbeef"}])
            self.assertEqual(code3, 403)
            self.assertIn("withdrawn", res3.get("error", "").lower())

    def test_11_data_classification_covers_all_7_categories(self):
        dc = privacy_service.get_data_classification()
        ids = {c["id"] for c in dc["categories"]}
        self.assertEqual(
            ids,
            {
                "user_provided",
                "local_operational",
                "duplicate_hashes",
                "youtube_api_derived",
                "credentials_tokens",
                "active_scheduled",
                "diagnostics",
            },
        )
        yt_cat = next(c for c in dc["categories"] if c["id"] == "youtube_api_derived")
        self.assertEqual(yt_cat["auto_delete"], "provider_mandated_30d")


if __name__ == "__main__":
    unittest.main()
