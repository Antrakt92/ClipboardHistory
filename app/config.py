import json
import logging
import os
import re
import sqlite3
import tempfile
import time
from contextlib import closing
from pathlib import Path

_log = logging.getLogger(__name__)

APP_NAME = "ClipboardHistory"
APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Store database in %APPDATA% (user-writable, survives app updates)
_DATA_DIR = os.path.join(os.environ.get("APPDATA", APP_DIR), APP_NAME)
DB_PATH = os.path.join(_DATA_DIR, "clipboard_history.db")
LOG_PATH = os.path.join(_DATA_DIR, "clipboard_history.log")
PRIVACY_SETTINGS_PATH = os.path.join(_DATA_DIR, "privacy.json")

# Migrate old DB from project root if it exists and new location is empty
_OLD_DB = os.path.join(APP_DIR, "clipboard_history.db")
DB_SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")


# Single source for the unpinned-retention policy: app.database enforces the
# same bounds through these names.
DEFAULT_RETENTION_DAYS = 30
MAX_RETENTION_DAYS = 365


def ensure_data_dir(data_dir=_DATA_DIR):
    os.makedirs(data_dir, exist_ok=True)


def db_file_exists(path):
    """Keep access errors distinct from absent files, including during recovery."""
    try:
        os.lstat(path)
    except FileNotFoundError:
        return False
    return True


def check_new_db_sidecars(db_path):
    """Do not attach leftover recovery files to a newly created database."""
    for suffix in DB_SIDECAR_SUFFIXES:
        if db_file_exists(f"{db_path}{suffix}"):
            raise sqlite3.OperationalError(
                f"Cannot create history database while a {suffix} sidecar exists. "
                "Preserve the files for recovery."
            )


def _is_executable_name(name):
    if not isinstance(name, str) or name != name.strip() or not name.casefold().endswith(".exe"):
        return False
    if any(ord(char) < 32 or 0xD800 <= ord(char) <= 0xDFFF or char in '<>:"/\\|?*' for char in name):
        return False
    # Windows reserves these device names even with an extension.
    stem = name.partition(".")[0].rstrip(" ").casefold()
    return not re.fullmatch(r"con|prn|aux|nul|conin\$|conout\$|(?:com|lpt)[1-9¹²³]", stem)


def _unique_policy_keys(pairs):
    settings = dict(pairs)
    if len(settings) != len(pairs):
        raise ValueError("Duplicate privacy settings key")
    return settings


def load_privacy_settings(path=None):
    """Read optional privacy policy; reject malformed policy before capture starts."""
    path = PRIVACY_SETTINGS_PATH if path is None else path
    # A dangling link or a policy that disappears during startup is not
    # permission to record everything with defaults.
    try:
        os.lstat(path)
    except FileNotFoundError:
        return {"retention_days": DEFAULT_RETENTION_DAYS, "excluded_processes": ()}
    try:
        with open(path, "r", encoding="utf-8") as source:
            value = json.load(source, object_pairs_hook=_unique_policy_keys)
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("Invalid privacy settings JSON") from exc
    if not isinstance(value, dict) or set(value) - {"retention_days", "excluded_processes"}:
        raise ValueError("Invalid privacy settings keys")
    days = value.get("retention_days", DEFAULT_RETENTION_DAYS)
    if type(days) is not int or not 1 <= days <= MAX_RETENTION_DAYS:
        raise ValueError(f"retention_days must be an integer from 1 to {MAX_RETENTION_DAYS}")
    raw_exclusions = value.get("excluded_processes", [])
    if not isinstance(raw_exclusions, list) or len(raw_exclusions) > 64:
        raise ValueError("excluded_processes must be a list of at most 64 executable names")
    exclusions = []
    for raw_name in raw_exclusions:
        if not _is_executable_name(raw_name):
            raise ValueError("excluded_processes entries must be executable names ending in .exe")
        name = raw_name.casefold()
        if name not in exclusions:
            exclusions.append(name)
    return {"retention_days": days, "excluded_processes": tuple(exclusions)}


def migrate_legacy_db(old_db=_OLD_DB, db_path=DB_PATH):
    """Publish a consistent snapshot; retain the legacy files as a recovery copy."""
    staged_path = None
    busy_since = None
    started_at = time.monotonic()

    def check_backup_progress(status, _remaining, _total):
        nonlocal busy_since
        now = time.monotonic()
        if now - started_at >= 30:
            raise sqlite3.OperationalError("Legacy database migration exceeded its startup time limit")
        if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            if busy_since is None:
                busy_since = now
            elif now - busy_since >= 3:
                raise sqlite3.OperationalError("Legacy database remained locked during migration")
        else:
            busy_since = None

    try:
        if db_file_exists(db_path):
            return
        if not db_file_exists(old_db) or not os.path.getsize(old_db):
            check_new_db_sidecars(old_db)
            return
        destination_dir = os.path.dirname(os.path.abspath(db_path))
        ensure_data_dir(destination_dir)
        check_new_db_sidecars(db_path)
        fd, staged_path = tempfile.mkstemp(prefix=".clipboard-migration-", suffix=".db", dir=destination_dir)
        os.close(fd)
        source_uri = Path(old_db).resolve().as_uri() + "?mode=ro"
        with (
            closing(sqlite3.connect(source_uri, uri=True, timeout=0.05)) as source,
            closing(sqlite3.connect(staged_path)) as destination,
        ):
            source.backup(destination, pages=256, progress=check_backup_progress, sleep=0.05)
            # Publish one self-contained database, never a partially moved WAL family.
            destination.execute("PRAGMA journal_mode=DELETE").fetchone()
            if destination.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise sqlite3.DatabaseError("Legacy database snapshot failed integrity validation")
        # A sidecar may have appeared during the backup. Windows rename itself
        # refuses to replace a concurrently created main file.
        check_new_db_sidecars(db_path)
        os.rename(staged_path, db_path)
        _log.info("Migrated legacy database; original files retained as a recovery copy")
    except (OSError, sqlite3.Error):
        _log.error("Legacy database migration failed; original files were preserved", exc_info=True)
        raise
    finally:
        if staged_path is not None:
            for suffix in ("", *DB_SIDECAR_SUFFIXES):
                try:
                    os.remove(staged_path + suffix)
                except FileNotFoundError:
                    pass
                except OSError:
                    _log.warning("Could not remove a temporary legacy migration file", exc_info=True)

ICON_PATH = os.path.join(APP_DIR, "app", "assets", "icon.png")
ICO_PATH = os.path.join(APP_DIR, "app", "assets", "icon.ico")
SCRIPT_PATH = os.path.join(APP_DIR, "main.pyw")

MAX_HISTORY_SIZE = 500
MAX_CONTENT_LENGTH = 50000
PREVIEW_LENGTH = 200
MAX_IMAGE_BYTES = 12 * 1024 * 1024  # max stored PNG size
MAX_RAW_IMAGE_BYTES = 64 * 1024 * 1024  # max raw DIB bytes copied from clipboard
MAX_IMAGE_PIXELS = 25_000_000  # max decoded image dimensions before conversion
IMAGE_THUMB_SIZE = (64, 64)  # thumbnail dimensions for popup
IMAGE_PREVIEW_SIZE = (300, 300)  # max hover preview dimensions
IMAGE_PREVIEW_DELAY = 300  # hover delay in ms before showing preview

AUTOSTART_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
AUTOSTART_NAME = "ClipboardHistoryManager"

POPUP_WIDTH = 520
POPUP_HEIGHT = 620
