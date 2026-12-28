"""Unit & smoke tests for the main-thread Qt folder picker bridge and reusable workspace reminder modal."""
from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

# Ensure strict isolation before importing app/database
_TMP_ROOT = Path(tempfile.mkdtemp(prefix="dexport_ws_test_"))
os.environ["SHORTSUPLOADER_TEST_MODE"] = "1"
os.environ["SHORTSUPLOADER_ISOLATED_TEST"] = "1"
os.environ["SHORTSUPLOADER_STRICT_ISOLATION"] = "1"
os.environ["SHORTSUPLOADER_DB_PATH"] = str(_TMP_ROOT / "test_uploads.db")
os.environ["SHORTSUPLOADER_DATA_DIR"] = str(_TMP_ROOT / "data")
os.environ["SHORTSUPLOADER_CREDENTIAL_DIR"] = str(_TMP_ROOT / "creds")
os.environ["SHORTSUPLOADER_DOTENV_PATH"] = str(_TMP_ROOT / "nonexistent.env")
os.environ["SHORTSUPLOADER_PENDING_DIR"] = str(_TMP_ROOT / "iso_pending")
os.environ["SHORTSUPLOADER_UPLOADED_DIR"] = str(_TMP_ROOT / "iso_uploaded")
os.environ["SHORTSUPLOADER_FAILED_DIR"] = str(_TMP_ROOT / "iso_failed")
os.environ["SHORTSUPLOADER_REJECTED_DIR"] = str(_TMP_ROOT / "iso_rejected")

import app as app_mod
import database


def tearDownModule() -> None:
    shutil.rmtree(_TMP_ROOT, ignore_errors=True)


class TestWorkspaceBrowseAndReminder(unittest.TestCase):
    def setUp(self) -> None:
        app_mod.app.config["TESTING"] = True
        self.client = app_mod.app.test_client()
        self.csrf_headers = {"X-CSRF-Token": app_mod.CSRF_TOKEN}
        # Clear workspace settings in isolated DB before each test
        database.set_settings_batch({
            "onboarding_media_root": "",
            "pending_folder": "",
            "uploaded_folder": "",
            "rejected_folder": "",
            "failed_folder": "",
        })

    def test_01_shared_qt_folder_picker_bridge_select_and_cancel(self) -> None:
        calls: list[tuple[str, str]] = []

        def fake_picker(title: str, initial_dir: str) -> str:
            calls.append((title, initial_dir))
            return str(_TMP_ROOT / "ChosenWorkspace")

        env_no_iso = {
            k: v
            for k, v in os.environ.items()
            if k not in ("SHORTSUPLOADER_TEST_MODE", "SHORTSUPLOADER_ISOLATED_TEST", "SHORTSUPLOADER_STRICT_ISOLATION")
        }
        prev = app_mod._desktop_folder_picker
        try:
            app_mod.register_desktop_folder_picker(fake_picker)
            with mock.patch.dict(os.environ, env_no_iso, clear=True):
                r1 = self.client.post(
                    "/api/onboarding/browse-folder",
                    json={"initial": str(_TMP_ROOT)},
                    headers=self.csrf_headers,
                )
                self.assertEqual(r1.status_code, 200)
                d1 = r1.get_json()
                self.assertTrue(d1["ok"])
                self.assertTrue(d1["supported"])
                self.assertFalse(d1["cancelled"])
                self.assertEqual(Path(d1["path"]), _TMP_ROOT / "ChosenWorkspace")

                r2 = self.client.post(
                    "/api/system/folders/browse",
                    json={"initial_dir": str(_TMP_ROOT)},
                    headers=self.csrf_headers,
                )
                self.assertEqual(r2.status_code, 200)
                d2 = r2.get_json()
                self.assertTrue(d2["ok"])
                self.assertTrue(d2["supported"])
                self.assertEqual(Path(d2["path"]), _TMP_ROOT / "ChosenWorkspace")

                # Cancel returns cancelled=True cleanly
                app_mod.register_desktop_folder_picker(lambda _t, _i: "")
                r3 = self.client.post(
                    "/api/onboarding/browse-folder",
                    json={"initial": ""},
                    headers=self.csrf_headers,
                )
                self.assertEqual(r3.status_code, 200)
                d3 = r3.get_json()
                self.assertTrue(d3["ok"])
                self.assertTrue(d3["cancelled"])
                self.assertIsNone(d3["path"])
            self.assertEqual(len(calls), 2)
        finally:
            app_mod.register_desktop_folder_picker(prev)

    def test_02_unconfigured_workspace_blocks_quick_actions_and_scan_with_409(self) -> None:
        st = self.client.get("/api/system/workspace-readiness").get_json()
        self.assertFalse(st["ready"])
        self.assertEqual(st["missing_reason"], "not_configured")

        for target in ("pending", "uploaded", "rejected", "failed"):
            r = self.client.post(
                "/api/system/quick-action",
                json={"target": target},
                headers=self.csrf_headers,
            )
            self.assertEqual(r.status_code, 409, f"Expected 409 for target={target}")
            body = r.get_json()
            self.assertEqual(body.get("code"), "WORKSPACE_NOT_CONFIGURED")
            self.assertEqual(body.get("target"), target)

        scan = self.client.post("/api/queue/scan", json={}, headers=self.csrf_headers)
        self.assertEqual(scan.status_code, 409)
        self.assertEqual(scan.get_json().get("code"), "WORKSPACE_NOT_CONFIGURED")

    def test_03_missing_subfolder_triggers_reminder_then_setup_creates_all_four(self) -> None:
        ws_root = _TMP_ROOT / "MyDexPortWorkspace"
        r = self.client.post(
            "/api/onboarding/setup",
            json={"media_root": str(ws_root)},
            headers=self.csrf_headers,
        )
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.get_json()["success"])

        for leaf in ("Pending", "Uploaded", "Rejected", "Failed"):
            self.assertTrue((ws_root / leaf).is_dir(), f"Missing {leaf}")

        st_ok = self.client.get("/api/system/workspace-readiness").get_json()
        self.assertTrue(st_ok["ready"])

        for target in ("pending", "uploaded", "rejected", "failed"):
            qa = self.client.post(
                "/api/system/quick-action",
                json={"target": target},
                headers=self.csrf_headers,
            )
            self.assertEqual(qa.status_code, 200, f"Expected 200 for {target}")

        # Delete one subfolder and verify readiness catches it
        shutil.rmtree(ws_root / "Rejected")
        st_miss = self.client.get("/api/system/workspace-readiness?target=rejected").get_json()
        self.assertFalse(st_miss["ready"])
        self.assertEqual(st_miss["missing_reason"], "subfolders_missing")
        self.assertIn("rejected", st_miss["missing_subfolders"])

        qa_miss = self.client.post(
            "/api/system/quick-action",
            json={"target": "rejected"},
            headers=self.csrf_headers,
        )
        self.assertEqual(qa_miss.status_code, 409)
        self.assertEqual(qa_miss.get_json().get("code"), "WORKSPACE_NOT_CONFIGURED")

    def test_04_template_reuses_exact_modal_design_and_shared_browse_handler(self) -> None:
        html = (Path(__file__).resolve().parent.parent / "templates" / "index.html").read_text(encoding="utf-8")
        self.assertIn('id="dexport-workspace-reminder-modal"', html)
        self.assertIn('id="dxp-ws-media-root"', html)
        self.assertIn('id="dxp-ws-browse"', html)
        self.assertIn('id="dxp-ws-confirm"', html)
        self.assertIn('id="dxp-ws-cancel"', html)
        self.assertIn("window.dxpBrowseFolder = async function", html)
        self.assertIn("window.ensureWorkspaceReady = async function", html)
        self.assertIn("window.openWorkspaceReminderModal = async function", html)
        # All 3 surfaces call the shared helper
        self.assertGreaterEqual(html.count("window.dxpBrowseFolder("), 3)
        # Triggers wired
        self.assertGreaterEqual(html.count("window.ensureWorkspaceReady("), 3)
        # Reuses existing onboarding markup classes
        for cls in ("dxp-dialog", "dxp-ob-shell-head", "dxp-ob-heading", "dxp-ob-folder-grid", "dxp-ob-folder-card", "dxp-ob-foot"):
            self.assertIn(cls, html)


if __name__ == "__main__":
    unittest.main()
