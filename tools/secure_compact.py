"""Offline secure-compaction for the ClipboardHistory SQLite database.

Explicit offline workflow for CH-AUDIT-009: deleting or expiring entries
leaves SQLite free pages that later rows reuse, and the app no longer runs
an automatic ``VACUUM`` (it stalled the UI path). This tool compacts a
**closed** database file so the *active* file no longer carries those free
pages. Close the app first and leave it closed until this tool exits.

Honest boundaries (also shown in ``--help``):

* ``VACUUM INTO`` rebuilds the database into a fresh file without free
  pages, but it does **not** wipe the old bytes on the storage medium.
  Remnants can survive in filesystem slack, in the replaced file's former
  blocks, in SSD wear-leveling reserves, and in any other copies
  (backups, legacy migration copies, quarantined ``*.corrupt-*`` files).
* This is therefore **compaction + free-page removal from the active
  file**, not a forensic erase. Do not promise secure deletion at the
  hardware level; SSDs in particular cannot be reliably wiped by
  overwriting files from the OS.
* The pre-compaction backup created by this tool still contains the old
  pages by design (that is what makes rollback possible). Delete or
  destroy it explicitly once the compacted database is verified.

Exit codes: 0 success (including dry-run), 1 verification/refusal error,
2 the source changed or looks active (including a non-empty SQLite sidecar).
"""

import argparse
import datetime
import os
import shutil
import sqlite3
import stat
import sys
from contextlib import closing, contextmanager, suppress
from itertools import zip_longest
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from app.config import DB_PATH, DB_SIDECAR_SUFFIXES

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_ACTIVE = 2

_BUSY_TIMEOUT_MS = 5000

_HONEST_LIMITS = (
    "Limits: VACUUM INTO rebuilds the active file without free pages, but it "
    "does NOT erase old bytes on disk (filesystem slack, replaced-block "
    "remnants, SSD wear-leveling). Backups, legacy migration copies and "
    "quarantined files may still hold older content. This is compaction, "
    "not a forensic erase."
)


def _eprint(*parts):
    print(*parts, file=sys.stderr)


def _diagnostic(error):
    # SQLite's detailed messages may include database-defined names.
    if isinstance(error, sqlite3.Error):
        return getattr(error, "sqlite_errorname", type(error).__name__)
    return str(error)


def _single_file(path, expected=None):
    # SQLite journals are named after the path, and replacing one link would
    # split the database into independent copies. Inspect the link itself.
    info = os.lstat(path)
    return (stat.S_ISREG(info.st_mode) and info.st_nlink == 1
            and (expected is None or os.path.samestat(expected, info)))


def _nonempty_sidecars(db_path_str):
    """Only absence is safe to ignore. An unreadable journal needs attention."""
    found = []
    for suffix in DB_SIDECAR_SUFFIXES:
        sidecar = db_path_str + suffix
        try:
            info = os.lstat(sidecar)
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError("Unexpected file type or link at SQLite sidecar path")
        if info.st_size > 0:
            found.append((sidecar, info.st_size))
    return found


def _windows_handle(path, access):
    """Deny writers while allowing the final rename through this open handle."""
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    create = kernel.CreateFileW
    create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                       wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    create.restype = wintypes.HANDLE
    # FILE_SHARE_READ | FILE_SHARE_DELETE, OPEN_EXISTING
    handle = create(path, access, 0x1 | 0x4, None, 3, 0, None)
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    return kernel, handle


def _windows_reader(path, _flags):
    import msvcrt

    kernel, handle = _windows_handle(path, 0x80000000)  # GENERIC_READ
    try:
        return msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        kernel.CloseHandle(handle)
        raise


def _replace_guarded(tmp_path, destination):
    if os.name != "nt":
        os.replace(tmp_path, destination)
        return

    # MoveFileEx (os.replace) rejects an open destination even with share-delete.
    # FileRenameInfoEx keeps the original read guard live through publication.
    import ctypes
    from ctypes import wintypes

    target = os.path.abspath(destination)
    length = len(target.encode("utf-16-le"))

    class RenameInfo(ctypes.Structure):
        _fields_ = [
            ("Flags", wintypes.DWORD),
            ("RootDirectory", wintypes.HANDLE),
            ("FileNameLength", wintypes.DWORD),
            ("FileName", wintypes.WCHAR * (length // 2 + 1)),
        ]

    # FILE_RENAME_FLAG_REPLACE_IF_EXISTS | FILE_RENAME_FLAG_POSIX_SEMANTICS
    info = RenameInfo(0x1 | 0x2, None, length, target)
    kernel, handle = _windows_handle(tmp_path, 0x10000)  # DELETE
    try:
        rename = kernel.SetFileInformationByHandle
        rename.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
        rename.restype = wintypes.BOOL
        if not rename(handle, 22, ctypes.byref(info), ctypes.sizeof(info)):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        kernel.CloseHandle(handle)


@contextmanager
def _guarded_source(path):
    with open(path, "rb", opener=_windows_reader if os.name == "nt" else None) as source:
        if os.name == "posix":
            import fcntl
            fcntl.lockf(source, fcntl.LOCK_SH | fcntl.LOCK_NB)
        yield source


def _same_contents(source, backup_path):
    # A writer can commit and close again without leaving a WAL, size change
    # or reliable timestamp. Compare in bounded memory while denying writes.
    block_size = 1024 * 1024
    with open(backup_path, "rb") as backup:
        while True:
            block = source.read(block_size)
            if block != backup.read(block_size):
                return False
            if not block:
                return True


def _open_ro(db_path_str):
    # immutable=1: pure read of the main file, no -wal/-shm creation,
    # no locks. Accurate because the caller refuses non-empty WAL first.
    uri = Path(db_path_str).resolve().as_uri() + "?mode=ro&immutable=1"
    conn = sqlite3.connect(uri, uri=True, timeout=10.0)
    conn.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}")
    return conn


def integrity_check(db_path_str):
    """Run read-only ``PRAGMA integrity_check``; return (ok, detail)."""
    try:
        with closing(_open_ro(db_path_str)) as conn:
            rows = conn.execute("PRAGMA integrity_check").fetchall()
    except (OSError, sqlite3.Error) as exc:
        return False, _diagnostic(exc)
    if rows == [("ok",)]:
        return True, "ok"
    return False, "SQLite reported an integrity problem"


def _matches_history(backup_path, result_path):
    # An empty file and a database missing rows can both pass integrity_check.
    # Compare in ID order, keeping only one pair of records in memory.
    try:
        if not _single_file(backup_path) or not _single_file(result_path) or not os.path.getsize(result_path):
            return False
        with closing(_open_ro(backup_path)) as backup, closing(_open_ro(result_path)) as result:
            columns = "PRAGMA table_info(clipboard_history)"
            expected = backup.execute(columns).fetchall()
            if not expected or result.execute(columns).fetchall() != expected:
                return False
            rows = "SELECT * FROM clipboard_history ORDER BY id"
            return all(a == b for a, b in zip_longest(backup.execute(rows), result.execute(rows)))
    except (OSError, sqlite3.Error):
        # Never include row values or database-defined names in diagnostics.
        return False


def db_stats(db_path_str):
    """Return page/file stats via a read-only connection (no writes)."""
    conn = _open_ro(db_path_str)
    try:
        page_size = conn.execute("PRAGMA page_size").fetchone()[0]
        page_count = conn.execute("PRAGMA page_count").fetchone()[0]
        freelist = conn.execute("PRAGMA freelist_count").fetchone()[0]
    finally:
        conn.close()
    return {
        "size_bytes": os.path.getsize(db_path_str),
        "page_size": page_size,
        "page_count": page_count,
        "freelist_count": freelist,
    }


def _utc_stamp():
    return datetime.datetime.now(datetime.UTC).strftime("%Y%m%dT%H%M%SZ")


def _unique_path(candidate):
    path = Path(candidate)
    if not path.exists():
        return path
    for counter in range(1, 1000):
        numbered = Path(f"{candidate}-{counter}")
        if not numbered.exists():
            return numbered
    raise OSError(f"cannot find a free companion path for {candidate}")


def _quote_literal(value):
    return "'" + value.replace("'", "''") + "'"


def _fsync_file(path_str):
    # "rb+" (not "rb"): Windows FlushFileBuffers needs a writable handle.
    with open(path_str, "rb+") as handle:
        os.fsync(handle.fileno())


def _fsync_dir(dir_path_str):
    """Best-effort directory fsync; False where the platform forbids it."""
    try:
        fd = os.open(dir_path_str, os.O_RDONLY)
    except OSError:
        return False
    try:
        os.fsync(fd)
        return True
    except OSError:
        return False
    finally:
        os.close(fd)


def vacuum_into(src_str, dst_str):
    """Rebuild *src* into *dst* without modifying the source database.

    The source is opened read-only and immutable, so even the read cannot
    create -shm/-wal sidecars next to it.
    """
    uri = Path(src_str).resolve().as_uri() + "?mode=ro&immutable=1"
    conn = sqlite3.connect(uri, uri=True, timeout=10.0)
    try:
        conn.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}")
        conn.execute("VACUUM INTO " + _quote_literal(dst_str))
    finally:
        conn.close()


def build_parser():
    parser = argparse.ArgumentParser(
        prog="secure_compact",
        allow_abbrev=False,
        description=(
            "Offline compaction for a CLOSED ClipboardHistory database: "
            "verify integrity, keep a backup, rebuild via VACUUM INTO, and "
            "atomically replace the original. Refuses to run while the app "
            "looks active (non-empty -wal/-shm/-journal). Without --yes this is a "
            "dry run that writes nothing."
        ),
        epilog=_HONEST_LIMITS,
    )
    parser.add_argument(
        "--db",
        default=DB_PATH,
        help="database file to compact (default: app.config DB_PATH)",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="actually compact; without it, only run checks and print "
        "a forecast without writing anything",
    )
    parser.add_argument(
        "--drop-backup",
        dest="drop_backup",
        action="store_true",
        default=False,
        help="delete the .precompact backup after a verified success "
        "(default: keep the backup for rollback)",
    )
    parser.add_argument(
        "--keep-backup",
        dest="drop_backup",
        action="store_false",
        help="keep the .precompact backup after success (this is the default)",
    )
    return parser


def _print_stats(label, stats):
    size = stats["size_bytes"]
    page_size = stats["page_size"]
    page_count = stats["page_count"]
    freelist = stats["freelist_count"]
    print(f"{label}: {size} bytes, page_size={page_size} "
          f"page_count={page_count} freelist_count={freelist}")


def _rollback_hint(db_path_str, backup_str):
    print(f'Rollback (app closed): copy "{backup_str}" over "{db_path_str}".')


def main(argv=None):
    args = build_parser().parse_args(argv)
    db_path_str = str(args.db)

    try:
        if not _single_file(db_path_str):
            _eprint("refusing: use a regular database file without symbolic or hard links")
            return EXIT_ERROR
        active = _nonempty_sidecars(db_path_str)
    except OSError as exc:
        _eprint(f"error: cannot inspect database or sidecars: {exc}")
        return EXIT_ERROR
    if active:
        for sidecar, size in active:
            _eprint(f"refusing: sidecar {sidecar} exists ({size} bytes); "
                    "close the application first")
        _eprint("nothing was written; no backup was created")
        return EXIT_ACTIVE

    ok, detail = integrity_check(db_path_str)
    if not ok:
        _eprint(f"refusing: source integrity_check failed: {detail}")
        _eprint("nothing was written; original left untouched")
        return EXIT_ERROR

    try:
        with closing(_open_ro(db_path_str)) as source:
            table = source.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'clipboard_history'"
            ).fetchone()
            columns = source.execute("PRAGMA table_info(clipboard_history)").fetchall()
            # Common to the original and current schemas. Do not migrate during preview.
            required = {"content", "content_type", "timestamp", "pinned", "preview"}
            keys = [row[1] for row in columns if row[5]]
            if not table or keys != ["id"] or not required.issubset(row[1] for row in columns):
                _eprint("error: expected a Clipboard History database")
                return EXIT_ERROR
        before = db_stats(db_path_str)
    except (sqlite3.Error, OSError) as exc:
        _eprint(f"error: cannot read source stats: {_diagnostic(exc)}")
        return EXIT_ERROR

    if not args.yes:
        print("dry-run: no writes performed (no backup, no temp file)")
        print(f"source: {db_path_str}")
        _print_stats("before", before)
        print(
            "forecast: would copy a .precompact-<UTC>.bak backup next to "
            "the database, VACUUM INTO a temp file, verify it, fsync, and "
            "atomically replace the original"
        )
        print(_HONEST_LIMITS)
        return EXIT_OK

    stamp = _utc_stamp()
    try:
        backup_path = _unique_path(f"{db_path_str}.precompact-{stamp}.bak")
        tmp_path = _unique_path(f"{db_path_str}.compact-{stamp}-{os.getpid()}.tmp")
    except OSError as exc:
        _eprint(f"error: cannot pick companion paths: {exc}")
        return EXIT_ERROR
    parent = str(Path(db_path_str).resolve().parent)

    backup_created = False
    try:
        with _guarded_source(db_path_str) as source:
            original = os.fstat(source.fileno())
            if not _single_file(db_path_str, original) or _nonempty_sidecars(db_path_str):
                _eprint("refusing: database changed or is active before backup")
                return EXIT_ACTIVE
            with backup_path.open("xb") as backup:
                backup_created = True
                shutil.copyfileobj(source, backup)
                backup.flush()
                os.fsync(backup.fileno())
    except OSError as exc:
        _eprint(f"error: backup copy failed: {exc}")
        if backup_created:
            with suppress(OSError):
                backup_path.unlink()
        return EXIT_ERROR
    print(f"backup: {backup_path}")

    ok, detail = integrity_check(str(backup_path))
    if not ok:
        _eprint(f"error: backup integrity_check failed: {detail}")
        return EXIT_ERROR
    staged = False
    try:
        # VACUUM INTO accepts an empty file. Reserve it exclusively so cleanup
        # never deletes someone else's file after a concurrent path collision.
        tmp_path.touch(exist_ok=False)
        staged = True
        vacuum_into(str(backup_path), str(tmp_path))
        ok, detail = integrity_check(str(tmp_path))
        if not ok:
            _eprint(f"error: compacted file integrity_check failed: {detail}")
            return EXIT_ERROR
        after_tmp = db_stats(str(tmp_path))
        _fsync_file(str(tmp_path))
        if not _matches_history(backup_path, tmp_path):
            _eprint(f"error: compacted history did not match; backup retained at {backup_path}")
            return EXIT_ERROR
        with _guarded_source(db_path_str) as source:
            if (not os.path.samestat(original, os.fstat(source.fileno()))
                    or not _same_contents(source, backup_path)
                    or _nonempty_sidecars(db_path_str)
                    or not _single_file(db_path_str, original)):
                _eprint(f"aborting: source changed or is active; backup retained at {backup_path}")
                return EXIT_ACTIVE
            _replace_guarded(str(tmp_path), db_path_str)
            staged = False
    except (OSError, sqlite3.Error) as exc:
        _eprint(f"error: compaction or guarded replace failed: {_diagnostic(exc)}")
        _eprint(f"backup retained at {backup_path}")
        return EXIT_ERROR
    finally:
        if staged:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError as exc:
                _eprint(f"warning: temporary file could not be removed: {exc}")

    try:
        _fsync_file(db_path_str)
        dir_synced = _fsync_dir(parent)
    except OSError as exc:
        _eprint(f"error: replaced database could not be flushed: {exc}")
        _eprint(f"backup retained at {backup_path}")
        return EXIT_ERROR

    ok, _ = integrity_check(db_path_str)
    if not ok or not _matches_history(backup_path, db_path_str):
        _eprint("error: replaced database failed integrity or history verification")
        _eprint(f"backup retained at {backup_path}; restore it manually")
        _rollback_hint(db_path_str, str(backup_path))
        return EXIT_ERROR

    try:
        after = db_stats(db_path_str)
    except (sqlite3.Error, OSError) as exc:
        _eprint(f"error: cannot read replaced stats: {_diagnostic(exc)}")
        _eprint(f"backup retained at {backup_path}")
        return EXIT_ERROR

    print(f"source: {db_path_str}")
    _print_stats("before", before)
    _print_stats("compacted-tmp", after_tmp)
    _print_stats("after", after)
    saved = before["size_bytes"] - after["size_bytes"]
    print(f"saved_bytes: {saved}")
    if not dir_synced:
        print("note: directory fsync not available on this platform")

    if args.drop_backup:
        try:
            os.remove(str(backup_path))
            _fsync_dir(parent)
            print("backup removed (--drop-backup)")
        except OSError as exc:
            # Compaction itself succeeded; a leftover backup is untidy, not a failure.
            _eprint(f"warning: could not remove backup {backup_path}: {exc}")
    else:
        print(f"backup kept: {backup_path}")
        _rollback_hint(db_path_str, str(backup_path))
    print(_HONEST_LIMITS)
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
