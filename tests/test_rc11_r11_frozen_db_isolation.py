"""RC11-R11 regression tests: frozen per-user DB isolation in database.get_default_db_path()."""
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

import database


class TestRC11R11FrozenDBIsolation(unittest.TestCase):
    def test_01_frozen_uses_localappdata_even_if_dev_db_exists(self) -> None:
        with tempfile.TemporaryDirectory(prefix="dxp_r11_localapp_") as td:
            fake_local = Path(td)
            expected = fake_local / "ShortsUploader" / "uploads.db"
            orig_exists = Path.exists

            def fake_exists(self: Path) -> bool:
                if str(self).lower() == r"d:\youtube\shortsuploader\uploads.db":
                    return True
                return orig_exists(self)

            clean_env = {
                k: v
                for k, v in os.environ.items()
                if k not in ("SHORTSUPLOADER_DB_PATH", "SHORTSUPLOADER_ISOLATED_TEST", "SHORTSUPLOADER_STRICT_ISOLATION")
            }
            clean_env["LOCALAPPDATA"] = str(fake_local)

            with mock.patch.dict(os.environ, clean_env, clear=True), \
                 mock.patch.object(sys, "frozen", True, create=True), \
                 mock.patch.object(Path, "exists", fake_exists):
                resolved = database.get_default_db_path()
                self.assertEqual(resolved, expected)
                self.assertTrue(expected.parent.is_dir())
                self.assertNotIn("d:\\youtube\\shortsuploader", str(resolved).lower())

    def test_02_env_override_wins_when_frozen(self) -> None:
        with tempfile.TemporaryDirectory(prefix="dxp_r11_env_") as td:
            override = Path(td) / "custom.db"
            clean_env = {
                k: v
                for k, v in os.environ.items()
                if k not in ("SHORTSUPLOADER_ISOLATED_TEST", "SHORTSUPLOADER_STRICT_ISOLATION")
            }
            clean_env["SHORTSUPLOADER_DB_PATH"] = str(override)

            with mock.patch.dict(os.environ, clean_env, clear=True), \
                 mock.patch.object(sys, "frozen", True, create=True):
                self.assertEqual(database.get_default_db_path(), override)

    def test_03_non_frozen_preserves_dev_precedence(self) -> None:
        orig_exists = Path.exists

        def fake_exists(self: Path) -> bool:
            if str(self).lower() == r"d:\youtube\shortsuploader\uploads.db":
                return True
            return orig_exists(self)

        clean_env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("SHORTSUPLOADER_DB_PATH", "SHORTSUPLOADER_ISOLATED_TEST", "SHORTSUPLOADER_STRICT_ISOLATION")
        }
        with mock.patch.dict(os.environ, clean_env, clear=True), \
             mock.patch.object(sys, "frozen", False, create=True), \
             mock.patch.object(Path, "exists", fake_exists):
            self.assertEqual(database.get_default_db_path(), Path(r"D:\YouTube\ShortsUploader\uploads.db"))

    def test_04_build_version_rc11_r11(self) -> None:
        with tempfile.TemporaryDirectory(prefix="dxp_r11_ver_", ignore_cleanup_errors=True) as td:
            root = Path(td)
            (root / "creds").mkdir()
            (root / "data").mkdir()
            (root / ".env").write_text("", encoding="utf-8")
            with mock.patch.dict(
                os.environ,
                {
                    "SHORTSUPLOADER_ISOLATED_TEST": "1",
                    "SHORTSUPLOADER_STRICT_ISOLATION": "1",
                    "SHORTSUPLOADER_DB_PATH": str(root / "app.db"),
                    "SHORTSUPLOADER_DATA_DIR": str(root / "data"),
                    "SHORTSUPLOADER_CREDENTIAL_DIR": str(root / "creds"),
                    "SHORTSUPLOADER_DOTENV_PATH": str(root / ".env"),
                    "SHORTSUPLOADER_PENDING_DIR": str(root),
                    "SHORTSUPLOADER_APPROVED_DIR": str(root),
                    "SHORTSUPLOADER_UPLOADED_DIR": str(root),
                    "SHORTSUPLOADER_REJECTED_DIR": str(root),
                },
                clear=False,
            ):
                import app as dapp
                self.assertEqual(dapp.BUILD_VERSION, "0.12.8-rc11-r11")


if __name__ == "__main__":
    unittest.main(verbosity=2)
