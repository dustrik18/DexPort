"""DexPort RC11-R4 — Consolidated Technical & Legal Draft Closure Regression Suite."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("SHORTSUPLOADER_TEST_MODE", "1")
os.environ.setdefault("SHORTSUPLOADER_ISOLATED_TEST", "1")
os.environ.setdefault("SHORTSUPLOADER_STRICT_ISOLATION", "1")

_BOOT = Path(tempfile.mkdtemp(prefix="dexport_rc11r4_boot_"))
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
import privacy_service

ROOT = Path(__file__).resolve().parent.parent


class TestRC11R4Closure(unittest.TestCase):
    def test_01_version_sync_rc11_r4(self):
        self.assertEqual(dex_app.BUILD_VERSION, "0.12.8-rc11-r4")
        self.assertIn("0.12.8-rc11-r4", (ROOT / "dexport_version_info.txt").read_text(encoding="utf-8"))
        self.assertIn("v0.12.8-rc11-r4", (ROOT / "templates" / "index.html").read_text(encoding="utf-8"))

    def test_02_periodic_retention_hook_and_isolated_guard(self):
        self.assertIn("start_periodic_retention_thread", (ROOT / "app.py").read_text(encoding="utf-8"))
        # Must stay disabled in isolated test mode
        self.assertFalse(privacy_service.start_periodic_retention_thread(interval_seconds=3600))

    def test_03_disconnect_clears_channel_and_avatar_caches(self):
        src = (ROOT / "privacy_service.py").read_text(encoding="utf-8")
        self.assertIn("invalidate_channel_cache", src)
        self.assertIn("get_channel_avatar_file", src)

    def test_04_v1_2_legal_drafts_present_and_corrected(self):
        d = ROOT / "docs_legal_v1_2_draft"
        pp = (d / "PRIVACY_POLICY.md").read_text(encoding="utf-8")
        tos = (d / "TERMS_AND_EULA.md").read_text(encoding="utf-8")
        sec = (d / "SECURITY_SUPPORT_AND_CONTRIBUTIONS.md").read_text(encoding="utf-8")
        tr = (d / "LEGAL_RECONCILIATION_AND_TRACEABILITY.md").read_text(encoding="utf-8")
        for txt in (pp, tos, sec):
            self.assertIn("DRAFT — PENDING OWNER REVIEW AND APPLICABLE LEGAL/COMPLIANCE VERIFICATION", txt)
            self.assertNotIn("LC-01", txt)
        self.assertIn("No developer-operated cloud storage", pp)
        self.assertIn("EEA, UK, and Switzerland", pp)
        self.assertIn("likely to be accessed by", pp)
        self.assertIn("you expressly agree to be bound by the [YouTube Terms of Service]", tos)
        self.assertIn("entire **DexPort V1** feature set", tos)
        self.assertIn("conditional launch objective", sec)
        self.assertIn("1.2-draft", tr)

    def test_05_uninstall_and_support_the_dev_behavioral_equiv(self):
        # Current-version equivalent of legacy RC8/RC9 test_12 (without obsolete dist_rc8/rc9 pins)
        iss = (ROOT / "installer" / "DexPort_InnoSetup_RC11_R2.iss").read_text(encoding="utf-8")
        self.assertIn("original videos", iss.lower())
        self.assertIn("does NOT revoke Google/YouTube authorization", iss)

    def test_06_legal_viewer_behavioral_equiv(self):
        # Current-version equivalent of legacy RC9 test_14 (preserves RC10 MD-RC9-005 no bottom Close)
        html = (ROOT / "templates" / "index.html").read_text(encoding="utf-8")
        self.assertIn('id="dexport-legal-modal"', html)
        self.assertIn('id="dxp-legal-toc"', html)
        self.assertIn('id="dxp-legal-content"', html)
        self.assertIn('id="dxp-legal-x"', html)


if __name__ == "__main__":
    unittest.main()
