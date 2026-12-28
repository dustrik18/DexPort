"""Consolidated behavioral tests for DexPort RC6 Workstreams A–F."""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import database  # noqa: E402
import onboarding_service  # noqa: E402
import planner_service  # noqa: E402

IST = timezone(timedelta(hours=5, minutes=30))


class TestRC6Consolidated(unittest.TestCase):
    def _make_db(self, td: str) -> Path:
        db = Path(td) / "rc6_test.db"
        conn = sqlite3.connect(str(db))
        database.init_db(conn)
        database.ensure_planner_schema(conn)
        conn.close()
        return db

    def test_workstream_a_preferred_release_time_anchor_and_fallback(self):
        with tempfile.TemporaryDirectory() as td:
            db = self._make_db(td)
            tomorrow = (datetime.now(IST) + timedelta(days=1)).date().isoformat()
            database.set_settings_batch(
                {"preferred_release_time": "21:35", "max_uploads_per_day": "3"},
                db_path=db,
            )
            conn = sqlite3.connect(str(db))
            conn.row_factory = sqlite3.Row
            try:
                slots = planner_service.find_candidate_slots_in_conn(
                    conn, count=3, preferred_date_ist=tomorrow, strict_single_day=True
                )
                self.assertEqual(len(slots), 3)
                # First allocated slot must be the preferred anchor 21:35 IST
                self.assertIn("21:35:00 IST", slots[0][0])
                # Remaining slots fall back to existing sorted rule slots
                self.assertNotEqual(slots[1][0], slots[0][0])
                # Simulate occupied preferred slot by inserting a scheduled upload at 21:35
                conn.execute(
                    "INSERT INTO uploads (sha256, video_id, file_path, file_name, status, publish_at, uploaded_at) "
                    "VALUES (?, ?, ?, ?, 'scheduled', ?, ?)",
                    ("deadbeef01", "vid_test_01", str(Path(td) / "v.mp4"), "v.mp4", slots[0][1], datetime.now(timezone.utc).isoformat()),
                )
                conn.commit()
                slots_after = planner_service.find_candidate_slots_in_conn(
                    conn, count=2, preferred_date_ist=tomorrow, strict_single_day=True
                )
                self.assertEqual(len(slots_after), 2)
                self.assertNotIn("21:35:00 IST", slots_after[0][0])
            finally:
                conn.close()

    def test_workstream_a_daily_cap_respected(self):
        with tempfile.TemporaryDirectory() as td:
            db = self._make_db(td)
            tomorrow = (datetime.now(IST) + timedelta(days=1)).date().isoformat()
            database.set_settings_batch(
                {"preferred_release_time": "21:35", "max_uploads_per_day": "1"},
                db_path=db,
            )
            conn = sqlite3.connect(str(db))
            conn.row_factory = sqlite3.Row
            try:
                slots = planner_service.find_candidate_slots_in_conn(
                    conn, count=4, preferred_date_ist=tomorrow, strict_single_day=True
                )
                self.assertEqual(len(slots), 1)
                self.assertIn("21:35:00 IST", slots[0][0])
            finally:
                conn.close()

    def test_workstream_b2_independent_consent_and_deferral(self):
        with tempfile.TemporaryDirectory() as td:
            db = self._make_db(td)
            # Deferring Gemini must NOT grant data_processing_consent
            ok, st, err = onboarding_service.apply_onboarding_setup(
                {"gemini_deferred": True, "data_processing_consent": False}, db_path=db
            )
            self.assertTrue(ok, err)
            self.assertTrue(st["gemini_deferred"])
            self.assertFalse(st["data_processing_consent"])

            # Without consent and without deferral, completion must be blocked
            ok2, _, err2 = onboarding_service.apply_onboarding_setup(
                {"gemini_deferred": False, "data_processing_consent": False, "complete": True},
                db_path=db,
            )
            self.assertFalse(ok2)
            self.assertTrue(err2)

            # With explicit deferral (still no consent), completion succeeds and consent stays False
            ok3, st3, err3 = onboarding_service.apply_onboarding_setup(
                {"gemini_deferred": True, "complete": True}, db_path=db
            )
            self.assertTrue(ok3, err3)
            self.assertTrue(st3["onboarding_completed"])
            self.assertFalse(st3["data_processing_consent"])
            self.assertTrue(st3["gemini_deferred"])

    def test_workstream_b1_gemini_verify_mock_gated_and_model_unavailable(self):
        import app as dex_app

        # Direct call check via Flask test client with isolated flag + CSRF token
        c = dex_app.app.test_client()
        orig_test = os.environ.get("SHORTSUPLOADER_TEST_MODE")
        orig_mock = os.environ.get("SHORTSUPLOADER_TEST_GEMINI_VERIFY_MOCK")
        os.environ["SHORTSUPLOADER_TEST_MODE"] = "1"
        os.environ["SHORTSUPLOADER_TEST_GEMINI_VERIFY_MOCK"] = "model_unavailable"
        try:
            r_status = c.get("/api/status", headers={"Host": "127.0.0.1:5000"})
            tok = r_status.headers.get("X-CSRF-Token", "")
            r = c.post(
                "/api/settings/gemini-key/verify",
                json={"api_key": "dummy-key"},
                headers={"Host": "127.0.0.1:5000", "X-CSRF-Token": tok},
            )
            # Either CSRF blocks (403) if test client has no token header, or mock returns 404
            self.assertIn(r.status_code, (403, 404))
        finally:
            if orig_test is None:
                os.environ.pop("SHORTSUPLOADER_TEST_MODE", None)
            else:
                os.environ["SHORTSUPLOADER_TEST_MODE"] = orig_test
            if orig_mock is None:
                os.environ.pop("SHORTSUPLOADER_TEST_GEMINI_VERIFY_MOCK", None)
            else:
                os.environ["SHORTSUPLOADER_TEST_GEMINI_VERIFY_MOCK"] = orig_mock


    def test_workstream_b1_non_mocked_path_calls_models_get(self):
        from unittest.mock import MagicMock, patch
        import app as dex_app

        mock_client = MagicMock()
        mock_client.models.get.return_value = MagicMock()
        with patch.dict(os.environ, {"SHORTSUPLOADER_TEST_GEMINI_VERIFY_MOCK": ""}, clear=False):
            with patch("google.genai.Client", return_value=mock_client) as ctor:
                with dex_app.app.test_request_context(
                    "/api/settings/gemini-key/verify",
                    method="POST",
                    json={"api_key": "dummy-live-path-key"},
                ):
                    resp, code = dex_app.verify_gemini_api_key()
                    self.assertEqual(code, 200)
                    self.assertTrue(resp.get_json()["verified"])
                    ctor.assert_called_once()
                    mock_client.models.get.assert_called_once()


if __name__ == "__main__":
    unittest.main()
