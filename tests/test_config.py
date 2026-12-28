import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

from app.config import load_privacy_settings, migrate_legacy_db


def make_legacy_database(path):
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE fixture(value TEXT)")
    conn.execute("INSERT INTO fixture VALUES ('synthetic WAL record')")
    conn.commit()
    return conn


class LegacyMigrationTests(unittest.TestCase):
    def test_empty_legacy_file_with_recovery_sidecar_cannot_publish_empty_history(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "legacy.db"
            source.touch()
            sidecar = Path(str(source) + "-wal")
            sidecar.write_bytes(b"synthetic recovery")
            destination = Path(directory) / "history.db"
            with self.assertLogs("app.config", level="ERROR"), self.assertRaisesRegex(sqlite3.OperationalError, "sidecar"):
                migrate_legacy_db(source, destination)
            self.assertFalse(destination.exists())
            self.assertEqual(b"synthetic recovery", sidecar.read_bytes())

    def test_missing_legacy_main_with_recovery_files_stops_first_launch_only(self):
        for suffix in ("-wal", "-shm", "-journal"):
            with self.subTest(suffix=suffix), tempfile.TemporaryDirectory() as directory:
                source = Path(directory) / "legacy.db"
                destination = Path(directory) / "history.db"
                sidecar = Path(str(source) + suffix)
                sidecar.write_bytes(b"synthetic recovery file")
                with self.assertLogs("app.config", level="ERROR"), self.assertRaises(sqlite3.OperationalError):
                    migrate_legacy_db(source, destination)
                self.assertFalse(destination.exists())
                destination.write_bytes(b"current fixture")
                migrate_legacy_db(source, destination)
                self.assertEqual(b"current fixture", destination.read_bytes())
                self.assertEqual(b"synthetic recovery file", sidecar.read_bytes())

    def test_inaccessible_legacy_database_cannot_be_treated_as_missing(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "legacy.db"
            destination = Path(directory) / "history.db"
            source.write_bytes(b"legacy fixture")
            lstat = os.lstat

            def inaccessible(path, *args, **kwargs):
                if path == source:
                    raise PermissionError("synthetic access failure")
                return lstat(path, *args, **kwargs)

            # exists() returns False for both access denial and a missing file.
            with (
                mock.patch("app.config.os.path.exists", return_value=False),
                mock.patch("app.config.os.lstat", side_effect=inaccessible),
                mock.patch("app.config.sqlite3.connect") as connect,
                self.assertLogs("app.config", level="ERROR"),
                self.assertRaises(PermissionError),
            ):
                migrate_legacy_db(source, destination)
            connect.assert_not_called()
            self.assertFalse(destination.exists())
            self.assertEqual(b"legacy fixture", source.read_bytes())

    def test_migration_refuses_orphaned_destination_sidecars(self):
        for suffix in ("-wal", "-shm", "-journal"):
            with self.subTest(suffix=suffix), tempfile.TemporaryDirectory() as directory:
                source = Path(directory) / "legacy.db"
                destination = Path(directory) / "data" / "history.db"
                destination.parent.mkdir()
                sidecar = destination.parent / (destination.name + suffix)
                sidecar.write_bytes(b"recovery fixture")
                with closing(make_legacy_database(source)) as conn:
                    with (
                        self.assertLogs("app.config", level="ERROR"),
                        self.assertRaisesRegex(sqlite3.OperationalError, "sidecar"),
                    ):
                        migrate_legacy_db(source, destination)
                    self.assertEqual("synthetic WAL record", conn.execute("SELECT value FROM fixture").fetchone()[0])
                self.assertEqual([sidecar], list(destination.parent.iterdir()))
                self.assertEqual(b"recovery fixture", sidecar.read_bytes())

    def test_sidecar_appearing_during_backup_blocks_publication(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "legacy.db"
            destination = Path(directory) / "data" / "history.db"
            sidecar = destination.parent / "history.db-wal"
            connect = sqlite3.connect

            def connect_during_migration(*args, **kwargs):
                if kwargs.get("uri"):
                    sidecar.write_bytes(b"concurrent recovery fixture")
                return connect(*args, **kwargs)

            with (
                closing(make_legacy_database(source)),
                mock.patch("app.config.sqlite3.connect", side_effect=connect_during_migration),
                self.assertLogs("app.config", level="ERROR"),
                self.assertRaisesRegex(sqlite3.OperationalError, "sidecar"),
            ):
                migrate_legacy_db(source, destination)
            self.assertEqual([sidecar], list(destination.parent.iterdir()))
            self.assertEqual(b"concurrent recovery fixture", sidecar.read_bytes())

    def test_staged_integrity_failure_preserves_source_without_publication(self):
        class InvalidSnapshotConnection(sqlite3.Connection):
            def execute(self, sql, *args):
                if sql == "PRAGMA integrity_check":
                    return mock.Mock(fetchone=lambda: ("synthetic integrity failure",))
                return super().execute(sql, *args)

        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "legacy.db"
            destination = Path(temp_dir) / "data" / "history.db"
            conn = make_legacy_database(source)
            connect = sqlite3.connect

            def connect_for_validation(path, **kwargs):
                if kwargs.get("uri"):
                    return connect(path, **kwargs)
                return connect(path, factory=InvalidSnapshotConnection, **kwargs)

            try:
                with (
                    mock.patch("app.config.sqlite3.connect", side_effect=connect_for_validation),
                    self.assertLogs("app.config", level="ERROR"),
                    self.assertRaisesRegex(sqlite3.DatabaseError, "integrity validation"),
                ):
                    migrate_legacy_db(str(source), str(destination))
                self.assertFalse(destination.exists())
                self.assertTrue(source.exists())
                self.assertEqual([], list(destination.parent.iterdir()))
            finally:
                conn.close()


    def test_migration_includes_committed_wal_and_preserves_source(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "legacy.db"
            destination = Path(temp_dir) / "data" / "history.db"
            conn = make_legacy_database(source)
            try:
                self.assertGreater(Path(str(source) + "-wal").stat().st_size, 0)
                migrate_legacy_db(str(source), str(destination))
                self.assertTrue(source.exists())
                with closing(sqlite3.connect(destination)) as migrated:
                    self.assertEqual("synthetic WAL record", migrated.execute("SELECT value FROM fixture").fetchone()[0])
                    self.assertEqual("ok", migrated.execute("PRAGMA integrity_check").fetchone()[0])
                self.assertEqual("synthetic WAL record", conn.execute("SELECT value FROM fixture").fetchone()[0])
            finally:
                conn.close()

    def test_failed_publication_preserves_source_and_does_not_leave_a_destination(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "legacy.db"
            destination = Path(temp_dir) / "data" / "history.db"
            conn = make_legacy_database(source)
            try:
                with (
                    mock.patch("app.config.os.rename", side_effect=OSError("synthetic publication failure")),
                    self.assertLogs("app.config", level="ERROR"),
                    self.assertRaises(OSError),
                ):
                    migrate_legacy_db(str(source), str(destination))
                self.assertFalse(destination.exists())
                self.assertTrue(source.exists())
                self.assertEqual("synthetic WAL record", conn.execute("SELECT value FROM fixture").fetchone()[0])
                self.assertEqual([], list(destination.parent.iterdir()))
            finally:
                conn.close()

    def test_existing_destination_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "legacy.db"
            destination = Path(temp_dir) / "history.db"
            source.write_bytes(b"source fixture")
            destination.write_bytes(b"destination fixture")

            migrate_legacy_db(str(source), str(destination))

            self.assertEqual(b"source fixture", source.read_bytes())
            self.assertEqual(b"destination fixture", destination.read_bytes())

    def test_corrupt_source_fails_without_publishing_an_empty_database(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "legacy.db"
            destination = Path(temp_dir) / "data" / "history.db"
            source.write_bytes(b"synthetic corrupt database")

            with self.assertRaises(sqlite3.DatabaseError), self.assertLogs("app.config", level="ERROR"):
                migrate_legacy_db(str(source), str(destination))

            self.assertTrue(source.exists())
            self.assertFalse(destination.exists())
            self.assertEqual([], list(destination.parent.iterdir()))

    def test_destination_created_during_backup_is_not_replaced(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "legacy.db"
            destination = Path(temp_dir) / "data" / "history.db"
            conn = make_legacy_database(source)
            rename = os.rename

            def publish_with_racing_destination(staged, target):
                destination.write_bytes(b"concurrent destination fixture")
                rename(staged, target)

            try:
                with (
                    mock.patch("app.config.os.rename", side_effect=publish_with_racing_destination),
                    self.assertLogs("app.config", level="ERROR"),
                    self.assertRaises(FileExistsError),
                ):
                    migrate_legacy_db(str(source), str(destination))
                self.assertEqual(b"concurrent destination fixture", destination.read_bytes())
                self.assertTrue(source.exists())
                self.assertEqual([destination], list(destination.parent.iterdir()))
            finally:
                conn.close()

    def test_backup_timeout_preserves_source_and_removes_staging_files(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "legacy.db"
            destination = Path(temp_dir) / "data" / "history.db"
            conn = make_legacy_database(source)
            try:
                with (
                    mock.patch("app.config.time.monotonic", side_effect=[0, 31]),
                    self.assertLogs("app.config", level="ERROR"),
                    self.assertRaisesRegex(sqlite3.OperationalError, "time limit"),
                ):
                    migrate_legacy_db(str(source), str(destination))
                self.assertFalse(destination.exists())
                self.assertEqual([], list(destination.parent.iterdir()))
                self.assertEqual("synthetic WAL record", conn.execute("SELECT value FROM fixture").fetchone()[0])
            finally:
                conn.close()


class PrivacySettingsTests(unittest.TestCase):
    def test_exclusion_names_require_valid_unicode(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "privacy.json"
            path.write_text(json.dumps({"excluded_processes": ["bad\ud800.exe"]}), encoding="utf-8")
            with self.assertRaises(ValueError):
                load_privacy_settings(path)
            valid = "test\U0001f600.exe"
            path.write_text(json.dumps({"excluded_processes": [valid]}), encoding="utf-8")
            self.assertEqual((valid,), load_privacy_settings(path)["excluded_processes"])

    def test_duplicate_keys_cannot_silently_replace_privacy_policy(self):
        for raw in (
            '{"excluded_processes":["private.exe"],"excluded_processes":[]}',
            '{"retention_days":1,"retention_days":365}',
        ):
            with self.subTest(raw=raw), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "privacy.json"
                path.write_text(raw, encoding="utf-8")
                with self.assertRaises(ValueError):
                    load_privacy_settings(path)

    def test_missing_target_of_present_policy_is_not_an_absent_policy(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "privacy.json"
            path.touch()
            # A dangling link is visible to lstat but its target cannot be opened.
            with mock.patch("builtins.open", side_effect=FileNotFoundError()), self.assertRaises(OSError):
                load_privacy_settings(path)

    def test_missing_settings_preserve_existing_defaults(self):
        with tempfile.TemporaryDirectory() as directory:
            settings = load_privacy_settings(Path(directory) / "missing.json")
        self.assertEqual(30, settings["retention_days"])
        self.assertEqual((), settings["excluded_processes"])

    def test_settings_normalize_explicit_exclusions(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "privacy.json"
            path.write_text(json.dumps({"retention_days": 7, "excluded_processes": ["PrivateApp.exe", "editor.exe"]}))
            settings = load_privacy_settings(path)
        self.assertEqual(7, settings["retention_days"])
        self.assertEqual(("privateapp.exe", "editor.exe"), settings["excluded_processes"])

    def test_exclusions_require_literal_windows_executable_names(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "privacy.json"
            invalid = (
                "*.exe", "bad?.exe", 'bad".exe', "bad<.exe", "bad>.exe", "bad|.exe",
                "bad\x00.exe", "bad\x1f.exe", "NUL.exe", "com1.worker.exe", "LPT².EXE",
            )
            for name in invalid:
                with self.subTest(name=name):
                    path.write_text(json.dumps({"excluded_processes": [name]}), encoding="utf-8")
                    with self.assertRaises(ValueError):
                        load_privacy_settings(path)
            names = ["My Editor (64).EXE", "my editor (64).exe", "Тест.v2.exe", "COM10.exe"]
            path.write_text(json.dumps({"excluded_processes": names}), encoding="utf-8")
            self.assertEqual(("my editor (64).exe", "тест.v2.exe", "com10.exe"),
                             load_privacy_settings(path)["excluded_processes"])

    def test_invalid_settings_fail_closed(self):
        bad_values = [
            {"retention_days": True},
            {"retention_days": 0},
            {"retention_days": 366},
            {"excluded_processes": ["..\\private.exe"]},
            {"excluded_processes": "private.exe"},
            {"unknown_key": True},
        ]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "privacy.json"
            for value in bad_values:
                with self.subTest(value=value):
                    path.write_text(json.dumps(value), encoding="utf-8")
                    with self.assertRaises(ValueError):
                        load_privacy_settings(path)
            path.write_text("{bad json", encoding="utf-8")
            with self.assertRaises(ValueError):
                load_privacy_settings(path)


if __name__ == "__main__":
    unittest.main()
