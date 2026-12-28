"""Headless unit tests for POST /api/system/open-external-url allowlist validation."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

_TMP_DIR = tempfile.TemporaryDirectory(prefix="dexport_url_test_")
os.environ.setdefault("SHORTSUPLOADER_ISOLATED_TEST", "1")
os.environ.setdefault("SHORTSUPLOADER_STRICT_ISOLATION", "1")
os.environ.setdefault("SHORTSUPLOADER_DRY_RUN", "1")
os.environ.setdefault("SHORTSUPLOADER_DATA_DIR", _TMP_DIR.name)
os.environ.setdefault("SHORTSUPLOADER_DB_PATH", str(Path(_TMP_DIR.name) / "uploads.db"))
os.environ.setdefault("SHORTSUPLOADER_CREDENTIAL_DIR", str(Path(_TMP_DIR.name) / "creds"))

import app as dex_app  # noqa: E402


class TestOpenExternalUrlAllowlist(unittest.TestCase):
    def setUp(self) -> None:
        dex_app.app.config["TESTING"] = True
        self.client = dex_app.app.test_client()
        self.headers = {"X-CSRF-Token": dex_app.CSRF_TOKEN}

    def test_requires_csrf_token(self) -> None:
        resp = self.client.post(
            "/api/system/open-external-url",
            json={"url": "https://console.cloud.google.com/apis/dashboard"},
        )
        self.assertEqual(resp.status_code, 403)

    def test_allowed_https_google_urls(self) -> None:
        allowed = [
            "https://console.cloud.google.com/apis/dashboard",
            "https://aistudio.google.com/app/apikey",
            "https://mail.google.com/mail/?view=cm&fs=1&to=dexport.support@gmail.com&su=Bug",
        ]
        for url in allowed:
            with self.subTest(url=url):
                resp = self.client.post(
                    "/api/system/open-external-url",
                    json={"url": url},
                    headers=self.headers,
                )
                self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
                data = resp.get_json()
                self.assertTrue(data["ok"])
                self.assertTrue(data["opened"])

    def test_blocked_schemes_hosts_and_params(self) -> None:
        blocked = [
            "",
            "mailto:dexport.support@gmail.com",
            "javascript:alert(1)",
            "file:///C:/Windows/win.ini",
            "http://console.cloud.google.com/",
            "https://evil.example.com/",
            "https://console.cloud.google.com.evil.com/",
            "https://user:pass@console.cloud.google.com/",
            "https://console.cloud.google.com:8443/",
            "https://console.cloud.google.com/?authuser=0",
            "https://mail.google.com/mail/?view=cm&fs=1&authuser=1",
            "https://mail.google.com/mail/?view=cm&fs=1&%61uthuser=1",
            "https://mail.google.com/mail/?view=cm&fs=1&%2561uthuser=1",
            "https://mail.google.com/mail/?view=inbox",
            "https://mail.google.com/other/?view=cm&fs=1",
            "https://console.cloud.google.com/" + ("a" * 2200),
        ]
        for url in blocked:
            with self.subTest(url=url[:80]):
                resp = self.client.post(
                    "/api/system/open-external-url",
                    json={"url": url},
                    headers=self.headers,
                )
                self.assertEqual(resp.status_code, 400, f"Expected 400 for {url[:80]}")
                self.assertFalse(resp.get_json()["ok"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
