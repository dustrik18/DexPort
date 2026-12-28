"""DexPort RC6-R1 — Behavioral tests for isolation hardening and version synchronization.

Uses disposable temporary sentinel directories only. Never reads, writes, or inspects
real production credentials, databases, or media files.
"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import database
import diagnostics_service
import logger as app_logger
import settings_service
import youtube_auth


class TestRC6IsolationAndVersion(unittest.TestCase):
    def _base_env(self, td: Path) -> dict[str, str]:
        return {
            "SHORTSUPLOADER_ISOLATED_TEST": "1",
            "SHORTSUPLOADER_STRICT_ISOLATION": "1",
            "SHORTSUPLOADER_CREDENTIAL_DIR": str(td / "creds"),
            "SHORTSUPLOADER_DB_PATH": str(td / "db" / "app.db"),
            "SHORTSUPLOADER_DATA_DIR": str(td / "data"),
            "SHORTSUPLOADER_DOTENV_PATH": str(td / ".env"),
            "LOCALAPPDATA": str(td / "localappdata"),
        }

    def test_01_valid_isolated_credential_and_gemini_paths(self):
        with tempfile.TemporaryDirectory(prefix="dxp_iso_ok_") as raw:
            td = Path(raw)
            with mock.patch.dict(os.environ, self._base_env(td), clear=False):
                cdir = youtube_auth.get_credentials_dir()
                gdir = settings_service.get_gemini_credential_dir()
                expected = Path(os.path.realpath(str(td / "creds")))
                self.assertEqual(cdir, expected)
                self.assertEqual(gdir, expected)
                self.assertTrue(cdir.is_dir())
                # Channel cache and avatar stay strictly inside isolated root
                self.assertEqual(youtube_auth.get_channel_cache_file().parent, expected)
                self.assertEqual(youtube_auth.get_channel_avatar_file().parent, expected.parent)
                # Fresh isolated dir defaults to DPAPI mode
                self.assertTrue(youtube_auth.is_dpapi_token_mode_enabled())

    def test_02_missing_credential_override_fails_closed(self):
        with tempfile.TemporaryDirectory(prefix="dxp_iso_miss_") as raw:
            td = Path(raw)
            env = self._base_env(td)
            env.pop("SHORTSUPLOADER_CREDENTIAL_DIR")
            with mock.patch.dict(os.environ, env, clear=False):
                os.environ.pop("SHORTSUPLOADER_CREDENTIAL_DIR", None)
                with self.assertRaises(RuntimeError):
                    youtube_auth.get_credentials_dir()

    def test_03_production_and_traversal_and_relative_credential_paths_rejected(self):
        bad_values = [
            r"D:\YouTube\ShortsUploader\credentials",
            r"d:\youtube\shortsuploader\sub\creds",
            r"C:\Temp\..\YouTube\ShortsUploader\creds",
            r"relative\creds",
            "C:\\",
        ]
        for bad in bad_values:
            with self.subTest(bad=bad):
                with mock.patch.dict(
                    os.environ,
                    {
                        "SHORTSUPLOADER_ISOLATED_TEST": "1",
                        "SHORTSUPLOADER_STRICT_ISOLATION": "1",
                        "SHORTSUPLOADER_CREDENTIAL_DIR": bad,
                    },
                    clear=False,
                ):
                    with self.assertRaises(RuntimeError):
                        youtube_auth.get_credentials_dir()

    def test_04_database_isolation_valid_and_fail_closed(self):
        with tempfile.TemporaryDirectory(prefix="dxp_db_iso_") as raw:
            td = Path(raw)
            env = self._base_env(td)
            with mock.patch.dict(os.environ, env, clear=False):
                db_p = database.get_default_db_path()
                self.assertEqual(db_p, Path(os.path.realpath(str(td / "db" / "app.db"))))
                self.assertTrue(db_p.parent.is_dir())

            # Missing DB override fails closed (never falls back to D:\YouTube\ShortsUploader\uploads.db)
            env_no_db = dict(env)
            env_no_db.pop("SHORTSUPLOADER_DB_PATH")
            with mock.patch.dict(os.environ, env_no_db, clear=False):
                os.environ.pop("SHORTSUPLOADER_DB_PATH", None)
                with self.assertRaises(RuntimeError):
                    database.get_default_db_path()

            # Production DB path rejected
            for bad_db in (
                r"D:\YouTube\ShortsUploader\uploads.db",
                r"d:\youtube\shortsuploader\nested\x.db",
                r"relative.db",
                r"C:\temp\..\temp\x.db",
            ):
                with self.subTest(bad_db=bad_db):
                    with mock.patch.dict(
                        os.environ,
                        {"SHORTSUPLOADER_ISOLATED_TEST": "1", "SHORTSUPLOADER_DB_PATH": bad_db},
                        clear=False,
                    ):
                        with self.assertRaises(RuntimeError):
                            database.get_default_db_path()

    def test_05_logger_isolation_never_uses_production_logs(self):
        with tempfile.TemporaryDirectory(prefix="dxp_log_iso_") as raw:
            td = Path(raw)
            with mock.patch.dict(os.environ, self._base_env(td), clear=False):
                ld = app_logger.get_log_dir()
                self.assertEqual(ld, Path(os.path.realpath(str(td / "data" / "logs"))))
                self.assertNotIn("shortsuploader", str(ld).lower())

            # Unsafe SHORTSUPLOADER_DATA_DIR raises RuntimeError instead of touching prod
            with mock.patch.dict(
                os.environ,
                {
                    "SHORTSUPLOADER_ISOLATED_TEST": "1",
                    "SHORTSUPLOADER_DATA_DIR": r"D:\YouTube\ShortsUploader\logs",
                },
                clear=False,
            ):
                with self.assertRaises(RuntimeError):
                    app_logger.get_log_dir()

    def test_06_non_isolated_credential_dir_preserves_legacy_contract(self):
        with tempfile.TemporaryDirectory(prefix="dxp_noniso_") as raw:
            td = Path(raw)
            clean_env = {
                "SHORTSUPLOADER_ISOLATED_TEST": "0",
                "SHORTSUPLOADER_STRICT_ISOLATION": "0",
                "LOCALAPPDATA": str(td),
            }
            with mock.patch.dict(os.environ, clean_env, clear=False):
                os.environ.pop("SHORTSUPLOADER_CREDENTIAL_DIR", None)
                cdir = youtube_auth.get_credentials_dir()
                self.assertEqual(cdir, td / "ShortsUploader" / "credentials")

    def test_07_settings_forbids_singular_and_plural_credential_env_keys(self):
        for k in (
            "SHORTSUPLOADER_CREDENTIAL_DIR",
            "SHORTSUPLOADER_CREDENTIALS_DIR",
            "SHORTSUPLOADER_DB_PATH",
            "SHORTSUPLOADER_DATA_DIR",
            "SHORTSUPLOADER_DOTENV_PATH",
        ):
            self.assertIn(k, settings_service.FORBIDDEN_CREDENTIAL_AND_ENV_KEYS)
        ok, err = settings_service.update_setting("SHORTSUPLOADER_CREDENTIAL_DIR", r"C:\evil") if hasattr(settings_service, "update_setting") else (False, "forbidden")
        if hasattr(settings_service, "update_setting"):
            self.assertFalse(ok)

    def test_08_version_synchronization_and_public_doc_allowlist(self):
        import app as app_mod
        self.assertEqual(app_mod.BUILD_VERSION, "0.12.8-rc6")
        doc = diagnostics_service.load_bundled_doc("release_notes")
        self.assertIsNotNone(doc)
        self.assertIn("v0.12.8-rc6", doc["title"])
        # Internal docs must NOT be exposed by diagnostics_service allowlist
        self.assertIsNone(diagnostics_service.load_bundled_doc("dpdp"))
        self.assertIsNone(diagnostics_service.load_bundled_doc("migration_runbook"))

        ws = Path(__file__).resolve().parent.parent
        vi = (ws / "dexport_version_info.txt").read_text(encoding="utf-8")
        self.assertIn("filevers=(0, 12, 8, 0)", vi)
        self.assertIn("prodvers=(0, 12, 8, 0)", vi)
        self.assertIn("'FileVersion', '0.12.8.0'", vi)
        self.assertIn("'ProductVersion', '0.12.8-rc6'", vi)

        inst_js = (ws / "installer" / "frontend_refined" / "app.js").read_text(encoding="utf-8")
        self.assertIn("Version 0.12.8-rc6", inst_js)
        self.assertNotIn("Version 0.12.8-rc1", inst_js)

        spec_txt = (ws / "DexPort.spec").read_text(encoding="utf-8")
        self.assertIn("_PUBLIC_LEGAL_DOCS", spec_txt)
        # Ensure internal doc filenames only appear in comment, not in _PUBLIC_LEGAL_DOCS list
        list_block = spec_txt.split("_PUBLIC_LEGAL_DOCS = [", 1)[1].split("]", 1)[0]
        self.assertNotIn("INDIAN_DPDP_COMPLIANCE_MATRIX.md", list_block)
        self.assertNotIn("PRODUCTION_DPAPI_MIGRATION_RUNBOOK.md", list_block)


if __name__ == "__main__":
    unittest.main()
