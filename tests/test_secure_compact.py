import contextlib
import glob
import io
import os
import sqlite3
import stat
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from app.database import Database
from tools import secure_compact
from tools.secure_compact import EXIT_ACTIVE, EXIT_ERROR, EXIT_OK, main, vacuum_into


def _make_db_with_free_pages(path, keep=5, fill=30, payload_len=8000):
    """Create a closed tmp DB with SYNTH rows; delete most to free pages."""
    db = Database(path)
    try:
        ids = []
        for number in range(fill):
            content = f"SYNTH-payload-{number:04d}-" + "x" * payload_len
            db.add_entry(content)
            ids.append(db.get_history(limit=1)[0]["id"])
        # Keep the newest `keep` rows so content survival can be verified.
        for entry_id in ids[: len(ids) - keep]:
            db.delete_entry(entry_id)
        entries, total = db.get_history_page(limit=fill + 10)
        snapshot = ([dict(row) for row in entries], total)
    finally:
        db.close()
    return snapshot


def _ro_freelist(path):
    uri = Path(path).resolve().as_uri() + "?mode=ro&immutable=1"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    try:
        return conn.execute("PRAGMA freelist_count").fetchone()[0]
    finally:
        conn.close()


def _ro_integrity(path):
    uri = Path(path).resolve().as_uri() + "?mode=ro&immutable=1"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    try:
        return conn.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        conn.close()


def _companion_files(path):
    return sorted(
        name
        for name in glob.glob(path + ".precompact-*.bak")
        + glob.glob(path + ".compact-*.tmp")
    )


class SecureCompactTests(unittest.TestCase):
    def test_non_file_sidecar_blocks_preview_and_replacement(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "history.db")
            _make_db_with_free_pages(path)
            before = Path(path).read_bytes()
            Path(path + "-wal").mkdir()
            for flags in ([], ["--yes"]):
                with self.subTest(flags=flags):
                    self.assertEqual(EXIT_ERROR, main(["--db", path, *flags]))
            self.assertEqual(before, Path(path).read_bytes())
            self.assertEqual([], _companion_files(path))

    def test_mutating_flags_cannot_be_abbreviated(self):
        for option in ("--y", "--ye", "--drop", "--drop-back"):
            with self.subTest(option=option), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                secure_compact.build_parser().parse_args([option])

    def test_preview_and_write_reject_non_history_databases_before_backup(self):
        for schema in (
            None, "CREATE TABLE unrelated (id INTEGER)", "CREATE TABLE clipboard_history (x TEXT)",
            "CREATE TABLE clipboard_history (id INTEGER PRIMARY KEY)",
            "CREATE VIEW clipboard_history AS SELECT 1 AS id",
        ):
            for options in ([], ["--yes"]):
                with self.subTest(schema=schema, options=options), tempfile.TemporaryDirectory() as directory:
                    path = Path(directory) / "fixture.db"
                    path.touch()
                    if schema:
                        with contextlib.closing(sqlite3.connect(path)) as db:
                            db.execute(schema)
                    before = path.read_bytes()
                    self.assertEqual(EXIT_ERROR, main(["--db", str(path), *options]))
                    self.assertEqual(before, path.read_bytes())
                    self.assertEqual([path], list(path.parent.iterdir()))

    def test_hard_link_cannot_bypass_other_names_sidecars(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "history.db")
            alias = os.path.join(directory, "alias.db")
            _make_db_with_free_pages(path)
            os.link(path, alias)
            Path(path + "-wal").write_bytes(b"synthetic pending changes")
            for flags in ([], ["--yes"]):
                with self.subTest(flags=flags):
                    self.assertEqual(EXIT_ERROR, main(["--db", alias, *flags]))
            self.assertTrue(os.path.samefile(path, alias))
            self.assertEqual([], _companion_files(alias))

    def test_symlink_refused_without_requiring_link_privileges(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "history.db")
            _make_db_with_free_pages(path)
            lstat = os.lstat

            def link_metadata(name, **kwargs):
                info = lstat(name, **kwargs)
                if os.fspath(name) == path:
                    return os.stat_result((stat.S_IFLNK | 0o777, *info[1:]))
                return info

            with mock.patch("os.lstat", side_effect=link_metadata):
                self.assertEqual(EXIT_ERROR, main(["--db", path, "--yes"]))
            self.assertEqual([], _companion_files(path))

    def test_new_hard_link_during_vacuum_blocks_replacement(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "history.db")
            alias = os.path.join(directory, "alias.db")
            _make_db_with_free_pages(path)

            def finish_then_link(src, dst):
                vacuum_into(src, dst)
                os.link(path, alias)

            with mock.patch.object(secure_compact, "vacuum_into", side_effect=finish_then_link):
                self.assertEqual(EXIT_ACTIVE, main(["--db", path, "--yes", "--drop-backup"]))
            self.assertTrue(os.path.samefile(path, alias))
            self.assertFalse(glob.glob(path + ".compact-*.tmp"))
            self.assertEqual(1, len(glob.glob(path + ".precompact-*.bak")))

    def test_damaged_result_cannot_replace_source_or_discard_backup(self):
        def damage(path, fault):
            if fault == "empty":
                Path(path).write_bytes(b"")
            else:
                with contextlib.closing(sqlite3.connect(path)) as conn:
                    conn.execute(fault)
                    conn.commit()
            # Logical loss, even a zero-length file, can pass SQLite's own check.
            self.assertEqual("ok", _ro_integrity(path))

        for stage in ("vacuum_into", "_replace_guarded"):
            for fault in ("empty", "DROP TABLE clipboard_history", "DELETE FROM clipboard_history",
                          "UPDATE clipboard_history SET pinned = 1"):
                with self.subTest(stage=stage, fault=fault), tempfile.TemporaryDirectory() as directory:
                    path = os.path.join(directory, "history.db")
                    _make_db_with_free_pages(path)
                    original = Path(path).read_bytes()

                    operation = getattr(secure_compact, stage)

                    def run_then_damage(src, dst, run=operation, change=fault):
                        run(src, dst)
                        damage(dst, change)

                    with mock.patch.object(secure_compact, stage, side_effect=run_then_damage):
                        self.assertEqual(EXIT_ERROR, main(["--db", path, "--yes", "--drop-backup"]))
                    if stage == "vacuum_into":
                        self.assertEqual(original, Path(path).read_bytes())
                    backup, = glob.glob(path + ".precompact-*.bak")
                    self.assertEqual(original, Path(backup).read_bytes())
                    self.assertFalse(glob.glob(path + ".compact-*.tmp"))

    def test_integrity_diagnostics_do_not_print_database_defined_names(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "history.db")
            _make_db_with_free_pages(path)
            db = mock.Mock()
            db.execute.return_value.fetchall.return_value = [("row 1 missing from index SYNTH_PRIVATE_NAME",)]
            errors = io.StringIO()
            with mock.patch.object(secure_compact, "_open_ro", return_value=db), contextlib.redirect_stderr(errors):
                self.assertEqual(EXIT_ERROR, main(["--db", path, "--yes"]))
            self.assertIn("integrity_check", errors.getvalue())
            self.assertNotIn("SYNTH_PRIVATE_NAME", errors.getvalue())
            self.assertEqual([], _companion_files(path))

    def test_committed_edit_after_vacuum_survives_even_when_wal_is_gone(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = os.path.join(temp_dir, "history.db")
            _make_db_with_free_pages(path)
            before = os.stat(path)
            edited = []

            def finish_then_edit(src, dst):
                vacuum_into(src, dst)
                with contextlib.closing(sqlite3.connect(path)) as writer:
                    writer.execute("UPDATE clipboard_history SET pinned = 1")
                    writer.commit()
                self.assertFalse(os.path.exists(path + "-wal"))
                self.assertEqual(before.st_size, os.stat(path).st_size)
                os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
                edited.append(Path(path).read_bytes())

            with mock.patch("tools.secure_compact.vacuum_into", side_effect=finish_then_edit):
                result = main(["--db", path, "--yes", "--drop-backup"])
            self.assertEqual(1, len(edited))
            self.assertEqual(EXIT_ACTIVE, result)
            self.assertEqual(edited[0], Path(path).read_bytes())
            self.assertFalse(glob.glob(path + ".compact-*.tmp"))
            self.assertEqual(1, len(glob.glob(path + ".precompact-*.bak")))

    def test_replaced_source_identity_blocks_publication_even_for_identical_bytes(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = os.path.join(temp_dir, "history.db")
            _make_db_with_free_pages(path)
            before = Path(path).read_bytes()

            def finish_then_replace(src, dst):
                vacuum_into(src, dst)
                replacement = Path(temp_dir, "other.db")
                replacement.write_bytes(before)
                os.replace(replacement, path)

            with mock.patch("tools.secure_compact.vacuum_into", side_effect=finish_then_replace):
                self.assertEqual(EXIT_ACTIVE, main(["--db", path, "--yes"]))
            self.assertEqual(before, Path(path).read_bytes())
            self.assertFalse(glob.glob(path + ".compact-*.tmp"))

    def test_rollback_journal_refuses_dry_run_and_replacement(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = os.path.join(temp_dir, "history.db")
            _make_db_with_free_pages(path)
            journal = Path(path + "-journal")
            journal.write_bytes(b"synthetic rollback journal")
            before = Path(path).read_bytes()
            for flags in ([], ["--yes"]):
                with self.subTest(flags=flags):
                    self.assertEqual(EXIT_ACTIVE, main(["--db", path] + flags))
            self.assertEqual(before, Path(path).read_bytes())
            self.assertEqual(b"synthetic rollback journal", journal.read_bytes())
            self.assertEqual([], _companion_files(path))

    def test_inaccessible_sidecar_fails_closed_before_backup(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = os.path.join(temp_dir, "history.db")
            _make_db_with_free_pages(path)
            lstat = os.lstat

            def denied(name, *args, **kwargs):
                if name == path + "-wal":
                    raise PermissionError("synthetic stat failure")
                return lstat(name, *args, **kwargs)

            with mock.patch("os.lstat", side_effect=denied):
                self.assertEqual(EXIT_ERROR, main(["--db", path, "--yes"]))
            self.assertEqual([], _companion_files(path))

    def test_late_stat_error_or_unsupported_rename_preserves_source_and_backup(self):
        for failure in ("late stat", "rename"):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as temp_dir:
                path = os.path.join(temp_dir, "history.db")
                _make_db_with_free_pages(path)
                before = Path(path).read_bytes()
                lstat = os.lstat

                def check_sidecar(name, *args, db=path, read_stat=lstat, **kwargs):
                    if name == db + "-journal" and glob.glob(db + ".compact-*.tmp"):
                        raise PermissionError("synthetic late stat failure")
                    return read_stat(name, *args, **kwargs)

                if failure == "late stat":
                    fault = mock.patch("os.lstat", side_effect=check_sidecar)
                else:
                    fault = mock.patch("tools.secure_compact._replace_guarded", side_effect=PermissionError)
                with fault:
                    self.assertEqual(EXIT_ERROR, main(["--db", path, "--yes", "--drop-backup"]))
                self.assertEqual(before, Path(path).read_bytes())
                self.assertFalse(glob.glob(path + ".compact-*.tmp"))
                self.assertEqual(1, len(glob.glob(path + ".precompact-*.bak")))

    @unittest.skipUnless(os.name == "nt", "Windows file sharing")
    def test_writer_cannot_open_source_during_atomic_replace(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = os.path.join(temp_dir, "Test's 🗂 history.db")
            _make_db_with_free_pages(path)
            replace = secure_compact._replace_guarded
            blocked = []

            def try_writer(src, dst):
                if str(dst) == path:
                    with self.assertRaises(PermissionError), open(path, "r+b"):
                        pass
                    blocked.append(True)
                return replace(src, dst)

            with (
                mock.patch("tools.secure_compact._replace_guarded", side_effect=try_writer),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(EXIT_OK, main(["--db", path, "--yes"]))
            self.assertEqual([True], blocked)

    def test_vacuum_into_reads_without_sidecars(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            src = os.path.join(temp_dir, "src.db")
            dst = os.path.join(temp_dir, "dst.db")
            conn = sqlite3.connect(src)
            try:
                conn.execute("CREATE TABLE t(x)")
                conn.executemany("INSERT INTO t VALUES (?)", [(i,) for i in range(50)])
                conn.commit()
                conn.execute("PRAGMA journal_mode=WAL")
            finally:
                conn.close()
            for leftover in ("src.db-wal", "src.db-shm"):
                try:
                    os.remove(os.path.join(temp_dir, leftover))
                except OSError:
                    pass
            vacuum_into(src, dst)
            self.assertEqual(sorted(os.listdir(temp_dir)), ["dst.db", "src.db"])

    def test_unremovable_backup_is_a_warning_not_a_failure(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = os.path.join(temp_dir, "history.db")
            db = Database(path)
            try:
                db.add_entry("SYNTH-drop-fail")
                db.clear_unpinned()
            finally:
                db.close()
            real_remove = os.remove

            def fail_backup_removal(name):
                if str(name).endswith(".bak"):
                    raise OSError("synthetic removal failure")
                return real_remove(name)

            with mock.patch.object(os, "remove", side_effect=fail_backup_removal):
                stderr = io.StringIO()
                with contextlib.redirect_stderr(stderr):
                    self.assertEqual(EXIT_OK, main(["--db", path, "--yes", "--drop-backup"]))
                self.assertIn("warning", stderr.getvalue())
            self.assertEqual(1, len(glob.glob(path + ".precompact-*.bak")))

    def test_dry_run_writes_nothing(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = os.path.join(temp_dir, "history.db")
            db = Database(path)
            try:
                db.add_entry("SYNTH-dry-run")
            finally:
                db.close()
            size_before = os.path.getsize(path)
            mtime_before = os.path.getmtime(path)
            listing_before = sorted(os.listdir(temp_dir))

            self.assertEqual(EXIT_OK, main(["--db", path]))

            self.assertEqual(size_before, os.path.getsize(path))
            self.assertEqual(mtime_before, os.path.getmtime(path))
            self.assertEqual(listing_before, sorted(os.listdir(temp_dir)))
            self.assertEqual([], _companion_files(path))

    def test_full_run_compacts_and_preserves_data(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = os.path.join(temp_dir, "history.db")
            before_rows, before_total = _make_db_with_free_pages(path)
            size_before = os.path.getsize(path)
            free_before = _ro_freelist(path)
            self.assertGreater(free_before, 0)

            self.assertEqual(EXIT_OK, main(["--db", path, "--yes"]))

            size_after = os.path.getsize(path)
            free_after = _ro_freelist(path)
            self.assertEqual("ok", _ro_integrity(path))
            self.assertEqual(0, free_after)
            self.assertLessEqual(size_after, size_before)
            self.assertTrue(
                size_after < size_before or free_after < free_before,
                "compaction changed neither size nor free pages",
            )

            backups = glob.glob(path + ".precompact-*.bak")
            self.assertEqual(1, len(backups))
            self.assertEqual(size_before, os.path.getsize(backups[0]))

            reopened = Database(path)
            try:
                entries, total = reopened.get_history_page(limit=100)
                self.assertEqual(before_total, total)
                self.assertEqual(
                    before_rows,
                    [dict(row) for row in entries],
                )
            finally:
                reopened.close()

    def test_refuses_active_database_with_nonempty_wal(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = os.path.join(temp_dir, "history.db")
            db = Database(path)
            try:
                db.add_entry("SYNTH-active-guard")
            finally:
                db.close()
            raw_before = Path(path).read_bytes()
            with open(path + "-wal", "wb") as handle:
                handle.write(b"SYNTH-fake-wal" * 16)
            try:
                self.assertEqual(
                    EXIT_ACTIVE, main(["--db", path, "--yes"])
                )
                self.assertEqual(raw_before, Path(path).read_bytes())
                self.assertEqual([], _companion_files(path))
            finally:
                # Keep the tmp dir tidy even though the fake sidecar is fake.
                try:
                    os.remove(path + "-wal")
                except OSError:
                    pass

    def test_corrupt_database_fails_without_touching_original(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = os.path.join(temp_dir, "history.db")
            db = Database(path)
            try:
                db.add_entry("SYNTH-corrupt-guard")
            finally:
                db.close()
            raw = bytearray(Path(path).read_bytes())
            raw[0:64] = b"\x00" * 64
            Path(path).write_bytes(bytes(raw))
            corrupted = Path(path).read_bytes()

            self.assertEqual(EXIT_ERROR, main(["--db", path, "--yes"]))

            self.assertEqual(corrupted, Path(path).read_bytes())
            self.assertEqual([], _companion_files(path))

    def test_backup_kept_by_default_and_dropped_on_request(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            kept_path = os.path.join(temp_dir, "kept.db")
            db = Database(kept_path)
            try:
                db.add_entry("SYNTH-backup-kept")
                time.sleep(0.01)
            finally:
                db.close()
            self.assertEqual(EXIT_OK, main(["--db", kept_path, "--yes"]))
            self.assertEqual(1, len(glob.glob(kept_path + ".precompact-*.bak")))

            dropped_path = os.path.join(temp_dir, "dropped.db")
            db = Database(dropped_path)
            try:
                db.add_entry("SYNTH-backup-dropped")
                time.sleep(0.01)
            finally:
                db.close()
            self.assertEqual(
                EXIT_OK, main(["--db", dropped_path, "--yes", "--drop-backup"])
            )
            self.assertEqual(
                [], glob.glob(dropped_path + ".precompact-*.bak")
            )
            self.assertEqual("ok", _ro_integrity(dropped_path))


if __name__ == "__main__":
    unittest.main()
