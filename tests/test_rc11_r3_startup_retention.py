"""DexPort RC11-R3 — Automatic Startup YouTube API Retention Hook Tests."""

from __future__ import annotations

import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

os.environ.setdefault("SHORTSUPLOADER_TEST_MODE", "1")
os.environ.setdefault("SHORTSUPLOADER_ISOLATED_TEST", "1")
os.environ.setdefault("SHORTSUPLOADER_STRICT_ISOLATION", "1")

_BOOT = Path(tempfile.mkdtemp(prefix="dexport_rc11r3_boot_"))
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

import database
import privacy_service

ROOT = Path(__file__).resolve().parent.parent


class TestRC11R3StartupRetention(unittest.TestCase):
    def test_startup_hook_present_in_app(self):
        src = (ROOT / "app.py").read_text(encoding="utf-8")
        self.assertIn("enforce_youtube_api_retention(", src)
        self.assertIn("youtube_auth_revoked_at", src)

    def test_disconnect_persists_revoked_timestamp_and_restart_scrubs_after_7d(self):
        with tempfile.TemporaryDirectory(prefix="dexport_rc11r3_rev_") as td:
            db_path = Path(td) / "uploads.db"
            orig_db = database.DEFAULT_DB_PATH
            database.DEFAULT_DB_PATH = db_path
            try:
                with database.scoped_db_connection(db_path):
                    database.init_db(database.get_connection(db_path))

                ok, res, _ = privacy_service.disconnect_youtube_account(
                    confirm=True,
                    revoke_remote=True,
                    revoke_fn=lambda: (True, None),
                    remove_local_tokens_fn=lambda: 0,
                )
                self.assertTrue(ok)
                rev_ts = database.get_setting("youtube_auth_revoked_at", default="", db_path=db_path)
                self.assertTrue(bool(rev_ts), "youtube_auth_revoked_at must be persisted")

                # Insert synthetic row synced today, then simulate app restart 8 days later
                now = datetime.now(timezone.utc)
                with database.scoped_db_connection(db_path):
                    conn = database.get_connection(db_path)
                    conn.execute(
                        "INSERT INTO uploads (sha256, file_name, file_path, video_id, title, status, youtube_last_synced_at, youtube_sync_state, channel_id) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        ("dup_r3", "r3.mp4", str(Path(td) / "r3.mp4"), "vid3", "Keep Title", "uploaded", now.strftime("%Y-%m-%dT%H:%M:%SZ"), "synced", "UC_R3"),
                    )
                    conn.commit()

                ok_e, res_e, _ = privacy_service.enforce_youtube_api_retention(
                    now_utc=now + timedelta(days=8),
                    revoked=True,
                    revoked_at=privacy_service._parse_iso_utc(rev_ts),
                    dry_run=False,
                    confirm=True,
                    db_path=db_path,
                )
                self.assertTrue(ok_e)
                self.assertEqual(res_e["affected_rows"], 1)
                with database.scoped_db_connection(db_path):
                    row = database.get_connection(db_path).execute("SELECT * FROM uploads WHERE sha256='dup_r3'").fetchone()
                self.assertIsNone(row["channel_id"])
                self.assertEqual(row["sha256"], "dup_r3")
                self.assertEqual(row["title"], "Keep Title")
            finally:
                database.DEFAULT_DB_PATH = orig_db

    def test_workspace_bench_tool_exists(self):
        self.assertTrue((ROOT / "tools" / "bench_rc11.py").is_file())


if __name__ == "__main__":
    unittest.main()
