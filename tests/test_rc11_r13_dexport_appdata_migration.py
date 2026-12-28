"""RC11-R13 unit tests: DexPort %LOCALAPPDATA% path rebrand & copy-not-move migration."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import app as app_mod
import database


class TestRC11R13DexPortAppDataMigration(unittest.TestCase):
    def test_01_build_version_is_rc11_r13(self) -> None:
        self.assertEqual(app_mod.BUILD_VERSION, "0.12.8-rc11-r13")

    def test_02_frozen_db_path_uses_dexport_not_production_or_shortsuploader(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            local_app_data = Path(tmp) / "LocalAppData"
            local_app_data.mkdir(parents=True, exist_ok=True)
            env = {
                k: v
                for k, v in os.environ.items()
                if k != "SHORTSUPLOADER_DB_PATH"
            }
            env["LOCALAPPDATA"] = str(local_app_data)

            orig_exists = Path.exists

            def fake_exists(self_path: Path) -> bool:
                if str(self_path).lower() == r"d:\youtube\shortsuploader\uploads.db":
                    return True
                return orig_exists(self_path)

            with (
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch.object(sys, "frozen", True, create=True),
                mock.patch.object(Path, "exists", fake_exists),
                mock.patch.object(database, "migrate_legacy_appdata_if_needed"),
            ):
                resolved = database.get_default_db_path()

            expected = local_app_data / "DexPort" / "uploads.db"
            self.assertEqual(resolved, expected)
            self.assertNotIn("shortsuploader", str(resolved).lower())

    def test_03_copy_not_move_migration_preserves_legacy_dir(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            root = Path(tmp)
            legacy = root / "ShortsUploader"
            target = root / "DexPort"
            (legacy / "credentials").mkdir(parents=True, exist_ok=True)

            (legacy / "uploads.db").write_bytes(b"sqlite-legacy-db")
            (legacy / "channel_avatar.png").write_bytes(b"png-bytes")
            (legacy / "window_state.ini").write_text("[win]\nmax=1\n", encoding="utf-8")
            (legacy / "credentials" / "token.dpapi").write_bytes(b"dpapi-token")
            (legacy / "credentials" / "gemini_key.dpapi").write_bytes(b"dpapi-gemini")

            result = database.migrate_legacy_appdata_if_needed(target, legacy_dir=legacy)
            self.assertTrue(result, "Expected migration to run and return True")

            # Copied files exist with identical content
            self.assertEqual((target / "uploads.db").read_bytes(), b"sqlite-legacy-db")
            self.assertEqual((target / "channel_avatar.png").read_bytes(), b"png-bytes")
            self.assertEqual((target / "window_state.ini").read_text(encoding="utf-8"), "[win]\nmax=1\n")
            self.assertEqual((target / "credentials" / "token.dpapi").read_bytes(), b"dpapi-token")
            self.assertEqual((target / "credentials" / "gemini_key.dpapi").read_bytes(), b"dpapi-gemini")
            self.assertTrue((target / ".migrated_from_shortsuploader").is_file())

            # Legacy folder completely intact (copy-not-move)
            self.assertEqual((legacy / "uploads.db").read_bytes(), b"sqlite-legacy-db")
            self.assertEqual((legacy / "credentials" / "token.dpapi").read_bytes(), b"dpapi-token")

    def test_04_migration_never_overwrites_existing_dexport_db(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            root = Path(tmp)
            legacy = root / "ShortsUploader"
            target = root / "DexPort"
            legacy.mkdir(parents=True, exist_ok=True)
            target.mkdir(parents=True, exist_ok=True)

            (legacy / "uploads.db").write_bytes(b"old-legacy-db")
            (target / "uploads.db").write_bytes(b"current-dexport-db")

            result = database.migrate_legacy_appdata_if_needed(target, legacy_dir=legacy)
            self.assertFalse(result, "Expected migration to skip when DexPort uploads.db already exists")
            self.assertEqual((target / "uploads.db").read_bytes(), b"current-dexport-db")
            self.assertEqual((legacy / "uploads.db").read_bytes(), b"old-legacy-db")


if __name__ == "__main__":
    unittest.main()
