"""Automated security & validation tests for the DexPort V1 Installer Native Bridge."""
from __future__ import annotations

import http.server
import json
import sys
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "installer"))
import DexPort_Installer_Host as host  # noqa: E402


class TestInstallerBridgeSecurity(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.bridge = host.InstallerBridgeState(preview=True)
        cls.srv = http.server.ThreadingHTTPServer(
            ("127.0.0.1", 0),
            host.make_handler(host.find_frontend_dir(), cls.bridge),
        )
        cls.port = cls.srv.server_address[1]
        cls.base = f"http://127.0.0.1:{cls.port}"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.srv.shutdown()

    def _post(self, path: str, body: dict, headers: dict | None = None):
        data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            self.base + path,
            data=data,
            method="POST",
            headers={"Content-Type": "application/json", **(headers or {})},
        )
        try:
            with urllib.request.urlopen(req) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def test_system_info_returns_token_and_defaults(self):
        with urllib.request.urlopen(self.base + "/api/system-info") as resp:
            self.assertEqual(resp.status, 200)
            data = json.loads(resp.read().decode("utf-8"))
        self.assertTrue(data["preview"])
        self.assertTrue(data["session_token"])
        self.assertIn("Programs", data["default_install_dir"])

    def test_missing_csrf_token_rejected(self):
        code, _ = self._post("/api/validate-path", {"path": host.default_media_dir()})
        self.assertEqual(code, 403)

    def test_bad_host_header_rejected(self):
        req = urllib.request.Request(
            self.base + "/api/system-info",
            headers={"Host": "evil.example.com"},
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req)
        self.assertEqual(ctx.exception.code, 403)

    def test_preview_mode_blocks_install_start(self):
        code, body = self._post(
            "/api/install/start",
            {"dir": host.default_install_dir()},
            headers={"X-DexPort-Token": self.bridge.token},
        )
        self.assertEqual(code, 403)
        self.assertFalse(body["ok"])

    def test_non_allowlisted_url_blocked(self):
        code, body = self._post(
            "/api/open-url",
            {"url": "javascript:alert(1)"},
            headers={"X-DexPort-Token": self.bridge.token},
        )
        self.assertEqual(code, 403)
        self.assertFalse(body["ok"])

    def test_path_traversal_and_system_dir_blocked(self):
        res_trav = host.validate_directory_path(r"C:\Users\You\..\..\Windows", for_install=True)
        self.assertFalse(res_trav["ok"])
        res_sys = host.validate_directory_path(r"C:\Windows\System32", for_install=True)
        self.assertFalse(res_sys["ok"])

    def test_browse_folder_in_preview_is_simulated(self):
        code, body = self._post(
            "/api/browse-folder",
            {"initial": host.default_media_dir()},
            headers={"X-DexPort-Token": self.bridge.token},
        )
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])
        self.assertTrue(body["simulated"])

    def test_install_status_reflects_idle_state(self):
        with urllib.request.urlopen(self.base + "/api/install/status") as resp:
            self.assertEqual(resp.status, 200)
            data = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(data["state"], "idle")
        self.assertTrue(data["preview"])


if __name__ == "__main__":
    unittest.main()
